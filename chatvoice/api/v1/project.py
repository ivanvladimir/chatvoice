import asyncio
import json
import math
import re
import shutil
import unicodedata
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated
from urllib.parse import urlencode
from uuid import UUID

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    Form,
    HTTPException,
    Request,
    Response,
)
from fastapi.responses import HTMLResponse
from sqlalchemy import case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.db.database import async_get_db, local_session
from ...core.dependencies.paths import RuntimeContext, get_default_context
from ...core.logger import get_logger
from ...crud.projects import crud_projects
from ...crud.users import crud_users
from ...models.conversation import ConversationLog
from ...models.project import Project, ProjectMember
from ...models.user import User
from ...schemas.project import (
    ProjectCreate,
    ProjectCreateInternal,
    ProjectImportInternal,
    ProjectListItem,
    ProjectUpdate,
    ProjectUpdateInternal,
)
from ...schemas.user import UserBrief
from ...utils.project import (
    CONVERSATIONS_DIR,
    GitImportError,
    clone_project_directory,
    create_project_directory,
    derive_project_name_from_git_url,
    project_directory_exists,
    python_files,
    reload_project_directory,
    validate_git_url,
)
from ..dependencies import (
    get_current_editor_or_admin,
    get_current_project_viewer,
    get_current_user,
)

router = APIRouter(prefix="/projects", tags=["projects"])
log = get_logger(__name__)

ALLOWED_EXTENSIONS = {".yaml", ".yml", ".html", ".md", ".txt", ".toml"}


def _card_select(user_id: int):
    """Projects plus what a card shows: owner, conversations, members, my access."""
    conv = (
        select(
            ConversationLog.project_id,
            func.count(ConversationLog.id).label("conversations"),
            func.max(ConversationLog.started_at).label("last_activity"),
        )
        .group_by(ConversationLog.project_id)
        .subquery()
    )
    members = (
        select(ProjectMember.project_id, func.count(ProjectMember.id).label("members"))
        .group_by(ProjectMember.project_id)
        .subquery()
    )
    mine = (
        select(ProjectMember.project_id, ProjectMember.permission)
        .where(ProjectMember.user_id == user_id)
        .subquery()
    )
    return (
        select(
            Project,
            User.username.label("owner_username"),
            conv.c.conversations,
            conv.c.last_activity,
            members.c.members,
            mine.c.permission,
        )
        .join(User, User.id == Project.owner_id)
        .outerjoin(conv, conv.c.project_id == Project.id)
        .outerjoin(members, members.c.project_id == Project.id)
        .outerjoin(mine, mine.c.project_id == Project.id)
    )


def _card_dict(row, user_id: int) -> dict:
    project = row.Project
    card = {c.name: getattr(project, c.name) for c in Project.__table__.columns}
    card.update(
        owner_username=row.owner_username,
        conversations=row.conversations or 0,
        last_activity=row.last_activity,
        members=row.members or 0,
        permission=row.permission,
        is_owner=project.owner_id == user_id,
    )
    return card


async def _get_card(db: AsyncSession, project_uuid, user_id: int) -> dict | None:
    stmt = _card_select(user_id).where(
        Project.uuid == project_uuid, Project.is_deleted.is_(False)
    )
    row = (await db.execute(stmt)).first()
    return _card_dict(row, user_id) if row else None


def _hx_trigger(response: Response, **events) -> Response:
    """Send several htmx events at once, each with an optional detail payload."""
    response.headers["HX-Trigger"] = json.dumps(
        {
            name: (detail if detail is not None else True)
            for name, detail in events.items()
        }
    )
    return response


