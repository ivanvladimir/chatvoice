import csv
import io
import math
import regex
import statistics
import time
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Annotated, Literal
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy import and_, case, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.db.database import async_get_db
from ...core.dependencies.paths import RuntimeContext, get_default_context
from ...crud.conversations import (
    crud_conversation_documents,
    crud_conversation_logs,
    crud_conversation_turns,
)
from ...crud.projects import crud_projects
from ...crud.users import crud_users
from ...models.conversation import (
    ConversationDocument,
    ConversationLog,
    ConversationTurn,
)
from ...models.project import Project, ProjectMember
from ...models.user import User
from ...schemas.conversation import (
    ConversationDocumentCreateInternal,
    ConversationDocumentRead,
    ConversationLogUpdateInternal,
)
from ...schemas.user import UserBrief
from ...utils.markdown import render_markdown
from ..dependencies import get_current_project_viewer, get_current_user

router = APIRouter(prefix="/conversations", tags=["conversations"])


async def _check_conversation_access(
    db: AsyncSession, conversation: dict, current_user: dict
) -> None:
    """
    Raises 403/404 unless current_user had the conversation, or is an
    editor/observer with access to its project. Used to gate viewing the
    transcript and annotating a conversation (tags, documents).
    """
    if conversation["user_id"] == current_user["id"]:
        return

    if current_user["role"] not in ("editor", "admin", "observer"):
        raise HTTPException(status_code=403, detail="Not your conversation")

    if not conversation["project_id"]:
        raise HTTPException(status_code=403, detail="Not your conversation")

    project = await crud_projects.get(db, id=conversation["project_id"])
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    await _check_project_access(db, project, current_user)


async def _attach_documents(db: AsyncSession, conversations: list[dict]) -> None:
    """Attaches a `documents` list (as plain dicts) to each conversation dict, in place."""
    ids = [c["id"] for c in conversations]
    if not ids:
        for conversation in conversations:
            conversation["documents"] = []
        return

    result = await db.execute(
        select(ConversationDocument)
        .where(ConversationDocument.conversation_log_id.in_(ids))
        .order_by(ConversationDocument.created_at)
    )
    documents_by_conversation: dict[int, list[dict]] = {}
    for doc in result.scalars().all():
        documents_by_conversation.setdefault(doc.conversation_log_id, []).append(
            {
                "id": doc.id,
                "title": doc.title,
                "kind": doc.kind,
                "content": doc.content,
                "tags": doc.tags,
                "created_at": doc.created_at,
            }
        )

    for conversation in conversations:
        conversation["documents"] = documents_by_conversation.get(
            conversation["id"], []
        )


def _naive(value: datetime | None) -> datetime | None:
    # SQLite hands back naive datetimes for some columns and aware ones for others.
    return value.replace(tzinfo=None) if value else None


def _viewer_tz(request: Request) -> tzinfo:
    """The browser's timezone (X-Timezone, set in base.html), UTC if absent or bogus."""
    try:
        return ZoneInfo(request.headers.get("x-timezone") or "UTC")
    except Exception:
        return UTC


def _duration_label(minutes: int | None) -> str | None:
    if minutes is None:
        return None
    if minutes < 1:
        return "<1 min"
    if minutes < 60:
        return f"{minutes} min"
    if minutes < 24 * 60:
        hours, rest = divmod(minutes, 60)
        return f"{hours} h {rest} min" if rest else f"{hours} h"
    days = round(minutes / (24 * 60))
    return f"{days} día" if days == 1 else f"{days} días"


def _day_label(day, today) -> str:
    if day == today:
        return "Hoy"
    if day == today - timedelta(days=1):
        return "Ayer"
    return day.strftime("%d/%m/%Y")


async def _attach_summaries(
    db: AsyncSession, conversations: list[dict], tz: tzinfo = UTC
) -> None:
    """
    Attaches what tells conversations apart, in place: `turn_count`,
    `duration_label`, `first_message` (first participant turn) and `project`
    (name, uuid, chat link parts), so rows of the same bot aren't identical.
    Dates (`local_started`, `day`, `day_label`) are in the viewer's `tz`.
    """
    today = datetime.now(tz).date()
    ids = [c["id"] for c in conversations]
    stats: dict[int, tuple[int, datetime]] = {}
    first_messages: dict[int, str] = {}
    projects: dict[int, dict] = {}
    if ids:
        result = await db.execute(
            select(
                ConversationTurn.conversation_log_id,
                func.count(),
                func.max(ConversationTurn.created_at),
            )
            .where(ConversationTurn.conversation_log_id.in_(ids))
            .group_by(ConversationTurn.conversation_log_id)
        )
        stats = {log_id: (count, last) for log_id, count, last in result.all()}

        first_seq = (
            select(
                ConversationTurn.conversation_log_id.label("log_id"),
                func.min(ConversationTurn.sequence).label("seq"),
            )
            .where(
                ConversationTurn.conversation_log_id.in_(ids),
                ConversationTurn.role == "user",
            )
            .group_by(ConversationTurn.conversation_log_id)
            .subquery()
        )
        result = await db.execute(
            select(ConversationTurn.conversation_log_id, ConversationTurn.text).join(
                first_seq,
                and_(
                    ConversationTurn.conversation_log_id == first_seq.c.log_id,
                    ConversationTurn.sequence == first_seq.c.seq,
                ),
            )
        )
        first_messages = dict(result.all())

        project_ids = {c["project_id"] for c in conversations if c.get("project_id")}
        if project_ids:
            result = await db.execute(
                select(
                    Project.id,
                    Project.name,
                    Project.project_name,
                    Project.uuid,
                    User.username,
                )
                .join(User, User.id == Project.owner_id)
                .where(Project.id.in_(project_ids))
            )
            projects = {
                pid: {
                    "name": name,
                    "project_name": project_name,
                    "uuid": uuid,
                    "owner_username": owner,
                }
                for pid, name, project_name, uuid, owner in result.all()
            }

    for conversation in conversations:
        count, last = stats.get(conversation["id"], (0, None))
        started = _naive(conversation["started_at"])
        end = _naive(conversation.get("ended_at")) or _naive(last)
        # stored as UTC (naive in SQLite)
        local = started.replace(tzinfo=UTC).astimezone(tz) if started else None
        conversation["local_started"] = local
        conversation["day"] = local.date() if local else None
        conversation["day_label"] = _day_label(local.date(), today) if local else ""
        conversation["turn_count"] = count
        conversation["duration_minutes"] = (
            max(0, round((end - started).total_seconds() / 60))
            if end and started
            else None
        )
        conversation["duration_label"] = _duration_label(
            conversation["duration_minutes"]
        )
        conversation["first_message"] = first_messages.get(conversation["id"])
        conversation["project"] = projects.get(conversation.get("project_id"))


async def _known_tags(db: AsyncSession, *where) -> list[str]:
    """Every whole-conversation tag already used in a scope, for autocomplete."""
    result = await db.execute(select(ConversationLog.tags).where(*where))
    return sorted({t for tags in result.scalars().all() for t in (tags or [])})


def _can_annotate(current_user: dict) -> bool:
    # Tags and documents are research tools; participants only get their history.
    return current_user["role"] in ("editor", "admin", "observer")


