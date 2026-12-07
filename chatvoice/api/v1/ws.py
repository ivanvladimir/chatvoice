import asyncio
import json
import uuid as uuid_pkg
from concurrent.futures import ThreadPoolExecutor
from typing import Annotated

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.websockets import WebSocketState

from ...core.config import EnvironmentOption, settings
from ...core.db.database import async_get_db
from ...core.dependencies.paths import RuntimeContext, get_project_context
from ...core.interpreter import Interpreter
from ...core.logger import get_logger
from ...core.security import TokenType, create_ws_session_token
from ...core.types import UserRole
from ...crud.conversations import crud_conversation_logs
from ...crud.projects import crud_projects
from ...crud.users import crud_users
from ...models.project import ProjectMember
from ...schemas.conversation import (
    ConversationLogCreateInternal,
    ConversationLogListItem,
)
from ...sessions.session import ChatSession
from ...transport.ws import WS
from ...utils.markdown import render_markdown
from ..dependencies import get_current_user, get_session_transport, get_ws_session

router = APIRouter(tags=["health"])

log = get_logger(__name__)


def can_see_debug(current_user: dict, owner_username: str | None) -> bool:
    """Slots and tags can hold participant data: only the project owner and
    staff roles get them."""
    if current_user.get("role") in (UserRole.admin, UserRole.editor, UserRole.observer):
        return True
    return owner_username is not None and current_user["username"] == owner_username


async def _is_team(db: AsyncSession, project: dict, user_id: int) -> bool:
    """Owner or member of the project."""
    if project["owner_id"] == user_id:
        return True
    member = await db.execute(
        select(ProjectMember.id).where(
            ProjectMember.project_id == project["id"],
            ProjectMember.user_id == user_id,
        )
    )
    return member.first() is not None


@router.post("/ws-session/{script}", name="establish_ws_session_")
@router.post("/ws-session/{username}/{script}", name="establish_ws_session")
async def establish_ws_session(
    script: str,
    request: Request,
    response: Response,
    current_user: Annotated[dict, Depends(get_current_user)],
    ctx: Annotated[RuntimeContext, Depends(get_project_context)],
    db: Annotated[AsyncSession, Depends(async_get_db)],
    username: str = None,
):
    # Validate script stays inside conversations/ and exists to fail fast
    conversations_root = settings.resolved_conversation_dir().resolve()
    if ctx.default:
        raw_path = (
            conversations_root / username / script
            if username
            else conversations_root / script
        )
    else:
        raw_path = ctx.root
    script_path = raw_path.resolve()

    if (
        script_path == conversations_root
        or not script_path.is_relative_to(conversations_root)
        or not script_path.is_dir()
    ):
        raise HTTPException(status_code=404, detail=f"Script '{script}' not found")

    user_id = current_user["id"]

    # TODO: Recover settings from environment

    # 1. Resolve the owning Project row (if any -- built-in scripts like
    # hello_world have no Project row) and log this run to the DB.
    project_id = None
    if username:
        owner = await crud_users.get(db, username=username, is_deleted=False)
        if owner:
            project = await crud_projects.get(
                db, project_name=script, owner_id=owner["id"], is_deleted=False
            )
            if project:
                if project["import_status"] != "ready":
                    raise HTTPException(
                        status_code=409,
                        detail="Proyecto no disponible: importación o revisión pendiente",
                    )
                # A draft is hidden from everyone except its owner and members,
                # who need to test it before publishing.
                if not project["is_active"] and not await _is_team(
                    db, project, user_id
                ):
                    raise HTTPException(
                        status_code=409, detail="Proyecto no disponible: borrador"
                    )
                project_id = project["id"]

    session_id = str(uuid_pkg.uuid4())
    conversation_log = await crud_conversation_logs.create(
        db,
        ConversationLogCreateInternal(
            user_id=user_id,
            project_id=project_id,
            script_name=script,
            session_id=session_id,
        ),
        schema_to_select=ConversationLogListItem,
    )

    # 2. Create new session
    # Reads files and queries the DB synchronously: keep it off the event loop.
    try:
        interpreter = await asyncio.to_thread(
            Interpreter,
            script_path,
            user_id=user_id,
            settings={},
            llm_client=request.app.state.llm_client,
            conversation_log_id=conversation_log["id"] if conversation_log else None,
            project_id=project_id,
        )
    except ValueError as e:
        # Bad YAML or script lines (Conversation.check_script): the chat page
        # shows `detail`, so the author sees which line to fix. No run
        # happened, so don't leave an empty conversation in the stats.
        if conversation_log:
            await crud_conversation_logs.db_delete(db, id=conversation_log["id"])
        raise HTTPException(status_code=422, detail=str(e))

    # Atomically replaces any existing session for this user+script -- see
    # SessionManager.create_replacing for why this can't be a separate
    # cleanup-then-create pair of calls.
    session = request.app.state.transport.create_session_replacing(
        user_id, script, interpreter, session_id=session_id
    )
    session.can_debug = can_see_debug(current_user, username)

    # 3. Generate token & set cookie
    # Lifespan comes from settings.WS_SESSION_EXPIRE_MINUTES (see
    # create_ws_session_token). The token only opens the socket: the session is
    # removed when the socket closes, and chatbot.js starts a new run instead
    # of reconnecting.
    ws_token = create_ws_session_token(
        data={
            "sub": session.session_id,
            "username": current_user["username"],
            "type": TokenType.WS_SESSION,
        },
    )

    response = JSONResponse(
        {
            "message": "Session created",
            "status": "ok",
            "session_id": session.session_id,
            "can_debug": session.can_debug,
            # Authors jump from a test run straight to its transcript.
            "log_url": str(
                request.url_for(
                    "conversation_view", conversation_uuid=conversation_log["uuid"]
                )
            )
            if session.can_debug and conversation_log
            else None,
        }
    )

    response.set_cookie(
        key="ws_session",
        value=ws_token,
        path="/",
        httponly=True,
        samesite="lax",
        secure=settings.FORCE_HTTPS or settings.ENVIRONMENT != EnvironmentOption.LOCAL,
    )

    return response