async def get_project_base(
    project_uuid: UUID,
    db: AsyncSession,
    current_user: dict,
    need_edit: bool = False,
) -> tuple[Path, dict]:
    """DRY helper: Fetches project, verifies owner/member access, and resolves base path."""
    project = await crud_projects.get(db, uuid=project_uuid, is_deleted=False)
    if not project:
        raise HTTPException(status_code=404, detail="Proyecto no encontrado.")

    if project["owner_id"] != current_user["id"]:
        permission = (
            await db.execute(
                select(ProjectMember.permission).where(
                    ProjectMember.project_id == project["id"],
                    ProjectMember.user_id == current_user["id"],
                )
            )
        ).scalar_one_or_none()
        if permission is None:
            raise HTTPException(status_code=404, detail="Proyecto no encontrado.")
        if need_edit and permission != "edit":
            raise HTTPException(
                status_code=403,
                detail="Solo tienes permiso de lectura en este proyecto.",
            )

    # Files always live under the owner's username, regardless of which
    # authorized user (owner or member) is making the request.
    owner = await crud_users.get(db, id=project["owner_id"])
    if not owner:
        raise HTTPException(
            status_code=404, detail="No se encontró a la dueña o dueño del proyecto."
        )
    project["owner_username"] = owner["username"]

    base_path = (
        CONVERSATIONS_DIR / owner["username"] / project["project_name"]
    ).resolve()

    return base_path, project


async def _can_edit(project_uuid: UUID, db: AsyncSession, current_user: dict) -> bool:
    """Editors/admins who own the project or are members with edit permission."""
    if current_user["role"] not in ("editor", "admin"):
        return False
    try:
        await get_project_base(project_uuid, db, current_user, need_edit=True)
    except HTTPException:
        return False
    return True


def normalize_project_name(name: str, max_length: int = 100) -> str:
    """Normalize a project name into a GitHub-style slug."""
    if not name or not name.strip():
        raise ValueError("Project name cannot be empty")

    name = unicodedata.normalize("NFKD", name)
    name = name.encode("ascii", "ignore").decode("ascii")
    name = name.lower()
    name = re.sub(r"[^a-z0-9]+", "-", name)
    name = name.strip("-")

    if len(name) > max_length:
        name = name[:max_length].rstrip("-")

    if not name:
        raise ValueError("Project name normalizes to an empty string")

    return name


@router.get("/create-form", response_class=HTMLResponse)
async def get_create_form(
    request: Request,
    ctx: RuntimeContext = Depends(get_default_context),
    current_user: dict = Depends(get_current_user),
):
    return ctx.templates_api.TemplateResponse(
        request=request,
        name="projects/create_project_form.html",
        context={
            "request": request,
            "errors": [],
            "name": "",
            "project_name": "",
            "description": "",
        },
    )


@router.get("/import-form", response_class=HTMLResponse)
async def get_import_form(
    request: Request,
    ctx: RuntimeContext = Depends(get_default_context),
    current_user: dict = Depends(get_current_user),
):
    return ctx.templates_api.TemplateResponse(
        request=request,
        name="projects/import_project_form.html",
        context={
            "request": request,
            "errors": [],
            "name": "",
            "project_name": "",
            "git_url": "",
        },
    )


async def _run_git_import(
    project_uuid: UUID, username: str, project_name: str, git_url: str
) -> None:
    """Background task: clones the repo, then updates the project's status."""
    try:
        project_dir = await clone_project_directory(username, project_name, git_url)
    except (GitImportError, FileExistsError, OSError) as e:
        async with local_session() as db:
            await crud_projects.update(
                db,
                object=ProjectUpdate(import_status="error", import_error=str(e)[:1000]),
                uuid=project_uuid,
            )
        return

    async with local_session() as db:
        await crud_projects.update(
            db,
            # .py files run unsandboxed: an admin must accept them first.
            object=ProjectUpdate(
                import_status="review" if python_files(project_dir) else "ready"
            ),
            uuid=project_uuid,
        )


