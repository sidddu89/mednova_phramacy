# shared/core/__init__.py
"""
Shared utilities, base classes, and middleware for all pharmacy services.
Import from this package in each microservice.
"""

from .database import Base, get_async_session, AsyncSession
from .security import verify_jwt_token, create_access_token, TokenData
from .middleware import ServiceMiddleware, CorrelationIDMiddleware
from .exceptions import (
    PharmacyException, NotFoundError, UnauthorizedError,
    ForbiddenError, ValidationError, StockError
)
from .messaging import RabbitMQPublisher, RabbitMQConsumer
from .logging import get_logger, setup_logging