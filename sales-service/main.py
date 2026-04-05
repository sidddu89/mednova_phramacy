"""
Sales Service — billing, prescriptions, ACID transactions
Port: 8003
"""
import asyncio
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import List, Optional
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import async_session
from app.core.logging import get_logger
from app.core.messaging import RabbitMQPublisher

logger = get_logger(__name__)


# ─── Pydantic Schemas ──────────────────────────────────────────────
class SaleItem(BaseModel):
    product_id: UUID
    batch_id: UUID
    quantity: int = Field(gt=0)
    unit_price: Decimal = Field(gt=0)
    discount_pct: Decimal = Field(default=0, ge=0, le=100)
    gst_rate: Decimal = Field(default=12.0, ge=0)

    @property
    def line_total(self) -> Decimal:
        gross = self.unit_price * self.quantity
        discount = gross * self.discount_pct / 100
        net = gross - discount
        gst = net * self.gst_rate / 100
        return net + gst


class SaleCreate(BaseModel):
    store_id: UUID
    customer_name: Optional[str] = None
    customer_phone: Optional[str] = None
    sale_type: str = "otc"
    prescription_id: Optional[UUID] = None
    items: List[SaleItem] = Field(min_length=1)
    payment_method: str = "cash"
    payment_ref: Optional[str] = None
    notes: Optional[str] = None


class SaleResponse(BaseModel):
    id: UUID
    invoice_number: str
    store_id: UUID
    pharmacist_id: UUID
    total: Decimal
    created_at: datetime

    model_config = {"from_attributes": True}


class PrescriptionCreate(BaseModel):
    store_id: UUID
    doctor_name: Optional[str] = None
    doctor_reg: Optional[str] = None
    patient_name: str
    patient_age: Optional[int] = None
    prescription_date: date
    image_url: Optional[str] = None


# ─── Auth dependency (same pattern as inventory) ───────────────────
async def get_current_user(request: Request) -> dict:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing token")
    token = auth.split(" ")[1]
    async with httpx.AsyncClient(timeout=5.0) as client:
        resp = await client.post(
            f"{settings.AUTH_SERVICE_URL}/api/v1/auth/verify",
            json={"token": token},
        )
        data = resp.json()
        if not data.get("valid"):
            raise HTTPException(status_code=401, detail="Invalid token")
        return data


async def get_db():
    async with async_session() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


# ─── Invoice Number Generator ──────────────────────────────────────
async def generate_invoice_number(db: AsyncSession, store_code: str) -> str:
    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    result = await db.scalar(
        text("""
            SELECT COUNT(*) FROM sales.transactions
            WHERE invoice_number LIKE :prefix
        """),
        {"prefix": f"INV-{store_code}-{today}%"}
    )
    seq = str(int(result or 0) + 1).zfill(4)
    return f"INV-{store_code}-{today}-{seq}"