@router.post("/import", response_class=HTMLResponse)
async def import_project_htmx(
    request: Request,
    background_tasks: BackgroundTasks,
    name: Annotated[str, Form()],
    git_url: Annotated[str, Form()],
    db: Annotated[AsyncSession, Depends(async_get_db)],
    ctx: RuntimeContext = Depends(get_default_context),
    current_user: dict = Depends(get_current_editor_or_admin),
    project_name: Annotated[str | None, Form()] = None,
):
    errors: list[str] = []
    bad: set[str] = set()  # fields to mark as invalid

    name = name.strip()
    if not name:
        errors.append("El nombre del proyecto es obligatorio")
        bad.add("name")
    elif len(name) > 100:
        errors.append("El nombre no puede superar los 100 caracteres")
        bad.add("name")

    try:
        git_url = validate_git_url(git_url)
    except ValueError as e:
        errors.append(str(e))
        bad.add("git_url")

    resolved_project_name = ""
    if not errors:
        try:
            resolved_project_name = normalize_project_name(
                (project_name or "").strip()
                or derive_project_name_from_git_url(git_url)
            )
        except ValueError:
            errors.append("No se pudo derivar un identificador; escribe uno")
            bad.add("project_name")
        else:
            if project_directory_exists(
                current_user["username"], resolved_project_name
            ):
                errors.append(
                    f"Ya tienes un proyecto con el identificador «{resolved_project_name}»"
                )
                bad.add("project_name")

    if errors:
        return ctx.templates_api.TemplateResponse(
            request=request,
            name="projects/import_project_form.html",
            context={
                "request": request,
                "errors": errors,
                "bad": bad,
                "name": name,
                "project_name": resolved_project_name,
                "git_url": git_url,
            },
        )

    try:
        project_in = ProjectImportInternal(
            name=name,
            project_name=resolved_project_name,
            owner_id=current_user["id"],
            source_url=git_url,
        )
        new_project = await crud_projects.create(
            db, project_in, schema_to_select=ProjectListItem
        )

        background_tasks.add_task(
            _run_git_import,
            new_project["uuid"],
            current_user["username"],
            resolved_project_name,
            git_url,
        )

        response = ctx.templates_api.TemplateResponse(
            request=request,
            name="projects/create_success.html",
            context={"request": request},
        )
        # The list reloads in its own sort, search and page.
        return _hx_trigger(
            response,
            projectUpdated=None,
            projectCreated={
                "name": name,
                "files_url": str(
                    request.url_for(
                        "show_list_project_files", project_uuid=new_project["uuid"]
                    )
                ),
            },
        )

    except Exception:
        log.exception("project_import_failed", git_url=git_url)
        errors.append(
            "No pudimos guardar el proyecto. Inténtalo de nuevo en un momento."
        )
        return ctx.templates_api.TemplateResponse(
            request=request,
            name="projects/import_project_form.html",
            context={
                "request": request,
                "errors": errors,
                "bad": bad,
                "name": name,
                "project_name": resolved_project_name,
                "git_url": git_url,
            },
        )


