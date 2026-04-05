"""
Security utilities: JWT creation/verification, password hashing,
token blacklisting via Redis.
"""
import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional
from uuid import UUID

import redis.asyncio as aioredis
from jose import JWTError, jwt
from passlib.context import CryptContext
from pydantic import BaseModel

from config import settings
# from logging import get_logger

import logging
logger = logging.getLogger(__name__)

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto", bcrypt__rounds=settings.BCRYPT_ROUNDS)


class TokenData(BaseModel):
    user_id: str
    email: str
    role: str
    store_id: Optional[str] = None
    jti: str  # JWT ID for revocation


def hash_password(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return pwd_context.verify(plain_password, hashed_password)


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (
        expires_delta or timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    jti = secrets.token_urlsafe(16)
    to_encode.update({"exp": expire, "iat": datetime.now(timezone.utc), "jti": jti})
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm=settings.ALGORITHM)


def create_refresh_token() -> tuple[str, str]:
    """Returns (raw_token, hashed_token)"""
    raw = secrets.token_urlsafe(32)
    hashed = hashlib.sha256(raw.encode()).hexdigest()
    return raw, hashed


def decode_token(token: str) -> TokenData:
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
        return TokenData(
            user_id=payload["sub"],
            email=payload["email"],
            role=payload["role"],
            store_id=payload.get("store_id"),
            jti=payload["jti"],
        )
    except JWTError as e:
        logger.warning("jwt_decode_failed", error=str(e))
        raise ValueError(f"Invalid token: {e}")


class TokenBlacklist:
    """Redis-backed JWT revocation list."""

    def __init__(self, redis_url: str):
        self.redis = aioredis.from_url(redis_url, decode_responses=True)

    async def revoke(self, jti: str, expire_seconds: int = 1800) -> None:
        await self.redis.setex(f"bl:{jti}", expire_seconds, "1")

    async def is_revoked(self, jti: str) -> bool:
        return await self.redis.exists(f"bl:{jti}") == 1

    async def close(self):
        await self.redis.close()


_token_blacklist: Optional[TokenBlacklist] = None


def get_token_blacklist() -> TokenBlacklist:
    global _token_blacklist
    if _token_blacklist is None:
        _token_blacklist = TokenBlacklist(settings.REDIS_URL)
    return _token_blacklist