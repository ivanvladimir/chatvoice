import math
import statistics
import time
from contextvars import ContextVar
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID, uuid4

import regex
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.db.database import async_get_db
from ...core.dependencies.paths import RuntimeContext, get_default_context
from ...crud.projects import crud_projects
from ...models.conversation import ConversationLog, ConversationTurn
from ...models.user import User
from ..dependencies import get_current_project_viewer
from .conversations import _check_project_access

router = APIRouter(prefix="/conversations", tags=["conversations"])

# One default for every stats view and export, so their numbers agree.
DEFAULT_MIN_TURNS = 10
# A conversation closed this long after its last turn was probably left open
# (an abandoned tab): its duration is flagged rather than trusted.
IDLE_TAIL_SECONDS = 30 * 60

REGEX_TIMEOUT_SECONDS = 0.2
# All searches of one request share this budget: they run on the event loop,
# so many 0.2 s searches would otherwise freeze every chat for minutes.
# shortcut: caps the freeze at ~1 s per request; move filtering to a thread
# (asyncio.to_thread) if stats need longer budgets.
REGEX_BUDGET_SECONDS = 1.0
_regex_deadline: ContextVar[float | None] = ContextVar("regex_deadline", default=None)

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

                if show_turns:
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
    per turn, or user/system words per turn (separately or side by side) --
    filtered by a regex on the conversation owner's username and a minimum turn
    count. Metrics are computed as in the stats view, and access is gated the
    same way.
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