@router.post("/links", response_class=HTMLResponse)
async def project_links_htmx(
    request: Request,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    ctx: RuntimeContext = Depends(get_default_context),
    current_user: dict = Depends(get_current_user),
    page: int = Form(1, ge=1),
    items_per_page: int = Form(12, ge=1, le=50),
    search: str | None = Form(None),
    sort_by: str = Form("created_at", pattern="^(name|created_at|is_active)$"),
    sort_order: str = Form("desc", pattern="^(asc|desc)$"),
):
    sort_columns = {
        "name": "name",
        "created_at": "created_at",
        "is_active": "is_active",
    }

    is_author = current_user["role"] in ("editor", "admin", "observer")
    # Search and pagination swap only the directory, so skip the author block then.
    directory_only = request.headers.get("HX-Target") == "bot-directory"

    # Authors already see their own and shared projects in "Mis proyectos".
    own_ids: list[int] = []
    if is_author:
        own_ids_stmt = (
            select(Project.id)
            .where(Project.owner_id == current_user["id"])
            .union(
                select(ProjectMember.project_id).where(
                    ProjectMember.user_id == current_user["id"]
                )
            )
        )
        own_ids = [row[0] for row in (await db.execute(own_ids_stmt)).all()]

    projects_result = await crud_projects.get_multi_joined(
        db,
        offset=(page - 1) * items_per_page,
        limit=items_per_page,
        sort_columns=[sort_columns[sort_by]],
        sort_orders=[sort_order],
        schema_to_select=ProjectListItem,
        join_model=User,
        join_prefix="owner_",
        join_schema_to_select=UserBrief,
        is_deleted=False,
        is_active=True,
        import_status="ready",
        **({"id__not_in": own_ids} if own_ids else {}),
        _or={
            "name__ilike": f"%{search}%",
            "description__ilike": f"%{search}%",
        }
        if search
        else {},
    )

    projects = [p for p in projects_result.get("data", []) if not p["owner_is_deleted"]]
    total_count = projects_result.get("total_count", 0)
    total_pages = math.ceil(total_count / items_per_page) if total_count > 0 else 1

    my_projects: list = []
    my_total = 0
    new_today = 0
    if is_author and not directory_only and own_ids:
        # started_at is stored as naive UTC in SQLite.
        since = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=24)
        last_activity = func.max(ConversationLog.started_at)
        my_stmt = (
            select(
                Project.uuid,
                Project.name,
                Project.project_name,
                Project.is_active,
                Project.import_status,
                User.username.label("owner_username"),
                func.count(ConversationLog.id).label("conversations"),
                last_activity.label("last_activity"),
                func.sum(case((ConversationLog.started_at >= since, 1), else_=0)).label(
                    "new_today"
                ),
            )
            .join(User, User.id == Project.owner_id)
            .outerjoin(ConversationLog, ConversationLog.project_id == Project.id)
            .where(Project.id.in_(own_ids), Project.is_deleted.is_(False))
            .group_by(Project.id)
            .order_by(last_activity.desc().nulls_last(), Project.created_at.desc())
        )
        rows = (await db.execute(my_stmt)).mappings().all()
        my_total = len(rows)
        my_projects = rows[:6]
        new_today = sum(r["new_today"] or 0 for r in rows)

    return ctx.templates_api.TemplateResponse(
        request=request,
        name="projects/bot_directory.html"
        if directory_only
        else "projects/project_links.html",
        context={
            "request": request,
            "current_name": current_user["name"],
            "is_author": is_author,
            "can_create": current_user["role"] in ("editor", "admin"),
            "my_projects": my_projects,
            "my_total": my_total,
            "new_today": new_today,
            "directory_only": directory_only,
            "projects": projects,
            "total_count": total_count,
            "total_pages": total_pages,
            "page": page,
            "items_per_page": items_per_page,
            "search": search or "",
            "sort_by": sort_by,
            "sort_order": sort_order,
        },
    )


@router.post("/list", response_class=HTMLResponse)
async def projects_list_htmx(
    request: Request,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    ctx: RuntimeContext = Depends(get_default_context),
    current_user: dict = Depends(get_current_project_viewer),
    page: int = Form(1, ge=1),
    items_per_page: int = Form(12, ge=1, le=50),
    search: str | None = Form(None),
    sort_by: str = Form("created_at", pattern="^(name|created_at|is_active)$"),
    sort_order: str = Form("desc", pattern="^(asc|desc)$"),
    owner: str = Form("", pattern="^(|mine|shared)$"),
):
    sort_columns = {
        "name": "name",
        "created_at": "created_at",
        "is_active": "is_active",
    }

    # A user can see projects they own AND projects they were added to as a member.
    accessible_ids_stmt = (
        select(Project.id)
        .where(Project.owner_id == current_user["id"])
        .union(
            select(ProjectMember.project_id).where(
                ProjectMember.user_id == current_user["id"]
            )
        )
    )
    accessible_ids = [row[0] for row in (await db.execute(accessible_ids_stmt)).all()]

    conditions = [Project.id.in_(accessible_ids), Project.is_deleted.is_(False)]
    if owner == "mine":
        conditions.append(Project.owner_id == current_user["id"])
    elif owner == "shared":
        conditions.append(Project.owner_id != current_user["id"])
    if search:
        conditions.append(
            or_(
                Project.name.ilike(f"%{search}%"),
                Project.description.ilike(f"%{search}%"),
            )
        )
    total_count = (
        await db.execute(select(func.count(Project.id)).where(*conditions))
    ).scalar_one()
    total_pages = math.ceil(total_count / items_per_page) if total_count > 0 else 1
    page = min(page, total_pages)  # a delete can empty the last page

    sort_column = getattr(Project, sort_columns[sort_by])
    stmt = (
        _card_select(current_user["id"])
        .where(*conditions)
        .order_by(sort_column.desc() if sort_order == "desc" else sort_column.asc())
        .offset((page - 1) * items_per_page)
        .limit(items_per_page)
    )
    projects = [
        _card_dict(row, current_user["id"]) for row in (await db.execute(stmt)).all()
    ]

    results_only = request.headers.get("HX-Target") == "projects-results"
    deleted = []
    if not results_only:
        deleted = (
            await db.execute(
                select(Project.uuid, Project.name)
                .where(
                    Project.owner_id == current_user["id"],
                    Project.is_deleted.is_(True),
                )
                .order_by(Project.deleted_at.desc())
                .limit(5)
            )
        ).all()

    response = ctx.templates_api.TemplateResponse(
        request=request,
        # Search and pagination swap only the results, keeping the search field.
        name="projects/project_results.html"
        if results_only
        else "projects/project_list.html",
        context={
            "request": request,
            "projects": projects,
            "total_count": total_count,
            "total_pages": total_pages,
            "page": page,
            "items_per_page": items_per_page,
            "search": search or "",
            "sort_by": sort_by,
            "sort_order": sort_order,
            "owner": owner,
            "deleted": deleted,
            "can_create": current_user["role"] in ("editor", "admin"),
        },
    )
    # Keep the view in the address bar so refresh, back and shared links reopen it.
    query = {
        k: v
        for k, v in {
            "search": search or "",
            "owner": owner,
            "sort_by": "" if sort_by == "created_at" else sort_by,
            "sort_order": "" if sort_order == "desc" else sort_order,
            "page": "" if page == 1 else str(page),
        }.items()
        if v
    }
    response.headers["HX-Replace-Url"] = str(request.url_for("projects_page")) + (
        "?" + urlencode(query) if query else ""
    )
    return response