@router.post("/mine", response_class=HTMLResponse)
async def list_my_conversations_htmx(
    request: Request,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    ctx: RuntimeContext = Depends(get_default_context),
    current_user: dict = Depends(get_current_user),
    page: int = Form(1, ge=1),
    items_per_page: int = Form(12, ge=1, le=50),
    bot: str = Form(""),
    tag: str = Form(""),
    q: str = Form("", max_length=200),
):
    """HTMX endpoint: lists the current user's own conversations, across all projects."""
    # One light pass over the user's logs gives the filter options and the tag matches.
    all_logs = (
        await db.execute(
            select(
                ConversationLog.id,
                ConversationLog.script_name,
                ConversationLog.tags,
                Project.name,
            )
            .outerjoin(Project, Project.id == ConversationLog.project_id)
            .where(ConversationLog.user_id == current_user["id"])
        )
    ).all()
    # (script_name to filter by, label the rows also show)
    bots = sorted(
        {(name, label or name) for _, name, _, label in all_logs if name},
        key=lambda b: b[1].lower(),
    )
    tags = sorted({t for _, _, log_tags, _ in all_logs for t in (log_tags or [])})

    filters: dict = {"user_id": current_user["id"]}
    if bot:
        filters["script_name"] = bot
    matching: set[int] | None = None  # None = no id restriction
    if tag:
        matching = {i for i, _, log_tags, _ in all_logs if tag in (log_tags or [])}
    q = q.strip()
    if q:
        result = await db.execute(
            select(ConversationTurn.conversation_log_id)
            .join(
                ConversationLog,
                ConversationLog.id == ConversationTurn.conversation_log_id,
            )
            .where(
                ConversationLog.user_id == current_user["id"],
                ConversationTurn.text.icontains(q, autoescape=True),
            )
            .distinct()
        )
        found = set(result.scalars().all())
        matching = found if matching is None else matching & found
    if matching is not None:
        filters["id__in"] = list(matching)

    async def fetch(page: int) -> dict:
        return await crud_conversation_logs.get_multi(
            db,
            offset=(page - 1) * items_per_page,
            limit=items_per_page,
            sort_columns=["started_at"],
            sort_orders=["desc"],
            **filters,
        )

    result = await fetch(page)
    total_count = result.get("total_count", 0)
    total_pages = math.ceil(total_count / items_per_page) if total_count > 0 else 1
    if page > total_pages:
        # e.g. the last row of the last page was just deleted
        page = total_pages
        result = await fetch(page)

    conversations = result.get("data", [])
    for conversation in conversations:
        # Every row here already belongs to current_user (filtered above).
        conversation["can_delete"] = True
    await _attach_documents(db, conversations)
    await _attach_summaries(db, conversations, _viewer_tz(request))

    return ctx.templates_api.TemplateResponse(
        request=request,
        name="user/conversations_list.html",
        context={
            "request": request,
            "conversations": conversations,
            "total_count": total_count,
            "total_pages": total_pages,
            "page": page,
            "items_per_page": items_per_page,
            "known_tags": tags,
            "list_endpoint": "list_my_conversations_htmx",
            "list_endpoint_kwargs": {},
            "page_title": "Mis chats",
            "empty_message": "Aún no tienes conversaciones.",
            "show_user": False,
            "can_annotate": _can_annotate(current_user),
            "filters": {"bot": bot, "tag": tag, "q": q, "bots": bots, "tags": tags},
        },
    )


async def _check_project_access(
    db: AsyncSession, project: dict, current_user: dict
) -> None:
    """Raises 403 unless current_user owns the project or is a member of it."""
    if project["owner_id"] == current_user["id"]:
        return

    member_stmt = select(ProjectMember).where(
        and_(
            ProjectMember.project_id == project["id"],
            ProjectMember.user_id == current_user["id"],
        )
    )
    result = await db.execute(member_stmt)
    if not result.scalar_one_or_none():
        raise HTTPException(
            status_code=403,
            detail="You must own this project or be a member to view its conversations.",
        )


@router.post("/project/{project_uuid}", response_class=HTMLResponse)
async def list_project_conversations_htmx(
    request: Request,
    project_uuid: UUID,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    ctx: RuntimeContext = Depends(get_default_context),
    current_user: dict = Depends(get_current_project_viewer),
    page: int = Form(1, ge=1),
    items_per_page: int = Form(12, ge=1, le=50),
):
    """
    HTMX endpoint: lists ALL conversations for a project (any user who ran
    one), gated to editor/admin/observer role AND project ownership/membership.
    """
    project = await crud_projects.get(db, uuid=project_uuid, is_deleted=False)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    await _check_project_access(db, project, current_user)

    async def fetch(page: int) -> dict:
        return await crud_conversation_logs.get_multi_joined(
            db,
            project_id=project["id"],
            offset=(page - 1) * items_per_page,
            limit=items_per_page,
            sort_columns=["started_at"],
            sort_orders=["desc"],
            join_model=User,
            join_prefix="user_",
            join_schema_to_select=UserBrief,
        )

    result = await fetch(page)
    total_count = result.get("total_count", 0)
    total_pages = math.ceil(total_count / items_per_page) if total_count > 0 else 1
    if page > total_pages:
        page = total_pages
        result = await fetch(page)

    conversations = result.get("data", [])
    is_project_owner = project["owner_id"] == current_user["id"]
    for conversation in conversations:
        # The project owner can clean up any conversation in their project;
        # anyone else can only delete their own.
        conversation["can_delete"] = (
            is_project_owner or conversation.get("user_id") == current_user["id"]
        )
    await _attach_documents(db, conversations)
    await _attach_summaries(db, conversations, _viewer_tz(request))
    known_tags = await _known_tags(db, ConversationLog.project_id == project["id"])

    return ctx.templates_api.TemplateResponse(
        request=request,
        name="user/conversations_list.html",
        context={
            "request": request,
            "conversations": conversations,
            "total_count": total_count,
            "total_pages": total_pages,
            "page": page,
            "items_per_page": items_per_page,
            "list_endpoint": "list_project_conversations_htmx",
            "list_endpoint_kwargs": {"project_uuid": project_uuid},
            "page_title": f"Conversaciones de {project['name']}",
            "empty_message": "Aún no hay conversaciones en este proyecto.",
            "show_user": True,
            # get_current_project_viewer already limits this list to research roles
            "can_annotate": True,
            "known_tags": known_tags,
        },
    )


# One default for every stats view and export, so their numbers agree.
DEFAULT_MIN_TURNS = 10
# A conversation closed this long after its last turn was probably left open
# (an abandoned tab): its duration is flagged rather than trusted.
IDLE_TAIL_SECONDS = 30 * 60


def _idle_tail(ended_at: datetime | None, last_turn_at: datetime | None) -> bool:
    return bool(
        ended_at
        and last_turn_at
        and (ended_at - last_turn_at).total_seconds() > IDLE_TAIL_SECONDS
    )


def _min_max_avg(values: list[float]) -> dict:
    """n, min, max, mean, median, quartiles and sample standard deviation
    (std and quartiles are None with fewer than 2 values)."""
    if not values:
        return {
            "n": 0,
            "min": None,
            "max": None,
            "avg": None,
            "std": None,
            "median": None,
            "q1": None,
            "q3": None,
        }
    q1 = q3 = None
    if len(values) > 1:
        # "inclusive" stays within min..max; the default extrapolates past
        # them with few values (negative quartiles for n=2)
        q1, _, q3 = statistics.quantiles(values, n=4, method="inclusive")
    return {
        "n": len(values),
        "min": min(values),
        "max": max(values),
        "avg": sum(values) / len(values),
        "std": statistics.stdev(values) if len(values) > 1 else None,
        "median": statistics.median(values),
        "q1": q1,
        "q3": q3,
    }