# Create a thread pool outside the endpoint.
#
# These threads spend virtually all their time blocked on a plain
# queue.Queue.get() (session.recv()) waiting for the interpreter thread to
# produce the next message -- no CPU, no I/O, effectively free to hold open.
# A small pool turns into a hard cap on concurrent WebSocket connections
# rather than a resource protection: with too few workers, once that many
# chats are open simultaneously, the next connection's recv() has nowhere
# to run and just hangs indefinitely, which looks exactly like a dropped
# connection to the user. Sized generously since idle-blocked threads cost
# almost nothing.
executor = ThreadPoolExecutor(max_workers=256)


def tuples_to_json(items, sep=":"):
    """
    Converts a list of (label, value) tuples into a dict.

    - If value is a plain (non-dict) type — string, list, number, bool, etc. —
      it's stored as `label: value`.
    - If value is a dict, it gets flattened *internally* (nested keys joined
      with `sep`), and the result is stored under `label` as usual.

    Example:
        [
            ("a", "hello"),
            ("b", [1, 2, 3]),
            ("c", {"x": 1, "y": {"z": 2, "w": [4, 5]}}),
        ]
        ->
        {
            "a": "hello",
            "b": [1, 2, 3],
            "c": {"x": 1, "y:z": 2, "y:w": [4, 5]},
        }
    """

    def _flatten_dict(d, sep):
        flat = {}

        def _walk(prefix, value):
            for k, v in value.items():
                new_key = f"{prefix}{sep}{k}" if prefix else k
                if isinstance(v, dict):
                    _walk(new_key, v)
                else:
                    flat[new_key] = v

        _walk("", d)
        return flat

    result = {}
    for label, value in items:
        if isinstance(value, dict):
            result[label] = _flatten_dict(value, sep)
        else:
            result[label] = value

    return result


