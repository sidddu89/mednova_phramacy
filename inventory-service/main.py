"""
Inventory Service — products, batches, stock, alerts
Port: 8002
"""
from contextlib import asynccontextmanager
from typing import List, Optional
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import and_, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import async_session, engine
from app.core.logging import get_logger
from app.core.messaging import RabbitMQPublisher
from app.models.inventory import (
    Category, Product, ProductBatch, Stock, StockMovement, StockSummary
)
from app.schemas.inventory import (
    BatchCreate, BatchResponse, LowStockAlert, ProductCreate,
    ProductResponse, StockAdjust, StockResponse, StockMovementResponse
)

logger = get_logger(__name__)


# ─── Authentication dependency ────────────────────────────────────
async def get_current_user(request: Request) -> dict:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing token")
    token = auth.split(" ")[1]
    async with httpx.AsyncClient(timeout=5.0) as client:
        try:
            resp = await client.post(
                f"{settings.AUTH_SERVICE_URL}/api/v1/auth/verify",
                json={"token": token},
            )
            data = resp.json()
            if not data.get("valid"):
                raise HTTPException(status_code=401, detail="Invalid token")
            return data
        except httpx.RequestError:
            raise HTTPException(status_code=503, detail="Auth service unavailable")


def require_roles(*roles: str):
    async def dependency(user: dict = Depends(get_current_user)) -> dict:
        if user["role"] not in roles and user["role"] != "admin":
            raise HTTPException(status_code=403, detail=f"Role '{user['role']}' not permitted")
        return user
    return dependency


# ─── Database dependency ───────────────────────────────────────────
async def get_db():
    async with async_session() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


# ─── Service class ─────────────────────────────────────────────────
class InventoryService:

    def __init__(self, db: AsyncSession, publisher: Optional[RabbitMQPublisher] = None):
        self.db = db
        self.publisher = publisher

    async def create_product(self, data: ProductCreate) -> Product:
        existing = await self.db.scalar(select(Product).where(Product.sku == data.sku))
        if existing:
            raise HTTPException(status_code=409, detail=f"SKU '{data.sku}' already exists")
        product = Product(**data.model_dump())
        self.db.add(product)
        await self.db.commit()
        await self.db.refresh(product)
        logger.info("product_created", sku=data.sku, product_id=str(product.id))
        return product

    async def add_batch(self, product_id: UUID, data: BatchCreate) -> ProductBatch:
        product = await self.db.get(Product, product_id)
        if not product:
            raise HTTPException(status_code=404, detail="Product not found")
        batch = ProductBatch(product_id=product_id, **data.model_dump())
        self.db.add(batch)
        await self.db.flush()
        await self.db.commit()
        await self.db.refresh(batch)
        return batch

    async def adjust_stock(
        self, store_id: UUID, product_id: UUID, batch_id: UUID,
        qty_delta: int, movement_type: str, performed_by: UUID,
        reference_id: Optional[UUID] = None, reason: Optional[str] = None,
    ) -> Stock:
        """
        ACID-compliant stock adjustment with automatic low-stock alerting.
        Uses SELECT FOR UPDATE to prevent race conditions.
        """
        from sqlalchemy import text
        async with self.db.begin():
            # Lock the stock row
            stmt = (
                select(Stock)
                .where(
                    and_(
                        Stock.store_id == store_id,
                        Stock.product_id == product_id,
                        Stock.batch_id == batch_id,
                    )
                )
                .with_for_update()
            )
            stock = await self.db.scalar(stmt)

            if stock is None:
                if qty_delta < 0:
                    raise HTTPException(status_code=400, detail="Stock record not found")
                stock = Stock(
                    store_id=store_id,
                    product_id=product_id,
                    batch_id=batch_id,
                    quantity=0,
                )
                self.db.add(stock)
                await self.db.flush()

            new_qty = stock.quantity + qty_delta
            if new_qty < 0:
                raise HTTPException(
                    status_code=422,
                    detail=f"Insufficient stock. Available: {stock.quantity}, Requested: {abs(qty_delta)}"
                )

            stock.quantity = new_qty

            # Log movement
            movement = StockMovement(
                store_id=store_id,
                product_id=product_id,
                batch_id=batch_id,
                quantity_delta=qty_delta,
                movement_type=movement_type,
                reference_id=reference_id,
                reason=reason,
                performed_by=performed_by,
            )
            self.db.add(movement)

            # Update summary
            await self.db.execute(
                text("""
                    INSERT INTO inventory.stock_summary (store_id, product_id, total_quantity, updated_at)
                    VALUES (:store_id, :product_id, :qty, NOW())
                    ON CONFLICT (store_id, product_id)
                    DO UPDATE SET
                        total_quantity = inventory.stock_summary.total_quantity + :delta,
                        updated_at = NOW()
                """),
                {"store_id": store_id, "product_id": product_id, "qty": new_qty, "delta": qty_delta}
            )

        # Check low-stock threshold and publish event
        product = await self.db.get(Product, product_id)
        if product and new_qty <= product.min_stock_level and self.publisher:
            await self.publisher.publish(
                "inventory.low_stock",
                {
                    "store_id": str(store_id),
                    "product_id": str(product_id),
                    "product_name": product.name,
                    "current_qty": new_qty,
                    "min_level": product.min_stock_level,
                    "reorder_qty": product.reorder_quantity,
                }
            )
            logger.warning(
                "low_stock_alert_triggered",
                product_id=str(product_id),
                store_id=str(store_id),
                qty=new_qty,
            )

        return stock

    async def get_expiring_batches(self, days_ahead: int = 30) -> List[dict]:
        from sqlalchemy import text
        result = await self.db.execute(
            text("""
                SELECT
                    p.name as product_name,
                    p.sku,
                    b.batch_number,
                    b.expiry_date,
                    s.store_id,
                    s.quantity,
                    (b.expiry_date - CURRENT_DATE) AS days_to_expiry
                FROM inventory.product_batches b
                JOIN inventory.products p ON p.id = b.product_id
                JOIN inventory.stock s ON s.batch_id = b.id
                WHERE b.expiry_date BETWEEN CURRENT_DATE AND CURRENT_DATE + :days
                    AND s.quantity > 0
                ORDER BY b.expiry_date ASC
            """),
            {"days": days_ahead}
        )
        return [dict(r._mapping) for r in result.fetchall()]

    async def search_products(self, q: str, limit: int = 20) -> List[Product]:
        from sqlalchemy import text
        # Prefer full-text search, fallback to trigram
        result = await self.db.execute(
            select(Product)
            .where(
                Product.search_vector.op("@@")(func.plainto_tsquery("english", q))
            )
            .order_by(
                func.ts_rank(Product.search_vector, func.plainto_tsquery("english", q)).desc()
            )
            .limit(limit)
        )
        products = result.scalars().all()
        if not products:
            # Trigram fallback
            result = await self.db.execute(
                select(Product)
                .where(Product.name.ilike(f"%{q}%"))
                .limit(limit)
            )
            products = result.scalars().all()
        return products


