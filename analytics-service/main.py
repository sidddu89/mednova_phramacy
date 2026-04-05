"""
Analytics / BI Service — Revenue, Fast-movers, Dead Stock, Store Performance
Port: 8007
"""
from datetime import date, timedelta
from typing import List, Optional
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import async_session
from app.core.logging import get_logger

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1")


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
        finally:
            await session.close()


@router.get("/analytics/revenue", tags=["Analytics"])
async def revenue_analytics(
    store_id: Optional[UUID] = None,
    start_date: date = Query(default_factory=lambda: date.today() - timedelta(days=30)),
    end_date: date = Query(default_factory=date.today),
    group_by: str = Query("day", pattern="^(day|week|month)$"),
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    """Revenue analytics with time-series breakdown."""
    trunc_map = {"day": "day", "week": "week", "month": "month"}
    trunc = trunc_map[group_by]
    store_clause = "AND store_id = :store_id" if store_id else ""

    result = await db.execute(
        text(f"""
            SELECT
                DATE_TRUNC('{trunc}', sale_date)::date as period,
                SUM(total_revenue) as revenue,
                SUM(total_gst) as gst_collected,
                SUM(total_txns) as transactions,
                SUM(rx_count) as rx_sales,
                SUM(otc_count) as otc_sales,
                ROUND(SUM(total_revenue) / NULLIF(SUM(total_txns), 0), 2) as avg_basket
            FROM sales.daily_sales_summary
            WHERE sale_date BETWEEN :start AND :end
                {store_clause}
            GROUP BY DATE_TRUNC('{trunc}', sale_date)
            ORDER BY period ASC
        """),
        {"start": start_date, "end": end_date, "store_id": store_id}
    )
    rows = [dict(r._mapping) for r in result.fetchall()]

    total_revenue = sum(r["revenue"] or 0 for r in rows)
    total_txns = sum(r["transactions"] or 0 for r in rows)

    return {
        "summary": {
            "total_revenue": float(total_revenue),
            "total_transactions": int(total_txns),
            "avg_basket_size": round(float(total_revenue) / max(total_txns, 1), 2),
            "period": {"start": str(start_date), "end": str(end_date)},
        },
        "series": rows,
        "chart_type": "line",
    }


@router.get("/analytics/products/fast-movers", tags=["Analytics"])
async def fast_moving_products(
    store_id: Optional[UUID] = None,
    days: int = Query(30, ge=7, le=90),
    limit: int = Query(20, ge=5, le=100),
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    """Top selling products by quantity and revenue."""
    store_clause = "AND t.store_id = :store_id" if store_id else ""

    result = await db.execute(
        text(f"""
            SELECT
                p.id as product_id,
                p.name,
                p.sku,
                p.unit,
                c.name as category,
                SUM(ti.quantity) as total_units_sold,
                SUM(ti.line_total) as total_revenue,
                COUNT(DISTINCT ti.transaction_id) as order_frequency,
                ROUND(SUM(ti.quantity) / :days, 2) as avg_daily_demand
            FROM sales.transaction_items ti
            JOIN sales.transactions t ON t.id = ti.transaction_id
            JOIN inventory.products p ON p.id = ti.product_id
            LEFT JOIN inventory.categories c ON c.id = p.category_id
            WHERE t.created_at >= NOW() - INTERVAL ':days days'
                {store_clause}
            GROUP BY p.id, p.name, p.sku, p.unit, c.name
            ORDER BY total_units_sold DESC
            LIMIT :limit
        """),
        {"days": days, "store_id": store_id, "limit": limit}
    )
    return {
        "period_days": days,
        "products": [dict(r._mapping) for r in result.fetchall()],
        "chart_type": "bar",
    }


@router.get("/analytics/products/dead-stock", tags=["Analytics"])
async def dead_stock_detection(
    days_threshold: int = Query(60, ge=30, le=180),
    min_stock: int = Query(1, ge=1),
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    """Detect products with no movement for {days_threshold} days (dead stock)."""
    result = await db.execute(
        text("""
            SELECT
                p.id as product_id,
                p.name,
                p.sku,
                ss.total_quantity as current_stock,
                p.unit_price,
                ROUND(ss.total_quantity * p.unit_price, 2) as stock_value,
                MAX(m.created_at) as last_movement,
                (CURRENT_DATE - MAX(m.created_at)::date) as days_since_movement
            FROM inventory.stock_summary ss
            JOIN inventory.products p ON p.id = ss.product_id
            LEFT JOIN inventory.stock_movements m ON m.product_id = p.id
            WHERE ss.total_quantity >= :min_stock
            GROUP BY p.id, p.name, p.sku, ss.total_quantity, p.unit_price
            HAVING MAX(m.created_at) IS NULL
                OR (CURRENT_DATE - MAX(m.created_at)::date) >= :days
            ORDER BY stock_value DESC
            LIMIT 50
        """),
        {"days": days_threshold, "min_stock": min_stock}
    )
    rows = [dict(r._mapping) for r in result.fetchall()]
    total_locked_value = sum(float(r.get("stock_value") or 0) for r in rows)

    return {
        "threshold_days": days_threshold,
        "dead_stock_items": len(rows),
        "total_locked_value": round(total_locked_value, 2),
        "products": rows,
        "recommendation": "Consider markdown pricing or return-to-supplier for high-value dead stock.",
    }


@router.get("/analytics/stores/performance", tags=["Analytics"])
async def store_performance(
    start_date: date = Query(default_factory=lambda: date.today() - timedelta(days=30)),
    end_date: date = Query(default_factory=date.today),
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    """Comparative performance metrics across all 38 stores."""
    if user["role"] not in ("supervisor", "admin"):
        raise HTTPException(status_code=403, detail="Supervisors and admins only")

    result = await db.execute(
        text("""
            SELECT
                s.id as store_id,
                s.code as store_code,
                s.name as store_name,
                s.city,
                COALESCE(SUM(ds.total_revenue), 0) as total_revenue,
                COALESCE(SUM(ds.total_txns), 0) as total_transactions,
                COALESCE(SUM(ds.rx_count), 0) as rx_count,
                COALESCE(SUM(ds.otc_count), 0) as otc_count,
                ROUND(COALESCE(SUM(ds.total_revenue) / NULLIF(SUM(ds.total_txns), 0), 0), 2) as avg_basket,
                ROUND(COALESCE(SUM(ds.total_revenue) / NULLIF(COUNT(ds.sale_date), 0), 0), 2) as avg_daily_revenue,
                RANK() OVER (ORDER BY COALESCE(SUM(ds.total_revenue), 0) DESC) as revenue_rank
            FROM inventory.stores s
            LEFT JOIN sales.daily_sales_summary ds ON ds.store_id = s.id
                AND ds.sale_date BETWEEN :start AND :end
            WHERE s.is_active = TRUE
            GROUP BY s.id, s.code, s.name, s.city
            ORDER BY total_revenue DESC
        """),
        {"start": start_date, "end": end_date}
    )
    stores = [dict(r._mapping) for r in result.fetchall()]

    return {
        "period": {"start": str(start_date), "end": str(end_date)},
        "total_stores": len(stores),
        "stores": stores,
        "chart_type": "bar",
    }


@router.get("/analytics/inventory/turnover", tags=["Analytics"])
async def inventory_turnover(
    store_id: Optional[UUID] = None,
    days: int = Query(30, ge=7, le=90),
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    """Inventory turnover rate: how fast stock is being sold."""
    store_clause = "AND m.store_id = :store_id" if store_id else ""

    result = await db.execute(
        text(f"""
            SELECT
                p.name,
                p.sku,
                ss.total_quantity as current_stock,
                ABS(SUM(CASE WHEN m.movement_type = 'sale' THEN m.quantity_delta ELSE 0 END)) as units_sold,
                CASE
                    WHEN ss.total_quantity > 0
                    THEN ROUND(
                        ABS(SUM(CASE WHEN m.movement_type = 'sale' THEN m.quantity_delta ELSE 0 END))
                        / NULLIF(ss.total_quantity, 0), 2
                    )
                    ELSE 0
                END as turnover_ratio,
                CASE
                    WHEN ABS(SUM(CASE WHEN m.movement_type = 'sale' THEN m.quantity_delta ELSE 0 END)) > 0
                    THEN ROUND(ss.total_quantity / (
                        ABS(SUM(CASE WHEN m.movement_type = 'sale' THEN m.quantity_delta ELSE 0 END)) / :days
                    ))
                    ELSE NULL
                END as days_of_supply
            FROM inventory.stock_summary ss
            JOIN inventory.products p ON p.id = ss.product_id
            LEFT JOIN inventory.stock_movements m ON m.product_id = p.id
                AND m.created_at >= NOW() - INTERVAL ':days days'
                {store_clause}
            GROUP BY p.id, p.name, p.sku, ss.total_quantity
            ORDER BY turnover_ratio DESC
            LIMIT 50
        """),
        {"days": days, "store_id": store_id}
    )
    return {
        "period_days": days,
        "metrics": [dict(r._mapping) for r in result.fetchall()],
    }


@router.get("/health")
async def health():
    return {"status": "healthy", "service": "analytics-service"}