def tuples_to_json_string(items, sep=":", **json_kwargs):
    """Same as above, but returns a JSON string."""
    return json.dumps(tuples_to_json(items, sep=sep), **json_kwargs)


@router.websocket("/ws/{script}", name="websocket_endpoint_")
@router.websocket("/ws/{username}/{script}", name="websocket_endpoint")
async def websocket_endpoint(
    websocket: WebSocket,
    script: str,
    username: str = None,
    session: ChatSession = Depends(get_ws_session),
    transport: "WS" = Depends(get_session_transport),
):
    if not session:
        await websocket.close(code=1008, reason="Invalid session")
        return

    await websocket.accept()

    try:
        while True:
            # session.recv() can block for a long time (e.g. waiting on an LLM
            # call). If the client vanishes mid-turn without a clean close
            # handshake, uvicorn's own ping/pong keepalive can time out and
            # tear down the connection without ever surfacing a
            # WebSocketDisconnect to us -- we'd only find out by trying (and
            # failing) to send the next message. Bail out early once we can
            # tell the connection is already gone.
            if websocket.application_state != WebSocketState.CONNECTED:
                log.info(
                    f"WebSocket no longer connected, stopping: {session.session_id}"
                )
                break

            m = await asyncio.get_event_loop().run_in_executor(executor, session.recv)

            if m is None:
                # Script finished on its own (not replaced/stopped): tell the
                # client so it can show an ending instead of "disconnected".
                if not session._stop_event.is_set():
                    await websocket.send_json({"type": "end"})
                break

            cmd = m.get("cmd")
            args = m.get("args", [])

            if cmd == "say" and args:
                _name_system = session.interpreter.settings.get("_name_system", "Bot")
                for msg in args:
                    # Bot text can carry LLM output or echoed participant input:
                    # sanitize like the transcript view does.
                    html_msg = render_markdown(msg)[1]
                    await websocket.send_json(
                        {"type": "message", "user": _name_system, "message": html_msg}
                    )

            elif cmd == "info" and args and session.can_debug:
                json_message = tuples_to_json_string(args)
                await websocket.send_json({"type": "tags", "message": json_message})

            elif cmd == "tag" and args and session.can_debug:
                await websocket.send_json(
                    {"type": "divider", "tag": args[0], "message": "\n".join(args[1:])}
                )

            elif cmd == "listen":
                await websocket.send_json({"type": "listen"})
                data = None
                while websocket.application_state == WebSocketState.CONNECTED:
                    try:
                        data = await asyncio.wait_for(
                            websocket.receive_text(), timeout=30.0
                        )
                        break
                    except asyncio.TimeoutError:
                        # No answer yet -- don't fabricate one and silently
                        # skip the user's turn. But a truly dead peer whose
                        # ping/pong timeout fired without ever surfacing a
                        # WebSocketDisconnect to us (see the comment above)
                        # would otherwise leave us polling receive_text()
                        # forever, so probe with a harmless send: on a
                        # closed connection this raises the same RuntimeError
                        # already handled below.
                        await websocket.send_json({"type": "ping"})
                        continue
                if websocket.application_state != WebSocketState.CONNECTED:
                    break
                session.send(data)

            elif cmd == "error":
                await websocket.send_json(
                    {"type": "error", "message": args[0] if args else "Unknown error"}
                )
                break

    except WebSocketDisconnect:
        log.info(f"WebSocket disconnected: {session.session_id}")
    except RuntimeError as e:
        # Starlette/uvicorn raise a bare RuntimeError (not WebSocketDisconnect)
        # when we try to send after the connection was already torn down --
        # see the application_state check above for why that can happen.
        if "after sending" in str(e) and "close" in str(e):
            log.info(f"WebSocket already closed by client: {session.session_id}")
        else:
            log.exception(f"Unexpected error in WebSocket: {e}")
    except Exception as e:
        log.exception(f"Unexpected error in WebSocket: {e}")
    finally:
        # Not via the cookie: its token expires after WS_SESSION_EXPIRE_MINUTES,
        # and a longer chat would then leave its thread running.
        transport.remove_session(session.session_id)