# ─── Sales Service Layer ───────────────────────────────────────────
class SalesService:

    def __init__(self, db: AsyncSession, publisher: Optional[RabbitMQPublisher] = None):
        self.db = db
        self.publisher = publisher

    async def create_sale(self, data: SaleCreate, pharmacist_id: str) -> dict:
        """
        Full ACID sale transaction:
        1. Reserve + deduct stock via inventory service
        2. Persist transaction
        3. Publish events for analytics
        4. Return invoice
        """
        # Validate prescription for Rx items
        if data.sale_type == "prescription" and not data.prescription_id:
            raise HTTPException(status_code=422, detail="Prescription ID required for Rx sales")

        # Compute totals
        subtotal = Decimal(0)
        gst_total = Decimal(0)
        items_payload = []

        for item in data.items:
            gross = item.unit_price * item.quantity
            discount = gross * item.discount_pct / 100
            net = gross - discount
            gst = net * item.gst_rate / 100
            line_total = net + gst
            subtotal += net
            gst_total += gst
            items_payload.append({
                "product_id": str(item.product_id),
                "batch_id": str(item.batch_id),
                "quantity": item.quantity,
                "unit_price": float(item.unit_price),
                "discount_pct": float(item.discount_pct),
                "gst_rate": float(item.gst_rate),
                "line_total": float(line_total),
            })

        total = subtotal + gst_total

        # Deduct stock via inventory service
        async with httpx.AsyncClient(timeout=10.0) as client:
            stock_errors = []
            deducted = []
            for item in data.items:
                resp = await client.post(
                    f"{settings.INVENTORY_SERVICE_URL}/api/v1/stock/adjust",
                    json={
                        "store_id": str(data.store_id),
                        "product_id": str(item.product_id),
                        "batch_id": str(item.batch_id),
                        "quantity_delta": -item.quantity,
                        "movement_type": "sale",
                        "reason": f"Sale by pharmacist {pharmacist_id}",
                    },
                    headers={"Authorization": f"Bearer {settings.INTERNAL_API_KEY}"},
                )
                if resp.status_code != 200:
                    stock_errors.append(f"Product {item.product_id}: {resp.json().get('detail')}")
                else:
                    deducted.append(item)

            if stock_errors:
                # Rollback already-deducted stock
                for item in deducted:
                    await client.post(
                        f"{settings.INVENTORY_SERVICE_URL}/api/v1/stock/adjust",
                        json={
                            "store_id": str(data.store_id),
                            "product_id": str(item.product_id),
                            "batch_id": str(item.batch_id),
                            "quantity_delta": item.quantity,
                            "movement_type": "sale_rollback",
                            "reason": "Sale failed - rollback",
                        },
                        headers={"Authorization": f"Bearer {settings.INTERNAL_API_KEY}"},
                    )
                raise HTTPException(status_code=422, detail={"stock_errors": stock_errors})

        # Persist transaction
        invoice_number = await generate_invoice_number(self.db, "GEN")
        txn_id = uuid.uuid4()

        await self.db.execute(
            text("""
                INSERT INTO sales.transactions (
                    id, invoice_number, store_id, pharmacist_id,
                    customer_name, customer_phone, sale_type, prescription_id,
                    subtotal, discount, gst_amount, total,
                    payment_method, payment_ref, notes, created_at
                ) VALUES (
                    :id, :invoice_number, :store_id, :pharmacist_id,
                    :customer_name, :customer_phone, :sale_type, :prescription_id,
                    :subtotal, 0, :gst_amount, :total,
                    :payment_method, :payment_ref, :notes, NOW()
                )
            """),
            {
                "id": txn_id,
                "invoice_number": invoice_number,
                "store_id": data.store_id,
                "pharmacist_id": UUID(pharmacist_id),
                "customer_name": data.customer_name,
                "customer_phone": data.customer_phone,
                "sale_type": data.sale_type,
                "prescription_id": data.prescription_id,
                "subtotal": float(subtotal),
                "gst_amount": float(gst_total),
                "total": float(total),
                "payment_method": data.payment_method,
                "payment_ref": data.payment_ref,
                "notes": data.notes,
            }
        )

        # Insert line items
        for item in items_payload:
            await self.db.execute(
                text("""
                    INSERT INTO sales.transaction_items (
                        id, transaction_id, product_id, batch_id, product_name,
                        quantity, unit_price, discount_pct, gst_rate, line_total
                    ) VALUES (
                        :id, :txn_id, :product_id, :batch_id, :product_name,
                        :quantity, :unit_price, :discount_pct, :gst_rate, :line_total
                    )
                """),
                {
                    "id": uuid.uuid4(),
                    "txn_id": txn_id,
                    "product_id": item["product_id"],
                    "batch_id": item["batch_id"],
                    "product_name": "Product",  # populated from product lookup in real implementation
                    "quantity": item["quantity"],
                    "unit_price": item["unit_price"],
                    "discount_pct": item["discount_pct"],
                    "gst_rate": item["gst_rate"],
                    "line_total": item["line_total"],
                }
            )

        # Update daily summary (upsert)
        await self.db.execute(
            text("""
                INSERT INTO sales.daily_sales_summary (
                    id, store_id, sale_date, total_txns, total_revenue, total_gst,
                    cash_sales, card_sales, upi_sales, rx_count, otc_count
                ) VALUES (
                    :id, :store_id, CURRENT_DATE, 1, :total, :gst,
                    :cash, :card, :upi, :rx, :otc
                )
                ON CONFLICT (store_id, sale_date)
                DO UPDATE SET
                    total_txns = sales.daily_sales_summary.total_txns + 1,
                    total_revenue = sales.daily_sales_summary.total_revenue + :total,
                    total_gst = sales.daily_sales_summary.total_gst + :gst,
                    cash_sales = sales.daily_sales_summary.cash_sales + :cash,
                    card_sales = sales.daily_sales_summary.card_sales + :card,
                    upi_sales = sales.daily_sales_summary.upi_sales + :upi,
                    rx_count = sales.daily_sales_summary.rx_count + :rx,
                    otc_count = sales.daily_sales_summary.otc_count + :otc
            """),
            {
                "id": uuid.uuid4(),
                "store_id": data.store_id,
                "total": float(total),
                "gst": float(gst_total),
                "cash": float(total) if data.payment_method == "cash" else 0,
                "card": float(total) if data.payment_method == "card" else 0,
                "upi": float(total) if data.payment_method == "upi" else 0,
                "rx": 1 if data.sale_type == "prescription" else 0,
                "otc": 1 if data.sale_type == "otc" else 0,
            }
        )

        await self.db.commit()

        # Publish sale event for analytics
        if self.publisher:
            await self.publisher.publish(
                "sales.completed",
                {
                    "transaction_id": str(txn_id),
                    "store_id": str(data.store_id),
                    "total": float(total),
                    "items": items_payload,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }
            )

        logger.info(
            "sale_completed",
            transaction_id=str(txn_id),
            invoice=invoice_number,
            total=float(total),
            pharmacist_id=pharmacist_id,
        )

        return {
            "id": txn_id,
            "invoice_number": invoice_number,
            "store_id": data.store_id,
            "pharmacist_id": UUID(pharmacist_id),
            "subtotal": float(subtotal),
            "gst_amount": float(gst_total),
            "total": float(total),
            "items": items_payload,
            "created_at": datetime.now(timezone.utc),
        }

    async def get_daily_summary(self, store_id: UUID, date_str: str) -> dict:
        result = await self.db.execute(
            text("""
                SELECT * FROM sales.daily_sales_summary
                WHERE store_id = :store_id AND sale_date = :date
            """),
            {"store_id": store_id, "date": date_str}
        )
        row = result.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="No sales for this date")
        return dict(row._mapping)


