"""Auth business logic — service layer"""
import hashlib
from datetime import datetime, timedelta, timezone
from typing import Optional
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
# from app.core.logging import get_logger
from security import (
    create_access_token,
    create_refresh_token,
    decode_token,
    get_token_blacklist,
    hash_password,
    verify_password,
)
from models.user import AuditLog, RefreshToken, User, UserRole
from schemas.auth import TokenResponse, UserCreate
import logging

# Use the standard library API name
logger = logging.getLogger(__name__)


class AuthService:

    def __init__(self, db: AsyncSession):
        self.db = db

    async def register(self, data: UserCreate, requesting_role: Optional[str] = None) -> User:
        """Register a new user. Only admins can create admin/supervisor accounts."""
        # Role elevation guard
        if data.role in ("admin", "supervisor") and requesting_role != "admin":
            from fastapi import HTTPException
            raise HTTPException(status_code=403, detail="Only admins can create admin/supervisor accounts")

        existing = await self.db.scalar(select(User).where(User.email == data.email))
        if existing:
            from fastapi import HTTPException
            raise HTTPException(status_code=409, detail="Email already registered")

        user = User(
            email=data.email,
            hashed_password=hash_password(data.password),
            role=UserRole(data.role),
            store_id=data.store_id,
        )
        self.db.add(user)
        await self.db.flush()
        await self._audit(user.id, "user_register", "user", str(user.id), True)
        await self.db.commit()
        await self.db.refresh(user)
        logger.info("user_registered", user_id=str(user.id), role=data.role)
        return user

    async def login(self, email: str, password: str, ip: Optional[str] = None) -> TokenResponse:
        user = await self.db.scalar(select(User).where(User.email == email))

        if not user or not verify_password(password, user.hashed_password):
            await self._audit(None, "login_failed", "user", email, False, {"ip": ip})
            from fastapi import HTTPException
            raise HTTPException(status_code=401, detail="Invalid credentials")

        if not user.is_active:
            from fastapi import HTTPException
            raise HTTPException(status_code=403, detail="Account is disabled")

        # Create tokens
        access_token = create_access_token({
            "sub": str(user.id),
            "email": user.email,
            "role": user.role.value,
            "store_id": str(user.store_id) if user.store_id else None,
        })
        raw_refresh, hashed_refresh = create_refresh_token()

        # Persist refresh token
        rt = RefreshToken(
            user_id=user.id,
            token_hash=hashed_refresh,
            expires_at=datetime.now(timezone.utc) + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS),
        )
        self.db.add(rt)

        # Update last login
        await self.db.execute(
            update(User).where(User.id == user.id).values(last_login=datetime.now(timezone.utc))
        )

        await self._audit(user.id, "login_success", "user", str(user.id), True, {"ip": ip})
        await self.db.commit()

        logger.info("user_logged_in", user_id=str(user.id), role=user.role.value)
        return TokenResponse(
            access_token=access_token,
            refresh_token=raw_refresh,
            expires_in=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        )

    async def refresh(self, raw_token: str) -> TokenResponse:
        hashed = hashlib.sha256(raw_token.encode()).hexdigest()
        stmt = (
            select(RefreshToken)
            .where(RefreshToken.token_hash == hashed)
            .where(RefreshToken.revoked == False)
            .where(RefreshToken.expires_at > datetime.now(timezone.utc))
        )
        rt = await self.db.scalar(stmt)
        if not rt:
            from fastapi import HTTPException
            raise HTTPException(status_code=401, detail="Invalid or expired refresh token")

        user = await self.db.get(User, rt.user_id)
        if not user or not user.is_active:
            from fastapi import HTTPException
            raise HTTPException(status_code=403, detail="Account disabled")

        # Rotate refresh token (one-time use)
        rt.revoked = True
        raw_new, hashed_new = create_refresh_token()
        new_rt = RefreshToken(
            user_id=user.id,
            token_hash=hashed_new,
            expires_at=datetime.now(timezone.utc) + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS),
        )
        self.db.add(new_rt)

        access_token = create_access_token({
            "sub": str(user.id),
            "email": user.email,
            "role": user.role.value,
            "store_id": str(user.store_id) if user.store_id else None,
        })
        await self.db.commit()

        return TokenResponse(
            access_token=access_token,
            refresh_token=raw_new,
            expires_in=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        )

    async def logout(self, token: str) -> None:
        try:
            data = decode_token(token)
            bl = get_token_blacklist()
            await bl.revoke(data.jti, settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60)
        except ValueError:
            pass  # Already invalid token

    async def verify_token(self, token: str) -> Optional[dict]:
        try:
            data = decode_token(token)
            bl = get_token_blacklist()
            if await bl.is_revoked(data.jti):
                return None
            return {
                "valid": True,
                "user_id": data.user_id,
                "email": data.email,
                "role": data.role,
                "store_id": data.store_id,
            }
        except ValueError:
            return None

    async def _audit(
        self,
        user_id: Optional[UUID],
        action: str,
        resource: str,
        resource_id: str,
        success: bool,
        details: Optional[dict] = None,
    ) -> None:
        log = AuditLog(
            user_id=user_id,
            action=action,
            resource=resource,
            resource_id=resource_id,
            success=success,
            details=details,
        )
        self.db.add(log)