@router.get("/{project_uuid}/card", response_class=HTMLResponse)
async def get_project_card_htmx(
    request: Request,
    project_uuid: UUID,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    ctx: RuntimeContext = Depends(get_default_context),
    current_user: dict = Depends(get_current_project_viewer),
):
    """HTMX endpoint: re-renders a single project card (used to poll import status)."""
    project = await _get_card(db, project_uuid, current_user["id"])
    # Owners and members only; permission is set exactly when the user is a member.
    if not project or not (project["is_owner"] or project["permission"]):
        raise HTTPException(status_code=404, detail="Project not found")

    return ctx.templates_api.TemplateResponse(
        request=request,
        name="projects/project_card.html",
        context={"request": request, "project": project},
    )


@router.post("/create", response_class=HTMLResponse)
async def create_project_htmx(
    request: Request,
    name: Annotated[str, Form()],
    db: Annotated[AsyncSession, Depends(async_get_db)],
    project_name: Annotated[str, Form()],
    ctx: RuntimeContext = Depends(get_default_context),
    current_user: dict = Depends(get_current_editor_or_admin),
    description: Annotated[str | None, Form()] = None,
):
    errors: list[str] = []
    bad: set[str] = set()  # fields to mark as invalid

    name = name.strip()
    description = description.strip() if description else None
    try:
        project_name = normalize_project_name(project_name.strip())
    except ValueError:
        project_name = ""

    if not name:
        errors.append("El nombre del proyecto es obligatorio")
        bad.add("name")
    elif len(name) > 100:
        errors.append("El nombre no puede superar los 100 caracteres")
        bad.add("name")
    if not project_name:
        errors.append("El identificador necesita al menos una letra o número")
        bad.add("project_name")

    created_dir: Path | None = None
    if not errors:
        try:
            created_dir = create_project_directory(
                current_user["username"], project_name
            )
        except FileNotFoundError:
            errors.append(
                "La plantilla base no está disponible; avisa a un administrador"
            )
        except FileExistsError:
            errors.append(
                f"Ya tienes un proyecto con el identificador «{project_name}»"
            )
            bad.add("project_name")

    if errors:
        return ctx.templates_api.TemplateResponse(
            request=request,
            name="projects/create_project_form.html",
            context={
                "request": request,
                "errors": errors,
                "bad": bad,
                "name": name,
                "project_name": project_name,
                "description": description,
            },
        )

    try:
        project_in = ProjectCreate(
            name=name,
            project_name=str(project_name),
            description=description,
        )
        project_data = project_in.model_dump()
        project_data["owner_id"] = current_user["id"]
        project_obj = ProjectCreateInternal(**project_data)

        new_project = await crud_projects.create(
            db, project_obj, schema_to_select=ProjectListItem
        )

        response = ctx.templates_api.TemplateResponse(
            request=request,
            name="projects/create_success.html",
            context={"request": request},
        )
        # The list reloads in its own sort, search and page.
        return _hx_trigger(
            response,
            projectUpdated=None,
            projectCreated={
                "name": name,
                "files_url": str(
                    request.url_for(
                        "show_list_project_files", project_uuid=new_project["uuid"]
                    )
                ),
            },
        )

    except Exception:
        if created_dir is not None:
            await asyncio.to_thread(shutil.rmtree, created_dir, True)
        log.exception("project_create_failed", project_name=project_name)
        errors.append(
            "No pudimos guardar el proyecto. Inténtalo de nuevo en un momento."
        )
        return ctx.templates_api.TemplateResponse(
            request=request,
            name="projects/create_project_form.html",
            context={
                "request": request,
                "errors": errors,
                "bad": bad,
                "name": name,
                "project_name": project_name,
                "description": description,
            },
        )


