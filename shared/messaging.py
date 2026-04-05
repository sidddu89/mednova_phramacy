"""
RabbitMQ publisher/consumer abstraction.
Topic exchange: pharmacy.events
Routing keys:
  inventory.low_stock
  inventory.near_expiry
  sales.completed
  orders.created
  orders.status_changed
"""
import asyncio
import json
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional
import uuid

import aio_pika
from aio_pika import ExchangeType, Message, DeliveryMode

from app.core.logging import get_logger

logger = get_logger(__name__)

EXCHANGE_NAME = "pharmacy.events"
EXCHANGE_TYPE = ExchangeType.TOPIC


class RabbitMQPublisher:

    def __init__(self, connection: aio_pika.RobustConnection, channel: aio_pika.Channel):
        self._connection = connection
        self._channel = channel
        self._exchange: Optional[aio_pika.Exchange] = None

    @classmethod
    async def create(cls, url: str) -> "RabbitMQPublisher":
        connection = await aio_pika.connect_robust(url)
        channel = await connection.channel()
        publisher = cls(connection, channel)
        publisher._exchange = await channel.declare_exchange(
            EXCHANGE_NAME, EXCHANGE_TYPE, durable=True
        )
        return publisher

    async def publish(self, routing_key: str, payload: Dict[str, Any]) -> None:
        if not self._exchange:
            logger.warning("publisher_not_initialized", routing_key=routing_key)
            return
        body = json.dumps({
            "id": str(uuid.uuid4()),
            "routing_key": routing_key,
            "payload": payload,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }).encode()

        await self._exchange.publish(
            Message(
                body=body,
                content_type="application/json",
                delivery_mode=DeliveryMode.PERSISTENT,
                message_id=str(uuid.uuid4()),
            ),
            routing_key=routing_key,
        )
        logger.debug("message_published", routing_key=routing_key)

    async def close(self) -> None:
        await self._channel.close()
        await self._connection.close()


class RabbitMQConsumer:

    def __init__(self, url: str, queue_name: str, routing_keys: list[str]):
        self.url = url
        self.queue_name = queue_name
        self.routing_keys = routing_keys
        self._handlers: Dict[str, Callable] = {}

    def register_handler(self, routing_key: str, handler: Callable) -> None:
        self._handlers[routing_key] = handler

    async def start(self) -> None:
        connection = await aio_pika.connect_robust(self.url)
        channel = await connection.channel()
        await channel.set_qos(prefetch_count=10)

        exchange = await channel.declare_exchange(EXCHANGE_NAME, EXCHANGE_TYPE, durable=True)
        queue = await channel.declare_queue(self.queue_name, durable=True)

        for rk in self.routing_keys:
            await queue.bind(exchange, routing_key=rk)

        async def on_message(message: aio_pika.IncomingMessage):
            async with message.process():
                try:
                    data = json.loads(message.body.decode())
                    rk = data.get("routing_key", message.routing_key)
                    handler = self._handlers.get(rk) or self._handlers.get("#")
                    if handler:
                        await handler(data["payload"])
                    else:
                        logger.warning("no_handler_for_routing_key", routing_key=rk)
                except Exception as e:
                    logger.error("message_processing_failed", error=str(e))
                    # Nack with requeue=False sends to dead-letter queue
                    await message.nack(requeue=False)

        await queue.consume(on_message)
        logger.info("consumer_started", queue=self.queue_name, keys=self.routing_keys)

        try:
            await asyncio.Future()  # run forever
        finally:
            await connection.close()