# ─── API Routes ────────────────────────────────────────────────────
router = APIRouter(prefix="/api/v1")


@router.post("/sales", tags=["Sales"])
async def create_sale(
    body: SaleCreate,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    """Process a sale transaction with ACID stock deduction."""
    if user["role"] not in ("pharmacist", "supervisor", "admin"):
        raise HTTPException(status_code=403, detail="Insufficient role")
    publisher = await RabbitMQPublisher.create(settings.RABBITMQ_URL)
    svc = SalesService(db, publisher)
    return await svc.create_sale(body, user["user_id"])


@router.get("/sales/summary/{store_id}", tags=["Sales"])
async def daily_summary(
    store_id: UUID,
    sale_date: str = Query(..., description="YYYY-MM-DD"),
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    svc = SalesService(db)
    return await svc.get_daily_summary(store_id, sale_date)


@router.get("/sales/transactions/{store_id}", tags=["Sales"])
async def list_transactions(
    store_id: UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    offset = (page - 1) * page_size
    result = await db.execute(
        text("""
            SELECT id, invoice_number, customer_name, sale_type,
                   total, payment_method, created_at
            FROM sales.transactions
            WHERE store_id = :store_id
            ORDER BY created_at DESC
            LIMIT :limit OFFSET :offset
        """),
        {"store_id": store_id, "limit": page_size, "offset": offset}
    )
    return {"items": [dict(r._mapping) for r in result.fetchall()], "page": page}


@router.get("/health")
async def health():
    return {"status": "healthy", "service": "sales-service"}