def _text_stats(texts: list[str]) -> dict:
    """Total/unique text count plus min/max/std word count, for one turn role."""
    if not texts:
        return {"total": 0, "unique": 0, "words": _min_max_avg([])}
    return {
        "total": len(texts),
        "unique": len(set(texts)),
        "words": _min_max_avg([float(len(t.split())) for t in texts]),
    }


@router.post("/project/{project_uuid}/stats", response_class=HTMLResponse)
async def project_conversation_stats_htmx(
    request: Request,
    project_uuid: UUID,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    ctx: RuntimeContext = Depends(get_default_context),
    current_user: dict = Depends(get_current_project_viewer),
    username_regex: str = Form(""),
    min_turns: int = Form(DEFAULT_MIN_TURNS, ge=0),
    show_turns: str = Form(""),
):
    """
    HTMX endpoint: aggregate stats + full turn listing for a project's
    conversations, filtered by a regex on the conversation owner's username
    and a minimum turn count. Gated the same way as the project's conversation
    list (editor/admin/observer AND project ownership/membership).

    The turn-by-turn table is only rendered when `show_turns` is set: a project
    can have far too many turns to dump by default.
    """
    project = await crud_projects.get(db, uuid=project_uuid, is_deleted=False)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    await _check_project_access(db, project, current_user)

    pattern, regex_error = _compile_regex(username_regex.strip())

    stats = None
    rows: list[dict] = []

    if regex_error is None:
        result = await db.execute(
            select(ConversationLog, User.username, User.name)
            .join(User, User.id == ConversationLog.user_id)
            .where(ConversationLog.project_id == project["id"])
            .order_by(ConversationLog.started_at.desc())
        )
        matched = [
            (log, username, name)
            for log, username, name in result.all()
            if pattern is None or _search(pattern, username)
        ]

        turns_by_log: dict[int, list[ConversationTurn]] = {}
        log_ids = [log.id for log, _, _ in matched]
        if log_ids:
            turns_result = await db.execute(
                select(ConversationTurn)
                .where(ConversationTurn.conversation_log_id.in_(log_ids))
                .order_by(
                    ConversationTurn.conversation_log_id, ConversationTurn.sequence
                )
            )
            for turn in turns_result.scalars().all():
                turns_by_log.setdefault(turn.conversation_log_id, []).append(turn)

        turn_counts: list[int] = []
        durations: list[float] = []
        user_response_seconds: list[float] = []
        system_response_seconds: list[float] = []
        conversations_by_user: dict[str, int] = {}
        role_texts: dict[str, list[str]] = {"user": [], "assistant": []}
        below_min_turns = 0
        idle_endings = 0

        for log, username, name in matched:
            turns = turns_by_log.get(log.id, [])
            if len(turns) < min_turns:
                below_min_turns += 1
                continue
            if turns and _idle_tail(log.ended_at, turns[-1].created_at):
                idle_endings += 1

            turn_counts.append(len(turns))
            conversations_by_user[username] = conversations_by_user.get(username, 0) + 1

            if turns:
                end_time = log.ended_at or turns[-1].created_at
                duration = (end_time - log.started_at).total_seconds()
                if duration >= 0:
                    durations.append(duration)

            prev_turn: ConversationTurn | None = None
            for turn in turns:
                if prev_turn is not None:
                    delta = (turn.created_at - prev_turn.created_at).total_seconds()
                    if delta >= 0:
                        if turn.role == "user":
                            user_response_seconds.append(delta)
                        elif turn.role == "assistant":
                            system_response_seconds.append(delta)
                prev_turn = turn

                if turn.role in role_texts:
                    role_texts[turn.role].append(turn.text)

                rows.append(
                    {
                        "conversation_uuid": log.uuid,
                        "username": username,
                        "name": name,
                        "started_at": log.started_at,
                        "sequence": turn.sequence,
                        "role": turn.role,
                        "text": turn.text,
                        "created_at": turn.created_at,
                    }
                )

        unique_users = len(conversations_by_user)
        top_user = None
        if conversations_by_user:
            top_username, top_count = max(
                conversations_by_user.items(), key=lambda kv: kv[1]
            )
            top_user = {"username": top_username, "count": top_count}

        stats = {
            "num_conversations": len(turn_counts),
            "below_min_turns": below_min_turns,
            "idle_endings": idle_endings,
            "total_turns": sum(turn_counts),
            "turns": _min_max_avg([float(c) for c in turn_counts]),
            "duration_seconds": _min_max_avg(durations),
            "user_turn_seconds": _min_max_avg(user_response_seconds),
            "system_turn_seconds": _min_max_avg(system_response_seconds),
            "unique_users": unique_users,
            "avg_conversations_per_user": (
                len(turn_counts) / unique_users if unique_users else None
            ),
            "top_user": top_user,
            "user_text": _text_stats(role_texts["user"]),
            "system_text": _text_stats(role_texts["assistant"]),
        }

    return ctx.templates_api.TemplateResponse(
        request=request,
        name="projects/conversation_stats_content.html",
        context={
            "request": request,
            "project": project,
            "username_regex": username_regex,
            "min_turns": min_turns,
            "regex_error": regex_error,
            "stats": stats,
            "rows": rows,
            "show_turns": bool(show_turns),
            "histogram_views": HISTOGRAM_VIEWS,
            "default_min_turns": DEFAULT_MIN_TURNS,
            "idle_tail_minutes": IDLE_TAIL_SECONDS // 60,
        },
    )


REGEX_TIMEOUT_SECONDS = 0.2
# All searches of one request share this budget: they run on the event loop,
# so many 0.2 s searches would otherwise freeze every chat for minutes.
# shortcut: caps the freeze at ~1 s per request; move filtering to a thread
# (asyncio.to_thread) if stats need longer budgets.
REGEX_BUDGET_SECONDS = 1.0
_regex_deadline: ContextVar[float | None] = ContextVar("regex_deadline", default=None)


def _compile_regex(
    pattern: str, flags: int = 0
) -> tuple[regex.Pattern | None, str | None]:
    """Returns (pattern, error); pattern is None when the regex is empty or invalid."""
    if not pattern:
        return None, None
    try:
        return regex.compile(pattern, flags), None
    except regex.error as e:
        return None, _regex_error_es(e, pattern)


# The regex engine's messages, in the interface's language
REGEX_ERRORS_ES = {
    "missing )": "falta cerrar un paréntesis «)»",
    "unbalanced parenthesis": "sobra un paréntesis «)»",
    "unterminated character set": "falta cerrar un corchete «]»",
    "nothing to repeat": "«*», «+» o «?» no tiene nada que repetir",
    "multiple repeat": "hay dos repeticiones seguidas (p. ej. «**»)",
    "bad escape": "la barra «\\» no va seguida de un carácter válido",
    "min repeat greater than max repeat": "en «{m,n}» el mínimo es mayor que el máximo",
}


def _regex_error_es(error: regex.error, pattern: str) -> str:
    msg = getattr(error, "msg", None) or str(error)
    text = next((es for en, es in REGEX_ERRORS_ES.items() if msg.startswith(en)), msg)
    pos = getattr(error, "pos", None)
    if pos is None:
        return text
    return (
        f"{text} (al final)" if pos >= len(pattern) else f"{text} (posición {pos + 1})"
    )