@router.post("/{project_uuid}/reload", response_class=Response)
async def reload_project_htmx(
    project_uuid: UUID,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    current_user: dict = Depends(get_current_editor_or_admin),
):
    """Replace an imported project's files with its repository's latest commit."""
    base_path, project = await get_project_base(
        project_uuid, db, current_user, need_edit=True
    )
    if not project["source_url"] or project["import_status"] not in (
        "ready",
        "review",
    ):
        raise HTTPException(
            status_code=409, detail="Este proyecto no se puede recargar ahora."
        )

    async def block_runs() -> None:
        # Before new files land: a new .py must never run while the project
        # still says "ready". A failure after this leaves it in review (safe).
        await crud_projects.update(
            db, object=ProjectUpdate(import_status="review"), uuid=project_uuid
        )

    try:
        py_changed = await reload_project_directory(
            base_path, project["source_url"], before_change=block_runs
        )
    except (GitImportError, ValueError) as e:
        log.warning("project_reload_failed", project_uuid=str(project_uuid))
        raise HTTPException(status_code=502, detail=str(e))

    message = "Proyecto recargado desde el repositorio."
    if not py_changed:
        await crud_projects.update(
            db,
            object=ProjectUpdate(import_status=project["import_status"]),
            uuid=project_uuid,
        )
    else:
        # .py files run unsandboxed: new or changed ones need an admin again.
        message += " Trae plugins (.py) nuevos o cambiados: un administrador debe aprobarlos antes de usarlo."
    log.info("project_reloaded", project_uuid=str(project_uuid), py_changed=py_changed)
    return _hx_trigger(
        Response(status_code=204),
        **{
            "reload-protected": None,
            "show-toast": {"message": message, "type": "success"},
        },
    )


@router.post("/{project_uuid}/reimport", response_class=Response)
async def reimport_project_htmx(
    project_uuid: UUID,
    background_tasks: BackgroundTasks,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    current_user: dict = Depends(get_current_editor_or_admin),
):
    """Retry a failed git import with the same repository URL."""
    project = await crud_projects.get(db, uuid=project_uuid, is_deleted=False)
    if not project or project["owner_id"] != current_user["id"]:
        raise HTTPException(status_code=404, detail="Proyecto no encontrado")
    if project["import_status"] != "error" or not project["source_url"]:
        raise HTTPException(
            status_code=409, detail="Este proyecto no tiene una importación fallida"
        )

    await crud_projects.update(
        db,
        object=ProjectUpdate(import_status="importing", import_error=None),
        uuid=project_uuid,
    )
    background_tasks.add_task(
        _run_git_import,
        project_uuid,
        current_user["username"],
        project["project_name"],
        project["source_url"],
    )
    return _hx_trigger(Response(status_code=204), projectUpdated=None)


