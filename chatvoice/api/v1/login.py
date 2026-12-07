from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from ...api.dependencies import get_current_user
from ...core.config import EnvironmentOption, settings
from ...core.db.database import async_get_db
from ...core.exceptions.http_exceptions import (
    UnauthorizedException,
)

# from ...core.utils import queue
from ...core.schemas import Token
from ...core.security import (
    TokenType,
    authenticate_user,
    blacklist_token,
    create_access_token,
    create_refresh_token,
    verify_token,
)
from ...core.types import UserResponse, UserRole

router = APIRouter(prefix="/auth", tags=["auth"])


# =============================================================================
# Pydantic Models
# =============================================================================


class LoginRequest(BaseModel):
    """JSON login request body for HTMX/Alpine.js frontend."""

    username: str = Field(..., min_length=1, description="Username or email")
    password: str = Field(..., min_length=1, description="User password")


class LoginResponse(BaseModel):
    """Login response with access token and user info."""

    access_token: str
    token_type: str = "bearer"
    username: str
    name: str
    role: UserRole


class MessageResponse(BaseModel):
    """Generic message response."""

    status: str = "success"
    message: str


# =============================================================================
# Helper Functions
# =============================================================================


def clear_refresh_cookie(response: Response) -> None:
    """Clear the refresh token cookie."""
    response.delete_cookie(
        key="refresh_token",
        path="/",  # Must match the path used when setting
        secure=settings.FORCE_HTTPS or settings.ENVIRONMENT != EnvironmentOption.LOCAL,
        httponly=True,
        samesite="lax",
    )


def set_refresh_cookie(response: Response, token: str) -> None:
    """Set the refresh token cookie with proper security settings."""
    max_age = settings.REFRESH_TOKEN_EXPIRE_DAYS * 24 * 60 * 60
    response.set_cookie(
        key="refresh_token",
        value=token,
        httponly=True,
        secure=settings.FORCE_HTTPS or settings.ENVIRONMENT != EnvironmentOption.LOCAL,
        samesite="lax",
        max_age=max_age,
        path="/",
    )


# =============================================================================
# Auth Endpoints (for HTMX/Alpine.js frontend)
# =============================================================================


@router.post("/login/json", response_model=LoginResponse)
async def login_json(
    response: Response,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    data: LoginRequest,
) -> LoginResponse:
    """
    Login endpoint for JSON requests (HTMX/Alpine.js).
    Returns access token and user info, sets refresh token as cookie.
    """
    user = await authenticate_user(
        username_or_email=data.username, password=data.password, db=db
    )
    if not user:
        raise UnauthorizedException("Usuario, email o contraseña incorrectos.")

    access_token = await create_access_token(data={"sub": user["username"]})
    refresh_token = await create_refresh_token(data={"sub": user["username"]})

    set_refresh_cookie(response, refresh_token)

    return LoginResponse(
        access_token=access_token,
        username=user["username"],
        name=user["name"],
        role=user["role"],
    )


@router.post("/login", response_model=Token)
async def login_form(
    response: Response,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    form_data: Annotated[OAuth2PasswordRequestForm, Depends()],
) -> Token:
    """
    Login endpoint for OAuth2 form data (Swagger UI, traditional forms).
    """
    user = await authenticate_user(
        username_or_email=form_data.username, password=form_data.password, db=db
    )
    if not user:
        raise UnauthorizedException("Usuario, email o contraseña incorrectos.")

    access_token = await create_access_token(
        data={"sub": user["username"]},
    )
    refresh_token = await create_refresh_token(data={"sub": user["username"]})

    set_refresh_cookie(response, refresh_token)

    return Token(access_token=access_token, token_type="bearer")


@router.get("/me", response_model=UserResponse)
async def get_current_user_info(
    current_user: Annotated[dict, Depends(get_current_user)],
) -> UserResponse:
    """Get current authenticated user info."""
    return UserResponse(**current_user)


@router.post("/refresh", response_model=Token)
async def refresh_access_token(
    request: Request,
    response: Response,
    db: Annotated[AsyncSession, Depends(async_get_db)],
) -> Token:
    """
    Refresh access token using refresh token from cookie.
    Clears cookie if refresh token is invalid.
    """
    refresh_token = request.cookies.get("refresh_token")
    if not refresh_token:
        clear_refresh_cookie(response)
        raise UnauthorizedException("Refresh token missing.")

    user_data = await verify_token(refresh_token, TokenType.REFRESH, db)
    if not user_data:
        clear_refresh_cookie(response)
        raise UnauthorizedException("Invalid refresh token.")

    new_access_token = await create_access_token(
        data={"sub": user_data.username_or_email}
    )
    return Token(access_token=new_access_token, token_type="bearer")


@router.post("/logout")
async def logout(
    request: Request,
    response: Response,
    db: Annotated[AsyncSession, Depends(async_get_db)],
) -> MessageResponse:
    """Logout: revoke the refresh token (cookie) and the access token (header),
    so copies of either stop working too."""
    refresh_token = request.cookies.get("refresh_token")
    if refresh_token:
        await blacklist_token(refresh_token, db)
    scheme, _, access_token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer" and access_token:
        await blacklist_token(access_token, db)
    clear_refresh_cookie(response)
    return MessageResponse(message="Sesión cerrada exitosamente.")
