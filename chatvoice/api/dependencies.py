from typing import Annotated, Any

from fastapi import Cookie, Depends, WebSocket
from fastapi.exceptions import WebSocketException
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.db.database import async_get_db
from ..core.exceptions.http_exceptions import (
    ForbiddenException,
    UnauthorizedException,
)
from ..core.security import TokenType, decode_ws_token, oauth2_scheme, verify_token
from ..crud.users import crud_users
from ..schemas.user import UserRead
from ..sessions.session import ChatSession
from ..transport.ws import WS


async def get_current_user(
    token: Annotated[str, Depends(oauth2_scheme)],
    db: Annotated[AsyncSession, Depends(async_get_db)],
) -> dict[str, Any]:
    token_data = await verify_token(token, TokenType.ACCESS, db)
    if token_data is None:
        raise UnauthorizedException("User not authenticated.")

    if "@" in token_data.username_or_email:
        user = await crud_users.get(
            db=db,
            email=token_data.username_or_email,
            is_deleted=False,
            is_verified=True,
        )
    else:
        user = await crud_users.get(
            db=db,
            username=token_data.username_or_email,
            is_deleted=False,
            is_verified=True,
        )

    if user:
        return user

    raise UnauthorizedException("User not authenticated.")


def get_session_transport(websocket: WebSocket) -> WS:
    # FastAPI injects the 'websocket' object automatically here
    return websocket.app.state.transport


async def get_ws_session(
    websocket: WebSocket,
    ws_session: str | None = Cookie(default=None),
    transport: WS = Depends(get_session_transport),
) -> ChatSession:
    if not ws_session:
        raise WebSocketException(code=1008, reason="Missing session cookie")

    payload = decode_ws_token(ws_session)
    if not payload:
        raise WebSocketException(code=1008, reason="Invalid or expired token")

    session_id = payload.get("sub")
    if not session_id:
        raise WebSocketException(code=1008, reason="Invalid token")

    # get_session now handles dead session detection
    session = transport.get_session(session_id)
    if not session:
        raise WebSocketException(code=1008, reason="Session expired")

    return session


async def get_current_superuser(
    current_user: Annotated[dict, Depends(get_current_user)],
) -> UserRead:
    if not current_user["role"] == "superuser":
        raise ForbiddenException("You do not have enough privileges.")

    return current_user


async def get_current_admin(
    current_user: Annotated[dict, Depends(get_current_user)],
) -> dict:
    if not current_user["role"] == "admin":
        raise ForbiddenException("You do not have enough privileges.")

    return current_user


async def get_current_editor(
    current_editor: Annotated[dict, Depends(get_current_user)],
) -> dict:
    if not current_editor["role"] == "editor":
        raise ForbiddenException("You do not have enough privileges.")

    return current_editor


async def get_current_editor_or_admin(
    current_user: Annotated[dict, Depends(get_current_user)],
) -> dict:
    """Editor or admin: allowed to create/modify/delete projects and files."""
    if current_user["role"] not in ("editor", "admin"):
        raise ForbiddenException("You do not have enough privileges.")

    return current_user


async def get_current_project_viewer(
    current_user: Annotated[dict, Depends(get_current_user)],
) -> dict:
    """Editor, admin or observer: allowed to view/list/download projects and files."""
    if current_user["role"] not in ("editor", "admin", "observer"):
        raise ForbiddenException("You do not have enough privileges.")

    return current_user