@router.delete("/{project_uuid}", response_class=Response)
async def delete_project_htmx(
    project_uuid: UUID,
    request: Request,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    current_user: dict = Depends(get_current_editor_or_admin),
):
    project = await crud_projects.get(db, uuid=project_uuid, is_deleted=False)

    if not project or project["owner_id"] != current_user["id"]:
        raise HTTPException(status_code=404, detail="Proyecto no encontrado")

    await crud_projects.delete(
        db,
        uuid=project_uuid,
    )

    # Move the files aside: frees the name for reuse and stops the bot from
    # running. .trash/<user>/<name>-<uuid>-<ts> can't match a /<username>/<script> URL.
    owner = await crud_users.get(db, id=project["owner_id"])
    project_dir = CONVERSATIONS_DIR / owner["username"] / project["project_name"]
    if project_dir.is_dir():
        timestamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S_%f")
        trash_dir = CONVERSATIONS_DIR / ".trash" / owner["username"]
        await asyncio.to_thread(trash_dir.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(
            shutil.move,
            project_dir,
            trash_dir / f"{project['project_name']}-{project_uuid}-{timestamp}",
        )

    # Not 204: htmx never swaps content on a 204 response, even with
    # swap:'delete', so the card removal on the client would silently no-op.
    return _hx_trigger(
        Response(status_code=200),
        projectDeleted={
            "name": project["name"],
            "restore_url": str(
                request.url_for("restore_project_htmx", project_uuid=project_uuid)
            ),
        },
        projectUpdated=None,
    )


@router.post("/{project_uuid}/restore", response_class=Response)
async def restore_project_htmx(
    project_uuid: UUID,
    request: Request,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    current_user: dict = Depends(get_current_editor_or_admin),
):
    """Undo a delete: bring the newest trashed copy of the files back."""
    project = await crud_projects.get(db, uuid=project_uuid, is_deleted=True)
    if not project or project["owner_id"] != current_user["id"]:
        raise HTTPException(status_code=404, detail="Proyecto no encontrado")

    owner = await crud_users.get(db, id=project["owner_id"])
    project_dir = CONVERSATIONS_DIR / owner["username"] / project["project_name"]
    trash_dir = CONVERSATIONS_DIR / ".trash" / owner["username"]
    if project_dir.exists():
        raise HTTPException(
            status_code=409, detail="Otro proyecto ya usa ese identificador"
        )
    # Match this project's UUID first; fall back to legacy exact timestamp suffix
    # so deleting `bot-v2` can never collide with restoring `bot`.
    trashed = sorted(trash_dir.glob(f"{project['project_name']}-{project_uuid}-*"))
    if not trashed and trash_dir.is_dir():
        legacy_re = re.compile(
            rf"^{re.escape(project['project_name'])}-\d{{8}}_\d{{6}}$"
        )
        trashed = sorted(p for p in trash_dir.iterdir() if legacy_re.match(p.name))
    if trashed:
        await asyncio.to_thread(shutil.move, trashed[-1], project_dir)

    await db.execute(
        update(Project)
        .where(Project.uuid == project_uuid)
        .values(is_deleted=False, deleted_at=None)
    )
    await db.commit()
    return _hx_trigger(
        Response(status_code=200),
        projectRestored={"name": project["name"]},
        projectUpdated=None,
    )


@router.patch("/{project_uuid}/toggle-active", response_class=Response)
async def toggle_project_active_htmx(
    project_uuid: UUID,
    request: Request,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    current_user: dict = Depends(get_current_editor_or_admin),
):
    project = await crud_projects.get(db, uuid=project_uuid, is_deleted=False)

    if not project or project["owner_id"] != current_user["id"]:
        raise HTTPException(status_code=404, detail="Proyecto no encontrado")

    await crud_projects.update(
        db,
        object=ProjectUpdateInternal(is_active=not project["is_active"]),
        uuid=project_uuid,
    )

    return _hx_trigger(
        Response(status_code=204),
        projectUpdated=None,
        projectToggled={"name": project["name"], "published": not project["is_active"]},
    )