# ─── FastAPI App ───────────────────────────────────────────────────
router = APIRouter(prefix="/api/v1")


@router.post("/products", response_model=ProductResponse, status_code=201, tags=["Products"])
async def create_product(
    body: ProductCreate,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_roles("supervisor", "admin")),
):
    svc = InventoryService(db)
    return await svc.create_product(body)


@router.get("/products/search", response_model=List[ProductResponse], tags=["Products"])
async def search_products(
    q: str = Query(..., min_length=2),
    limit: int = Query(20, le=100),
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    svc = InventoryService(db)
    return await svc.search_products(q, limit)


@router.get("/products/{product_id}", response_model=ProductResponse, tags=["Products"])
async def get_product(
    product_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    product = await db.get(Product, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    return product


@router.post("/products/{product_id}/batches", response_model=BatchResponse, status_code=201, tags=["Batches"])
async def add_batch(
    product_id: UUID,
    body: BatchCreate,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_roles("supervisor", "warehouse_staff")),
):
    svc = InventoryService(db)
    return await svc.add_batch(product_id, body)


@router.post("/stock/adjust", response_model=StockResponse, tags=["Stock"])
async def adjust_stock(
    body: StockAdjust,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_roles("pharmacist", "supervisor", "warehouse_staff")),
):
    publisher = await RabbitMQPublisher.create(settings.RABBITMQ_URL)
    svc = InventoryService(db, publisher)
    result = await svc.adjust_stock(
        store_id=body.store_id,
        product_id=body.product_id,
        batch_id=body.batch_id,
        qty_delta=body.quantity_delta,
        movement_type=body.movement_type,
        performed_by=UUID(user["user_id"]),
        reference_id=body.reference_id,
        reason=body.reason,
    )
    return result


@router.get("/stock/expiring", tags=["Alerts"])
async def get_expiring_batches(
    days: int = Query(30, ge=1, le=90),
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_roles("supervisor", "pharmacist")),
):
    svc = InventoryService(db)
    return {"items": await svc.get_expiring_batches(days)}


@router.get("/stock/{store_id}", response_model=List[StockResponse], tags=["Stock"])
async def get_store_stock(
    store_id: UUID,
    low_stock_only: bool = False,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    stmt = select(Stock).where(Stock.store_id == store_id)
    if low_stock_only:
        # Join with product to check against min_stock_level
        from sqlalchemy import join
        stmt = (
            select(Stock)
            .join(Product, Stock.product_id == Product.id)
            .where(
                and_(
                    Stock.store_id == store_id,
                    Stock.quantity <= Product.min_stock_level,
                )
            )
        )
    result = await db.execute(stmt)
    return result.scalars().all()


@router.get("/health")
async def health():
    return {"status": "healthy", "service": "inventory-service"}