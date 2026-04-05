"""Auth service API routes"""
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from security import decode_token
from schemas.auth import (
    ChangePasswordRequest,
    RefreshRequest,
    TokenResponse,
    UserCreate,
    UserLogin,
    UserResponse,
    VerifyTokenRequest,
    VerifyTokenResponse,
)
from services.auth_service import AuthService


async def get_db():
    """Provide an AsyncSession dependency by delegating to the project's database helper.
    This imports lazily so module import order doesn't break during startup.
    """
    from database import async_session

    async with async_session() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


router = APIRouter()


def get_auth_service(db: AsyncSession = Depends(get_db)) -> AuthService:
    return AuthService(db)


@router.post("/auth/register", response_model=UserResponse, status_code=201, tags=["Auth"])
async def register(
    body: UserCreate,
    request: Request,
    authorization: Optional[str] = Header(None),
    svc: AuthService = Depends(get_auth_service),
):
    """
    Register a new user. Public for first admin; subsequent admin/supervisor
    creation requires an admin JWT in Authorization header.
    """
    requesting_role = None
    if authorization and authorization.startswith("Bearer "):
        try:
            token_data = decode_token(authorization.split(" ")[1])
            requesting_role = token_data.role
        except ValueError:
            pass

    user = await svc.register(body, requesting_role=requesting_role)
    return user


@router.post("/auth/login", response_model=TokenResponse, tags=["Auth"])
async def login(
    body: UserLogin,
    request: Request,
    svc: AuthService = Depends(get_auth_service),
):
    """Authenticate and receive JWT access + refresh tokens."""
    client_ip = request.client.host if request.client else None
    return await svc.login(body.email, body.password, ip=client_ip)


@router.post("/auth/refresh", response_model=TokenResponse, tags=["Auth"])
async def refresh_token(
    body: RefreshRequest,
    svc: AuthService = Depends(get_auth_service),
):
    """Exchange a valid refresh token for a new token pair (rotation)."""
    return await svc.refresh(body.refresh_token)


@router.post("/auth/logout", status_code=204, tags=["Auth"])
async def logout(
    authorization: str = Header(...),
    svc: AuthService = Depends(get_auth_service),
):
    """Revoke the current access token (blacklist JWT ID)."""
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=400, detail="Invalid Authorization header")
    await svc.logout(authorization.split(" ")[1])


@router.post("/auth/verify", response_model=VerifyTokenResponse, tags=["Internal"])
async def verify_token(
    body: VerifyTokenRequest,
    svc: AuthService = Depends(get_auth_service),
):
    """
    Internal endpoint for other services to verify a JWT.
    Returns user identity if valid.
    """
    result = await svc.verify_token(body.token)
    if result:
        return VerifyTokenResponse(**result)
    return VerifyTokenResponse(valid=False)


@router.get("/users/me", response_model=UserResponse, tags=["Users"])
async def get_me(
    authorization: str = Header(...),
    db: AsyncSession = Depends(get_db),
):
    """Get the currently authenticated user's profile."""
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")
    try:
        token_data = decode_token(authorization.split(" ")[1])
    except ValueError:
        raise HTTPException(status_code=401, detail="Invalid token")

    from sqlalchemy import select
    from models.user import User
    user = await db.scalar(select(User).where(User.id == token_data.user_id))
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return user