def _search(pattern: regex.Pattern, text: str):
    """Users type these regexes: a catastrophic one (e.g. `(a+)+$`) would block
    the whole server, so each search gets a time limit and aborts the request."""
    deadline = _regex_deadline.get()
    if deadline is None:  # first search of this request (each request is its own task)
        deadline = time.monotonic() + REGEX_BUDGET_SECONDS
        _regex_deadline.set(deadline)
    remaining = deadline - time.monotonic()
    try:
        if remaining <= 0:
            raise TimeoutError
        return pattern.search(text, timeout=min(REGEX_TIMEOUT_SECONDS, remaining))
    except TimeoutError:
        raise HTTPException(
            status_code=400, detail="La expresión regular tarda demasiado"
        )


async def _project_conversation_metrics(
    db: AsyncSession, project_id: int, pattern: regex.Pattern | None, min_turns: int
) -> tuple[list[dict], int]:
    """
    Per-conversation turn count and duration for a project, filtered like the
    stats view: username regex and minimum turn count. Duration runs from
    `started_at` to `ended_at` (or the last turn), and is None for
    conversations without turns or with inconsistent timestamps.

    Also returns how many username matches the minimum turn count left out.
    """
    result = await db.execute(
        select(
            User.username,
            ConversationLog.id,
            ConversationLog.started_at,
            ConversationLog.ended_at,
            func.count(ConversationTurn.id),
            func.max(ConversationTurn.created_at),
        )
        .select_from(ConversationLog)
        .join(User, User.id == ConversationLog.user_id)
        .outerjoin(
            ConversationTurn,
            ConversationTurn.conversation_log_id == ConversationLog.id,
        )
        .where(ConversationLog.project_id == project_id)
        .group_by(ConversationLog.id, User.username)
    )

    metrics = []
    below_min_turns = 0
    for username, log_id, started_at, ended_at, turns, last_turn_at in result.all():
        if pattern is not None and not _search(pattern, username):
            continue
        if turns < min_turns:
            below_min_turns += 1
            continue
        duration = None
        if turns:
            seconds = ((ended_at or last_turn_at) - started_at).total_seconds()
            if seconds >= 0:
                duration = seconds
        metrics.append(
            {
                "log_id": log_id,
                "turns": turns,
                "duration_seconds": duration,
                "idle_tail": _idle_tail(ended_at, last_turn_at),
            }
        )
    return metrics, below_min_turns


async def _response_seconds(
    db: AsyncSession, log_ids: list[int], role: str
) -> list[float]:
    """
    Per-turn response times for `role` ("user" or "assistant"): seconds
    between each of its turns and the turn right before it, as in the stats view.
    """
    if not log_ids:
        return []
    result = await db.execute(
        select(
            ConversationTurn.conversation_log_id,
            ConversationTurn.role,
            ConversationTurn.created_at,
        )
        .where(ConversationTurn.conversation_log_id.in_(log_ids))
        .order_by(ConversationTurn.conversation_log_id, ConversationTurn.sequence)
    )

    seconds: list[float] = []
    prev_log_id = prev_created_at = None
    for log_id, turn_role, created_at in result.all():
        if log_id == prev_log_id and turn_role == role:
            delta = (created_at - prev_created_at).total_seconds()
            if delta >= 0:
                seconds.append(delta)
        prev_log_id, prev_created_at = log_id, created_at
    return seconds


async def _turn_texts(db: AsyncSession, log_ids: list[int], role: str) -> list[str]:
    """Texts of every `role` turn ("user" or "assistant") in the given conversations."""
    if not log_ids:
        return []
    result = await db.execute(
        select(ConversationTurn.text).where(
            ConversationTurn.conversation_log_id.in_(log_ids),
            ConversationTurn.role == role,
        )
    )
    return list(result.scalars().all())


def _nice_bin_width(span: float, max_bins: int) -> float:
    """Smallest 1/2/2.5/5 x 10^k width that covers `span` in at most `max_bins` bins."""
    rough = max(span, 1e-9) / max_bins
    magnitude = 10 ** math.floor(math.log10(rough))
    for factor in (1, 2, 2.5, 5, 10):
        if factor * magnitude >= rough:
            return factor * magnitude
    return 10 * magnitude


def _fmt_bin_edge(value: float) -> str:
    return f"{value:g}"


