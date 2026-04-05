"""
Notification Service — Event-driven alert delivery
Port: 8006
Consumes: inventory.low_stock, inventory.near_expiry, orders.status_changed
Sends:    Email, in-app notifications, webhook (extensible)
"""
import asyncio
import smtplib
from contextlib import asynccontextmanager
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any, Dict, Optional

import aio_pika
from fastapi import FastAPI, APIRouter
from pydantic import BaseModel
from sqlalchemy import text

from app.core.config import settings
from app.core.database import async_session
from app.core.logging import get_logger

logger = get_logger(__name__)
router = APIRouter(prefix="/api/v1")


class NotificationEvent(BaseModel):
    event_type: str
    severity: str
    title: str
    message: str
    store_id: Optional[str] = None
    product_id: Optional[str] = None
    metadata: Dict[str, Any] = {}


class EmailSender:

    def __init__(self, host: str, port: int):
        self.host = host
        self.port = port

    def send(self, to: str, subject: str, body_html: str) -> bool:
        try:
            msg = MIMEMultipart("alternative")
            msg["Subject"] = subject
            msg["From"] = "pharmacy-alerts@pharmacy.local"
            msg["To"] = to
            msg.attach(MIMEText(body_html, "html"))

            with smtplib.SMTP(self.host, self.port, timeout=10) as server:
                server.sendmail(msg["From"], [to], msg.as_string())
            return True
        except Exception as e:
            logger.error("email_send_failed", to=to, subject=subject, error=str(e))
            return False


email_sender = EmailSender(settings.SMTP_HOST, settings.SMTP_PORT)


async def persist_notification(event: NotificationEvent) -> None:
    async with async_session() as db:
        await db.execute(
            text("""
                INSERT INTO auth.audit_log (action, resource, resource_id, success, details, created_at)
                VALUES ('notification_sent', :event_type, :store_id, TRUE, :details, NOW())
            """),
            {
                "event_type": event.event_type,
                "store_id": event.store_id,
                "details": event.model_dump_json(),
            }
        )
        await db.commit()


async def handle_low_stock(payload: Dict[str, Any]) -> None:
    """Process low stock event and send alert."""
    event = NotificationEvent(
        event_type="low_stock",
        severity="warning",
        title=f"Low Stock Alert: {payload.get('product_name', 'Unknown')}",
        message=(
            f"Product '{payload['product_name']}' (ID: {payload['product_id']}) "
            f"at Store {payload['store_id']} has dropped to {payload['current_qty']} units. "
            f"Minimum threshold: {payload['min_level']}. "
            f"Reorder quantity: {payload['reorder_qty']}."
        ),
        store_id=payload.get("store_id"),
        product_id=payload.get("product_id"),
        metadata=payload,
    )

    # Send email to store supervisor (in real impl, look up supervisor email from user service)
    html = f"""
    <html><body>
    <h2 style="color:#e74c3c;">⚠️ Low Stock Alert</h2>
    <p><strong>Product:</strong> {event.metadata.get('product_name')}</p>
    <p><strong>Current Stock:</strong> {event.metadata.get('current_qty')} units</p>
    <p><strong>Minimum Level:</strong> {event.metadata.get('min_level')} units</p>
    <p><strong>Recommended Reorder:</strong> {event.metadata.get('reorder_qty')} units</p>
    <p><strong>Store:</strong> {event.metadata.get('store_id')}</p>
    <hr/>
    <p style="color:#7f8c8d;font-size:12px;">
        This is an automated alert from Pharmacy Operations Platform.
        A replenishment order may be automatically created.
    </p>
    </body></html>
    """
    email_sender.send(
        to="supervisor@pharmacy.local",
        subject=f"[PHARMACY ALERT] Low Stock: {payload.get('product_name')}",
        body_html=html,
    )

    await persist_notification(event)
    logger.info("low_stock_notification_sent", product_id=payload.get("product_id"))

    # Also trigger auto-replenishment order via order service
    import httpx
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            await client.post(
                f"{settings.ORDER_SERVICE_URL}/api/v1/orders/auto",
                json={
                    "store_id": payload["store_id"],
                    "product_id": payload["product_id"],
                    "quantity": payload["reorder_qty"],
                    "reason": "Auto-triggered by low stock alert",
                },
                headers={"Authorization": f"Bearer {settings.INTERNAL_API_KEY}"},
            )
    except Exception as e:
        logger.warning("auto_replenishment_trigger_failed", error=str(e))


async def handle_order_status(payload: Dict[str, Any]) -> None:
    """Notify relevant parties when order status changes."""
    status = payload.get("status")
    order_number = payload.get("order_number")

    if status == "dispatched":
        html = f"""
        <html><body>
        <h2 style="color:#2ecc71;">📦 Order Dispatched</h2>
        <p>Order <strong>{order_number}</strong> has been dispatched from the warehouse.</p>
        <p>Expected delivery: 24-48 hours.</p>
        </body></html>
        """
        email_sender.send(
            to="store@pharmacy.local",
            subject=f"[PHARMACY] Order {order_number} Dispatched",
            body_html=html,
        )

    event = NotificationEvent(
        event_type=f"order_{status}",
        severity="info",
        title=f"Order {order_number}: {status.upper()}",
        message=f"Order {order_number} status changed to {status}.",
        store_id=payload.get("store_id"),
        metadata=payload,
    )
    await persist_notification(event)
    logger.info("order_status_notification_sent", order_number=order_number, status=status)


async def start_consumer() -> None:
    """Start RabbitMQ consumer loop."""
    try:
        connection = await aio_pika.connect_robust(settings.RABBITMQ_URL)
        channel = await connection.channel()
        await channel.set_qos(prefetch_count=5)

        exchange = await channel.declare_exchange(
            "pharmacy.events", aio_pika.ExchangeType.TOPIC, durable=True
        )
        queue = await channel.declare_queue(
            "notification-service", durable=True,
            arguments={"x-dead-letter-exchange": "pharmacy.dlx"}
        )

        await queue.bind(exchange, routing_key="inventory.low_stock")
        await queue.bind(exchange, routing_key="inventory.near_expiry")
        await queue.bind(exchange, routing_key="orders.status_changed")

        import json
        handlers = {
            "inventory.low_stock": handle_low_stock,
            "orders.status_changed": handle_order_status,
        }

        async def on_message(message: aio_pika.IncomingMessage):
            async with message.process():
                try:
                    data = json.loads(message.body.decode())
                    rk = data.get("routing_key", message.routing_key)
                    handler = handlers.get(rk)
                    if handler:
                        await handler(data["payload"])
                except Exception as e:
                    logger.error("notification_processing_failed", error=str(e))

        await queue.consume(on_message)
        logger.info("notification_consumer_started")
        await asyncio.Future()
    except Exception as e:
        logger.error("notification_consumer_failed", error=str(e))


@asynccontextmanager
async def lifespan(app: FastAPI):
    asyncio.create_task(start_consumer())
    yield


app = FastAPI(title="Notification Service", lifespan=lifespan)
app.include_router(router)


@router.get("/health")
async def health():
    return {"status": "healthy", "service": "notification-service"}


@router.get("/notifications/recent")
async def recent_notifications(limit: int = 20):
    """View recently sent notifications (from audit log)."""
    async with async_session() as db:
        result = await db.execute(
            text("""
                SELECT action, resource, resource_id, details, created_at
                FROM auth.audit_log
                WHERE action = 'notification_sent'
                ORDER BY created_at DESC
                LIMIT :limit
            """),
            {"limit": limit}
        )
        return [dict(r._mapping) for r in result.fetchall()]