def _histogram_series(
    series: list[dict],
    integer: bool,
    max_bins: int = 30,
    overflow_at: float | None = None,
) -> dict:
    """
    Buckets one or more series (`{"name", "values", "mean"}`) into the same
    at most `max_bins` equal-width bins. Returns shared `labels`, plus
    `first_center` and `bin_width` so the front-end can place each mean on the
    binned axis, and per-series `counts`.

    Integer bins cover whole values (label "3" or "9–17"); continuous bins are
    half-open intervals [a, b) labelled "a–b".

    With `overflow_at`, values above it are counted in one last bin labelled
    "> edge", so a few outliers don't squash every other bar into one.
    """
    all_values = [v for item in series for v in item["values"]]
    if not all_values:
        return {
            "labels": [],
            "bin_width": 1,
            "first_center": 0,
            "series": [],
            "overflow": 0,
            "overflow_edge": None,
        }

    in_range = [v for v in all_values if overflow_at is None or v <= overflow_at]
    lo, hi = min(in_range), max(in_range)
    if integer:
        width: float = max(1, math.ceil((hi - lo + 1) / max_bins))
        low = lo
    else:
        width = _nice_bin_width(hi - lo, max_bins)
        low = math.floor(lo / width) * width
    num_bins = int((hi - low) // width) + 1
    overflow = len(all_values) - len(in_range)

    binned = []
    for item in series:
        counts = [0] * (num_bins + (1 if overflow else 0))
        for v in item["values"]:
            if overflow and v > overflow_at:
                counts[-1] += 1
            else:
                counts[min(int((v - low) // width), num_bins - 1)] += 1
        binned.append({"name": item["name"], "counts": counts, "mean": item["mean"]})

    labels = []
    for i in range(num_bins):
        start = low + i * width
        if integer:
            end = start + width - 1
            labels.append(
                str(int(start)) if start == end else f"{int(start)}–{int(end)}"
            )
        else:
            labels.append(f"{_fmt_bin_edge(start)}–{_fmt_bin_edge(start + width)}")
    if overflow:
        labels.append(f"> {_fmt_bin_edge(low + num_bins * width)}")

    return {
        "labels": labels,
        "overflow": overflow,
        "overflow_edge": low + num_bins * width if overflow else None,
        "bin_width": width,
        # Value at the center of the first bin (integer bins span whole values)
        "first_center": low + ((width - 1) / 2 if integer else width / 2),
        "series": binned,
    }


def _histogram(values: list[float], mean: float | None, integer: bool) -> dict:
    """Single-series histogram (see `_histogram_series`)."""
    return _histogram_series(
        [{"name": None, "values": values, "mean": mean}], integer=integer
    )


def _fmt_seconds(value: float | None) -> str:
    """Python twin of the stats templates' `fmt_seconds` macro."""
    if value is None:
        return "—"
    total = round(value, 1)
    if total >= 3600:
        hours, minutes = int(total // 3600), int((total % 3600) // 60)
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    if total >= 60:
        minutes, secs = divmod(round(total), 60)
        return f"{minutes}m {secs}s" if secs else f"{minutes}m"
    return f"{_fmt_num(total)}s"


def _fmt_num(value: float | None) -> str:
    """One decimal, without a trailing ".0" (counts read "2", not "2.0")."""
    if value is None:
        return "—"
    return f"{round(value, 1):g}" if abs(value) < 1e6 else str(round(value))


def _fmt_int(value: float | None) -> str:
    return "—" if value is None else str(int(value))


def _num_desc(agg: dict) -> str:
    return f"media {_fmt_num(agg['avg'])} · mín {_fmt_int(agg['min'])} · máx {_fmt_int(agg['max'])} · desv. est. {_fmt_num(agg['std'])}"


def _duration_unit(max_seconds: float) -> tuple[str, str, float]:
    """(abbreviation, label, divisor) giving readable bin edges for the duration axis."""
    if max_seconds < 180:
        return "s", "segundos", 1
    if max_seconds < 3 * 3600:
        return "min", "minutos", 60
    return "h", "horas", 3600


# Per-conversation (or per-turn) histograms linked from the stats page.
# `x_label` for time metrics gets the chosen unit appended, e.g. "(minutos)";
# `count_noun` names what each bar counts (y axis: "Frecuencia (<count_noun>)").
HISTOGRAM_VIEWS = {
    "turns": {
        "title": "Turnos por conversación",
        "x_label": "Número de turnos por conversación",
        "file_base": "turnos_por_conversacion",
        "count_noun": "conversaciones",
    },
    "duration": {
        "title": "Duración de conversación",
        "x_label": "Duración de la conversación",
        "file_base": "duracion_de_conversacion",
        "count_noun": "conversaciones",
    },
    "user_response": {
        "title": "Tiempo de respuesta del usuario",
        "x_label": "Tiempo de respuesta del usuario",
        "file_base": "tiempo_de_respuesta_usuario",
        "count_noun": "respuestas",
        "role": "user",
    },
    "system_response": {
        "title": "Tiempo de respuesta del sistema",
        "x_label": "Tiempo de respuesta del sistema",
        "file_base": "tiempo_de_respuesta_sistema",
        "count_noun": "respuestas",
        "role": "assistant",
    },
    "user_text": {
        "title": "Palabras por turno (usuario)",
        "x_label": "Palabras por turno del usuario",
        "file_base": "palabras_por_turno_usuario",
        "count_noun": "textos",
        "role": "user",
    },
    "system_text": {
        "title": "Palabras por turno (sistema)",
        "x_label": "Palabras por turno del sistema",
        "file_base": "palabras_por_turno_sistema",
        "count_noun": "textos",
        "role": "assistant",
    },
    "text_compare": {
        "title": "Palabras por turno: usuario y sistema",
        "x_label": "Palabras por turno",
        "file_base": "palabras_por_turno_usuario_y_sistema",
        "count_noun": "textos",
    },
}

HistogramMetric = Literal[
    "turns",
    "duration",
    "user_response",
    "system_response",
    "user_text",
    "system_text",
    "text_compare",
]


def _outlier_cutoff(values: list[float]) -> float | None:
    """95th percentile when the maximum is far beyond it (a session left open
    for hours), else None: those few values go to an overflow bin."""
    if len(values) < 10:
        return None
    p95 = statistics.quantiles(values, n=20, method="inclusive")[-1]
    return p95 if p95 > 0 and max(values) > 2 * p95 else None


def _seconds_histogram(seconds: list[float]) -> tuple[dict, str]:
    """Histogram of durations in a readable unit; returns it with the unit label."""
    agg = _min_max_avg(seconds)
    cutoff = _outlier_cutoff(seconds)
    _, unit_label, divisor = _duration_unit(cutoff or agg["max"] or 0)
    histogram = _histogram_series(
        [
            {
                "name": None,
                "values": [s / divisor for s in seconds],
                "mean": agg["avg"] / divisor if agg["avg"] is not None else None,
            }
        ],
        integer=False,
        overflow_at=cutoff / divisor if cutoff else None,
    )
    return histogram, unit_label


def _seconds_card(title: str, seconds: list[float]) -> dict:
    agg = _min_max_avg(seconds)
    return {
        "title": f"{title} (mediana)",
        "value": _fmt_seconds(agg["median"]),
        "desc": f"media {_fmt_seconds(agg['avg'])} · mín {_fmt_seconds(agg['min'])} · máx {_fmt_seconds(agg['max'])} · desv. est. {_fmt_seconds(agg['std'])}",
    }


@router.post("/project/{project_uuid}/stats/{metric}", response_class=HTMLResponse)
async def project_conversation_histogram_htmx(
    request: Request,
    project_uuid: UUID,
    metric: HistogramMetric,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    ctx: RuntimeContext = Depends(get_default_context),
    current_user: dict = Depends(get_current_project_viewer),
    username_regex: str = Form(""),
    min_turns: int = Form(DEFAULT_MIN_TURNS, ge=0),
):
    """
    HTMX endpoint: histogram of one metric over a project's conversations --
    turns per conversation, conversation duration, user/system response time
    per turn, or user/system words per turn (separately or side by side) -- filtered by a regex on the conversation owner's username
    and a minimum turn count. Metrics are computed as in the stats view, and
    access is gated the same way.
    """
    project = await crud_projects.get(db, uuid=project_uuid, is_deleted=False)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    await _check_project_access(db, project, current_user)

    username_regex = username_regex.strip()
    pattern, regex_error = _compile_regex(username_regex)

    view = {
        **HISTOGRAM_VIEWS[metric],
        "metric": metric,
        # Unit named in the legend's mean; time metrics replace it below
        "unit": "turnos" if metric == "turns" else "palabras",
    }
    histogram = None
    cards: list[dict] = []
    if regex_error is None:
        metrics, below_min_turns = await _project_conversation_metrics(
            db, project["id"], pattern, min_turns
        )
        cards.append(
            {
                "title": "Conversaciones",
                "value": str(len(metrics)),
                "total": len(metrics) + below_min_turns,
                "below_min_turns": below_min_turns,
            }
        )

        if metric == "turns":
            turns = [float(m["turns"]) for m in metrics]
            agg = _min_max_avg(turns)
            histogram = _histogram(turns, agg["avg"], integer=True)
            cards += [
                {"title": "Turnos totales", "value": str(int(sum(turns)))},
                {
                    "title": "Turnos por conversación (mediana)",
                    "value": _fmt_num(agg["median"]),
                    "desc": _num_desc(agg),
                },
            ]
        elif metric in ("user_text", "system_text"):
            texts = await _turn_texts(db, [m["log_id"] for m in metrics], view["role"])
            # Same word count as the stats view's min/max palabras/turno
            words = [float(len(t.split())) for t in texts]
            agg = _min_max_avg(words)
            histogram = _histogram(words, agg["avg"], integer=True)
            cards += [
                {
                    "title": "Textos",
                    "value": str(len(texts)),
                    "desc": f"{len(set(texts))} únicos",
                },
                {
                    "title": "Palabras por turno (mediana)",
                    "value": _fmt_num(agg["median"]),
                    "desc": _num_desc(agg),
                },
            ]
        elif metric == "text_compare":
            log_ids = [m["log_id"] for m in metrics]
            series = []
            for name, role in (("Usuario", "user"), ("Sistema", "assistant")):
                texts = await _turn_texts(db, log_ids, role)
                words = [float(len(t.split())) for t in texts]
                agg = _min_max_avg(words)
                series.append({"name": name, "values": words, "mean": agg["avg"]})
                cards.append(
                    {
                        "title": f"Palabras por turno, {name.lower()} (mediana)",
                        "value": _fmt_num(agg["median"]),
                        "desc": f"{len(texts)} textos · {_num_desc(agg)}",
                    }
                )
            histogram = _histogram_series(series, integer=True)
        else:
            if metric == "duration":
                seconds = [
                    m["duration_seconds"]
                    for m in metrics
                    if m["duration_seconds"] is not None
                ]
                # Same count as the first card unless some lack a duration
                notes = []
                if len(seconds) != len(metrics):
                    notes.append(f"{len(seconds)} con duración")
                idle = sum(1 for m in metrics if m["idle_tail"])
                if idle:
                    notes.append(
                        f"{idle} con más de {IDLE_TAIL_SECONDS // 60} min sin actividad al final"
                    )
                if notes:
                    cards[0]["desc"] = " · ".join(notes)
            else:
                seconds = await _response_seconds(
                    db, [m["log_id"] for m in metrics], view["role"]
                )
                cards.append(
                    {"title": "Respuestas medidas", "value": str(len(seconds))}
                )
            histogram, unit_label = _seconds_histogram(seconds)
            view["x_label"] = f"{view['x_label']} ({unit_label})"
            view["unit"] = _duration_unit(
                _outlier_cutoff(seconds) or max(seconds, default=0)
            )[0]
            cards.append(_seconds_card(view["title"], seconds))

    return ctx.templates_api.TemplateResponse(
        request=request,
        name="projects/conversation_histogram_content.html",
        context={
            "request": request,
            "project": project,
            "view": view,
            "username_regex": username_regex,
            "min_turns": min_turns,
            "regex_error": regex_error,
            "histogram": histogram,
            "cards": cards,
            "histogram_views": HISTOGRAM_VIEWS,
            "default_min_turns": DEFAULT_MIN_TURNS,
            # Names the study and filters, so exports from several projects don't collide
            "file_base": "_".join(
                part
                for part in (
                    project["project_name"],
                    view["file_base"],
                    f"min{min_turns}",
                    regex.sub(r"\W+", "-", username_regex).strip("-")[:24],
                    f"{datetime.now():%Y%m%d}",
                )
                if part
            ),
            # Unique per render: htmx "settles" elements whose id survives a swap
            # by re-applying their attributes, which resets a canvas and blanks
            # the freshly drawn chart.
            "chart_id": f"histogram-chart-{uuid4().hex}",
        },
    )


# Number right after "Puntaje" or "Calificación" (e.g. "**Puntaje: 7/10**" -> 7),
# skipping prose like "una calificación numérica" with no number next to it.
DEFAULT_DOC_VALUE_REGEX = r"(?:Puntaje|Calificaci[oó]n)\W{0,5}(-?\d+(?:[.,]\d+)?)"


def _parse_number(value: str) -> float | None:
    try:
        return float(value.replace(",", "."))
    except ValueError:
        return None


async def _filtered_conversations(
    db: AsyncSession,
    project: dict,
    current_user: dict,
    username_regex: str,
    min_turns: int,
    doc_title_regex: str,
    value_regex: str,
) -> dict:
    """
    One row per conversation of a project, filtered like the stats view (regex
    on the conversation owner's username and a minimum turn count), with
    per-conversation turn counts, duration and documents.

    Each row also gets an `extracted` value from its documents: the most recent
    document whose title matches `doc_title_regex` (empty = any) and whose
    content matches `value_regex` (first capture group, or the whole match if
    it has none). Both are case-insensitive.

    Returns the cleaned-up filters, any regex errors, the rows and a numeric
    summary of the extracted values -- shared by the table view and its export.
    """
    username_regex = username_regex.strip()
    pattern, regex_error = _compile_regex(username_regex)
    doc_title_regex = doc_title_regex.strip()
    title_pattern, title_regex_error = _compile_regex(doc_title_regex, regex.IGNORECASE)
    value_regex = value_regex.strip()
    value_pattern, value_regex_error = _compile_regex(value_regex, regex.IGNORECASE)

    rows: list[dict] = []
    value_summary = None
    below_min_turns = 0
    is_project_owner = project["owner_id"] == current_user["id"]
    if regex_error is None:
        result = await db.execute(
            select(
                ConversationLog,
                User.username,
                User.name,
                func.count(ConversationTurn.id),
                func.coalesce(
                    func.sum(case((ConversationTurn.role == "user", 1), else_=0)), 0
                ),
                func.max(ConversationTurn.created_at),
            )
            .select_from(ConversationLog)
            .join(User, User.id == ConversationLog.user_id)
            .outerjoin(
                ConversationTurn,
                ConversationTurn.conversation_log_id == ConversationLog.id,
            )
            .where(ConversationLog.project_id == project["id"])
            .group_by(ConversationLog.id, User.username, User.name)
            .order_by(ConversationLog.started_at.desc())
        )
        for log, username, name, turns, user_turns, last_turn_at in result.all():
            if pattern is not None and not _search(pattern, username):
                continue
            if turns < min_turns:
                below_min_turns += 1
                continue
            duration = None
            if turns:
                seconds = (
                    (log.ended_at or last_turn_at) - log.started_at
                ).total_seconds()
                if seconds >= 0:
                    duration = seconds
            rows.append(
                {
                    "id": log.id,
                    "uuid": log.uuid,
                    "username": username,
                    "name": name,
                    "started_at": log.started_at,
                    "turns": turns,
                    "user_turns": user_turns,
                    "system_turns": turns - user_turns,
                    "duration_seconds": duration,
                    "idle_tail": _idle_tail(log.ended_at, last_turn_at),
                    "tags": log.tags or [],
                    # Same rule as delete_conversation_htmx: the project owner
                    # or whoever had the conversation.
                    "can_delete": is_project_owner or log.user_id == current_user["id"],
                }
            )
        await _attach_documents(db, rows)

        numeric_values: list[float] = []
        for row in rows:
            row["extracted"] = None
            if value_pattern is None or title_regex_error is not None:
                continue
            for doc in reversed(row["documents"]):
                if title_pattern is not None and not _search(
                    title_pattern, doc["title"]
                ):
                    continue
                match = _search(value_pattern, doc["content"])
                if match:
                    value = (
                        match.group(1) if match.groups() else match.group(0)
                    ).strip()
                    row["extracted"] = {"value": value, "doc": doc}
                    number = _parse_number(value)
                    if number is not None:
                        numeric_values.append(number)
                    break
        if numeric_values:
            value_summary = {"n": len(numeric_values), **_min_max_avg(numeric_values)}

    return {
        "username_regex": username_regex,
        "min_turns": min_turns,
        "regex_error": regex_error,
        "doc_title_regex": doc_title_regex,
        "title_regex_error": title_regex_error,
        "value_regex": value_regex,
        "value_regex_error": value_regex_error,
        "value_summary": value_summary,
        "rows": rows,
        "below_min_turns": below_min_turns,
    }


@router.post("/project/{project_uuid}/filtered", response_class=HTMLResponse)
async def project_filtered_conversations_htmx(
    request: Request,
    project_uuid: UUID,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    ctx: RuntimeContext = Depends(get_default_context),
    current_user: dict = Depends(get_current_project_viewer),
    username_regex: str = Form(""),
    min_turns: int = Form(DEFAULT_MIN_TURNS, ge=0),
    doc_title_regex: str = Form(""),
    value_regex: str = Form(DEFAULT_DOC_VALUE_REGEX),
):
    """
    HTMX endpoint: table of a project's conversations, filtered like the stats
    view, with a value extracted from their documents (see
    `_filtered_conversations`). Gated the same way as the stats view.
    """
    project = await crud_projects.get(db, uuid=project_uuid, is_deleted=False)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    await _check_project_access(db, project, current_user)

    table = await _filtered_conversations(
        db,
        project,
        current_user,
        username_regex,
        min_turns,
        doc_title_regex,
        value_regex,
    )

    return ctx.templates_api.TemplateResponse(
        request=request,
        name="projects/conversation_filtered_content.html",
        context={
            "request": request,
            "project": project,
            **table,
            "histogram_views": HISTOGRAM_VIEWS,
            "default_min_turns": DEFAULT_MIN_TURNS,
            "default_value_regex": DEFAULT_DOC_VALUE_REGEX,
        },
    )


ExportFormat = Literal["csv", "txt"]

EXPORT_HEADERS = [
    "Usuario",
    "Nombre",
    "Inicio (UTC)",
    "Turnos",
    "Turnos usuario",
    "Turnos sistema",
    "Duración (s)",
    "Etiquetas",
    "Documentos",
    "Valor",
    "Documento del valor",
    "Conversación",
]


def _export_rows(rows: list[dict], conversation_url) -> list[list]:
    """Table rows as plain cell values (formatted to text by `_cell_text`)."""
    out = []
    for row in rows:
        extracted = row["extracted"]
        value: str | float | None = None
        if extracted:
            number = _parse_number(extracted["value"])
            value = number if number is not None else extracted["value"]
        duration = row["duration_seconds"]
        out.append(
            [
                row["username"],
                row["name"],
                row["started_at"].replace(tzinfo=None),
                row["turns"],
                row["user_turns"],
                row["system_turns"],
                round(duration, 1) if duration is not None else None,
                ", ".join(row["tags"]),
                "; ".join(f"{d['kind']}: {d['title']}" for d in row["documents"]),
                value,
                extracted["doc"]["title"] if extracted else None,
                conversation_url(row["uuid"]),
            ]
        )
    return out


def _cell_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _csv_safe(text: str) -> str:
    """Excel runs cells starting with = + - @ as formulas; document text and
    tags can come from participants or the LLM, so quote those (not numbers)."""
    if text[:1] in ("=", "+", "-", "@", "\t", "\r"):
        try:
            float(text)
        except ValueError:
            return "'" + text
    return text


def _export_csv(rows: list[list]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(EXPORT_HEADERS)
    writer.writerows([_csv_safe(_cell_text(v)) for v in row] for row in rows)
    # BOM so Excel opens accented characters correctly
    return buffer.getvalue().encode("utf-8-sig")


def _export_txt(rows: list[list]) -> bytes:
    """Fixed-width columns, readable in any text editor."""
    table = [EXPORT_HEADERS] + [[_cell_text(v) for v in row] for row in rows]
    widths = [max(len(r[i]) for r in table) for i in range(len(EXPORT_HEADERS))]
    lines = ["  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in table]
    lines.insert(1, "  ".join("-" * w for w in widths))
    return ("\n".join(lines) + "\n").encode("utf-8")


EXPORTERS = {
    "csv": (_export_csv, "text/csv; charset=utf-8"),
    "txt": (_export_txt, "text/plain; charset=utf-8"),
}


@router.post("/project/{project_uuid}/filtered/export/{fmt}", response_class=Response)
async def export_project_filtered_conversations(
    request: Request,
    project_uuid: UUID,
    fmt: ExportFormat,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    current_user: dict = Depends(get_current_project_viewer),
    username_regex: str = Form(""),
    min_turns: int = Form(DEFAULT_MIN_TURNS, ge=0),
    doc_title_regex: str = Form(""),
    value_regex: str = Form(DEFAULT_DOC_VALUE_REGEX),
):
    """Download the filtered conversations table as CSV or plain text."""
    project = await crud_projects.get(db, uuid=project_uuid, is_deleted=False)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    await _check_project_access(db, project, current_user)

    table = await _filtered_conversations(
        db,
        project,
        current_user,
        username_regex,
        min_turns,
        doc_title_regex,
        value_regex,
    )
    for key in ("regex_error", "title_regex_error", "value_regex_error"):
        if table[key]:
            raise HTTPException(
                status_code=400, detail=f"Expresión regular inválida: {table[key]}"
            )

    rows = _export_rows(
        table["rows"],
        lambda uuid: str(request.url_for("conversation_view", conversation_uuid=uuid)),
    )
    exporter, media_type = EXPORTERS[fmt]
    filename = (
        f"conversaciones_{project['project_name']}_{datetime.now():%Y%m%d_%H%M}.{fmt}"
    )
    return Response(
        content=exporter(rows),
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/{conversation_uuid}/transcript", response_class=HTMLResponse)
async def get_conversation_transcript_htmx(
    request: Request,
    conversation_uuid: UUID,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    ctx: RuntimeContext = Depends(get_default_context),
    current_user: dict = Depends(get_current_user),
):
    """
    HTMX endpoint: renders a conversation's turns as a read-only, chatbot-style
    transcript. Viewable by whoever had the conversation, or by an editor/observer
    who owns or is a member of its project.
    """
    conversation = await crud_conversation_logs.get(db, uuid=conversation_uuid)
    if not conversation:
        raise HTTPException(status_code=404, detail="Conversation not found")

    await _check_conversation_access(db, conversation, current_user)

    turns_result = await crud_conversation_turns.get_multi(
        db,
        conversation_log_id=conversation["id"],
        sort_columns=["sequence"],
        sort_orders=["asc"],
        limit=1000,
    )
    # Assistant turns may contain markdown (say-able templates); render+sanitize
    # them the same way live `say` messages are rendered in the WS transport.
    # User turns are shown as plain text -- their input shouldn't be interpreted
    # as markdown/HTML.
    turns = [
        {
            **turn,
            "html": render_markdown(turn["text"])[1]
            if turn["role"] == "assistant"
            else None,
        }
        for turn in turns_result.get("data", [])
    ]

    conversation_user = await crud_users.get(db, id=conversation["user_id"])
    await _attach_documents(db, [conversation])
    await _attach_summaries(db, [conversation], _viewer_tz(request))

    # Neighbours in the list this was opened from: the viewer's own chats, or the project's.
    # shortcut: ignores the list's bot/tag/search filters; carry them in the link if reviewers need it.
    is_own = conversation["user_id"] == current_user["id"]
    scope = (
        ConversationLog.user_id == current_user["id"]
        if is_own or not conversation["project_id"]
        else ConversationLog.project_id == conversation["project_id"]
    )
    started = conversation["started_at"]
    newer = await db.scalar(
        select(ConversationLog.uuid)
        .where(scope, ConversationLog.started_at > started)
        .order_by(ConversationLog.started_at.asc())
        .limit(1)
    )
    older = await db.scalar(
        select(ConversationLog.uuid)
        .where(scope, ConversationLog.started_at < started)
        .order_by(ConversationLog.started_at.desc())
        .limit(1)
    )
    known_tags = await _known_tags(db, scope)

    return ctx.templates_api.TemplateResponse(
        request=request,
        name="user/conversation_transcript.html",
        context={
            "request": request,
            "conversation": conversation,
            "turns": turns,
            "conversation_user": conversation_user,
            "is_own": is_own,
            "can_annotate": _can_annotate(current_user),
            "newer_uuid": newer,
            "older_uuid": older,
            "known_tags": known_tags,
        },
    )


@router.delete("/{conversation_uuid}", response_class=Response)
async def delete_conversation_htmx(
    conversation_uuid: UUID,
    request: Request,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    current_user: dict = Depends(get_current_user),
):
    """
    HTMX endpoint: deletes a conversation (and its turns). Allowed for whoever
    had the conversation, or the owner of its project.
    """
    conversation = await crud_conversation_logs.get(db, uuid=conversation_uuid)
    if not conversation:
        raise HTTPException(status_code=404, detail="Conversation not found")

    can_delete = conversation["user_id"] == current_user["id"]
    if not can_delete and conversation["project_id"]:
        project = await crud_projects.get(db, id=conversation["project_id"])
        if project:
            can_delete = project["owner_id"] == current_user["id"]

    if not can_delete:
        raise HTTPException(
            status_code=403, detail="You cannot delete this conversation."
        )

    # Explicit two-step delete rather than relying on ON DELETE CASCADE:
    # SQLite doesn't enforce FK constraints unless PRAGMA foreign_keys=ON is
    # set per-connection, so a raw DELETE here could otherwise orphan turns.
    await db.execute(
        delete(ConversationTurn).where(
            ConversationTurn.conversation_log_id == conversation["id"]
        )
    )
    await db.execute(
        delete(ConversationDocument).where(
            ConversationDocument.conversation_log_id == conversation["id"]
        )
    )
    await db.execute(
        delete(ConversationLog).where(ConversationLog.id == conversation["id"])
    )
    await db.commit()

    # Not 204: htmx never swaps content on a 204 response, even with
    # swap:'delete', so the card removal on the client would silently no-op.
    response = Response(status_code=200)
    response.headers["HX-Trigger"] = "conversationDeleted"
    return response


@router.post("/{conversation_uuid}/tags", response_class=HTMLResponse)
async def add_conversation_tag_htmx(
    conversation_uuid: UUID,
    request: Request,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    ctx: RuntimeContext = Depends(get_default_context),
    current_user: dict = Depends(get_current_user),
    tag: Annotated[str, Form()] = "",
):
    """HTMX endpoint: adds a whole-conversation tag, returns the updated tags fragment."""
    conversation = await crud_conversation_logs.get(db, uuid=conversation_uuid)
    if not conversation:
        raise HTTPException(status_code=404, detail="Conversation not found")

    await _check_conversation_access(db, conversation, current_user)
    # The UI hides annotation from participants; the API must refuse it too.
    if not _can_annotate(current_user):
        raise HTTPException(status_code=403, detail="Only researchers can annotate")

    tag = tag.strip()
    tags = list(conversation["tags"])
    if tag and tag not in tags:
        tags.append(tag)
        await crud_conversation_logs.update(
            db, object=ConversationLogUpdateInternal(tags=tags), uuid=conversation_uuid
        )
        conversation["tags"] = tags

    return ctx.templates_api.TemplateResponse(
        request=request,
        name="user/_conversation_tags.html",
        context={"request": request, "conversation": conversation},
    )


@router.delete("/{conversation_uuid}/tags/{tag}", response_class=HTMLResponse)
async def remove_conversation_tag_htmx(
    conversation_uuid: UUID,
    tag: str,
    request: Request,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    ctx: RuntimeContext = Depends(get_default_context),
    current_user: dict = Depends(get_current_user),
):
    """HTMX endpoint: removes a whole-conversation tag, returns the updated tags fragment."""
    conversation = await crud_conversation_logs.get(db, uuid=conversation_uuid)
    if not conversation:
        raise HTTPException(status_code=404, detail="Conversation not found")

    await _check_conversation_access(db, conversation, current_user)
    # The UI hides annotation from participants; the API must refuse it too.
    if not _can_annotate(current_user):
        raise HTTPException(status_code=403, detail="Only researchers can annotate")

    tags = [t for t in conversation["tags"] if t != tag]
    if tags != conversation["tags"]:
        await crud_conversation_logs.update(
            db, object=ConversationLogUpdateInternal(tags=tags), uuid=conversation_uuid
        )
        conversation["tags"] = tags

    return ctx.templates_api.TemplateResponse(
        request=request,
        name="user/_conversation_tags.html",
        context={"request": request, "conversation": conversation},
    )


@router.post("/{conversation_uuid}/documents", response_class=HTMLResponse)
async def create_conversation_document_htmx(
    conversation_uuid: UUID,
    request: Request,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    ctx: RuntimeContext = Depends(get_default_context),
    current_user: dict = Depends(get_current_user),
    title: Annotated[str, Form()] = "",
    kind: Annotated[str, Form()] = "",
    content: Annotated[str, Form()] = "",
    tags: Annotated[str, Form()] = "",
):
    """HTMX endpoint: attaches a document (analysis) to a conversation."""
    conversation = await crud_conversation_logs.get(db, uuid=conversation_uuid)
    if not conversation:
        raise HTTPException(status_code=404, detail="Conversation not found")

    await _check_conversation_access(db, conversation, current_user)
    # The UI hides annotation from participants; the API must refuse it too.
    if not _can_annotate(current_user):
        raise HTTPException(status_code=403, detail="Only researchers can annotate")

    title = title.strip()
    kind = kind.strip()
    content = content.strip()
    tag_list = [t.strip() for t in tags.split(",") if t.strip()]

    if not title or not kind or not content:
        raise HTTPException(
            status_code=422, detail="title, kind and content are required"
        )

    new_document = await crud_conversation_documents.create(
        db,
        ConversationDocumentCreateInternal(
            conversation_log_id=conversation["id"],
            title=title,
            kind=kind,
            content=content,
            tags=tag_list,
            created_by_id=current_user["id"],
        ),
        schema_to_select=ConversationDocumentRead,
    )

    response = ctx.templates_api.TemplateResponse(
        request=request,
        name="user/_conversation_document_create_result.html",
        context={
            "request": request,
            "conversation": conversation,
            "doc": new_document,
        },
    )
    response.headers["HX-Trigger"] = "documentCreated"
    return response


@router.get("/{conversation_uuid}/documents/{document_id}", response_class=HTMLResponse)
async def get_conversation_document_htmx(
    conversation_uuid: UUID,
    document_id: int,
    request: Request,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    ctx: RuntimeContext = Depends(get_default_context),
    current_user: dict = Depends(get_current_user),
):
    """HTMX endpoint: renders a single document's full content for the view modal."""
    conversation = await crud_conversation_logs.get(db, uuid=conversation_uuid)
    if not conversation:
        raise HTTPException(status_code=404, detail="Conversation not found")

    await _check_conversation_access(db, conversation, current_user)

    document = await crud_conversation_documents.get(
        db, id=document_id, conversation_log_id=conversation["id"]
    )
    if not document:
        raise HTTPException(status_code=404, detail="Document not found")

    _, html = render_markdown(document["content"])

    return ctx.templates_api.TemplateResponse(
        request=request,
        name="user/_conversation_document_view.html",
        context={"request": request, "doc": document, "html": html},
    )


@router.delete("/{conversation_uuid}/documents/{document_id}", response_class=Response)
async def delete_conversation_document_htmx(
    conversation_uuid: UUID,
    document_id: int,
    request: Request,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    current_user: dict = Depends(get_current_user),
):
    """HTMX endpoint: deletes a document attached to a conversation."""
    conversation = await crud_conversation_logs.get(db, uuid=conversation_uuid)
    if not conversation:
        raise HTTPException(status_code=404, detail="Conversation not found")

    await _check_conversation_access(db, conversation, current_user)
    # The UI hides annotation from participants; the API must refuse it too.
    if not _can_annotate(current_user):
        raise HTTPException(status_code=403, detail="Only researchers can annotate")

    document = await crud_conversation_documents.get(
        db, id=document_id, conversation_log_id=conversation["id"]
    )
    if not document:
        raise HTTPException(status_code=404, detail="Document not found")

    await crud_conversation_documents.delete(db, id=document_id)

    # Not 204: htmx never swaps content on a 204 response, even with
    # swap:'delete', so the row removal on the client would silently no-op.
    return Response(status_code=200)
