import asyncio
import io
import json
import math
import re
import shutil
import unicodedata
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated
from urllib.parse import urlencode
from uuid import UUID

import yaml
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    Form,
    HTTPException,
    Request,
    Response,
    UploadFile,
)
from fastapi import File as FileForm
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    StreamingResponse,
)
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.commands import COMMANDS
from ...core.conversation import script_errors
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
from ...utils.markdown import render_markdown
from ...utils.project import (
    CONVERSATIONS_DIR,
    GitImportError,
    clone_project_directory,
    create_project_directory,
    derive_project_name_from_git_url,
    list_project_files,
    project_directory_exists,
    python_files,
    reload_project_directory,
    run_git,
    validate_git_url,
)
from ..dependencies import (
    get_current_editor,
    get_current_editor_or_admin,
    get_current_project_viewer,
    get_current_user,
)

router = APIRouter(prefix="/projects", tags=["projects"])
log = get_logger(__name__)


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


templates = Jinja2Templates(directory="chatvoice/api/templates")

ALLOWED_EXTENSIONS = {".yaml", ".yml", ".html", ".md", ".txt", ".toml"}
README_FILENAMES = ("README.md", "readme.md", "Readme.md", "README")
# Project files are scripts and text; matches Starlette's 1 MB cap on the
# editor's save form, so an upload can't hold more than the editor can save.
MAX_UPLOAD_BYTES = 1024 * 1024


# ─── PYDANTIC MODEL FOR CREATE FILE ───
class CreateFileRequest(BaseModel):
    path: str


# ─── DEPENDENCY INJECTION ───
async def get_project_base(
    project_uuid: UUID,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    current_user: dict = Depends(get_current_editor),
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


# ─── HELPERS ───
def _validate_file_path(base_path: Path, file_path_str: str) -> Path:
    """
    Validate a file path is securely inside base_path.
    Uses relative_to() which is mathematically safe against traversal bypasses.
    """
    target = (base_path / file_path_str).resolve()
    try:
        target.relative_to(base_path)
    except ValueError:
        raise HTTPException(
            status_code=403, detail="Esa ruta queda fuera del proyecto."
        )
    return target


def _create_zip_sync(
    base_path: Path, allowed_extensions: set
) -> tuple[io.BytesIO, int]:
    """Synchronous ZIP creation to be run in a thread."""
    zip_buffer = io.BytesIO()
    file_count = 0

    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zipf:
        for file_path in base_path.rglob("*"):
            if file_path.is_file() and file_path.suffix.lower() in allowed_extensions:
                arcname = file_path.relative_to(base_path)
                zipf.write(file_path, arcname)
                file_count += 1

    zip_buffer.seek(0)
    return zip_buffer, file_count


def normalize_project_name(name: str, max_length: int = 100) -> str:
    """
    Normalize a project name into a GitHub-style slug.
    """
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


# ─── ENDPOINTS ───
@router.post("/api/{project_uuid}/files/upload")
async def upload_files(
    request: Request,
    project_uuid: UUID,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    current_user: dict = Depends(get_current_editor_or_admin),
    files: list[UploadFile] = FileForm(...),
    directory: str = Form(""),
    replace: bool = Form(False),
):
    base_path, project = await get_project_base(
        project_uuid, db, current_user, need_edit=True
    )

    if not base_path.is_dir():
        raise HTTPException(
            status_code=404, detail="La carpeta del proyecto no está en el servidor."
        )

    # Resolve target directory
    dir_clean = directory.strip().strip("/")
    if dir_clean:
        target_dir = _validate_file_path(base_path, dir_clean)
        await asyncio.to_thread(target_dir.mkdir, parents=True, exist_ok=True)
    else:
        target_dir = base_path

    uploaded = 0
    skipped = []
    existing = []  # names the client can offer to replace

    for file in files:
        filename = Path(file.filename).name  # strip any path components
        if not filename:
            continue

        ext = Path(filename).suffix.lower()
        if ext not in ALLOWED_EXTENSIONS:
            skipped.append(f"{filename} (extensión no permitida)")
            continue

        dest = _validate_file_path(target_dir, filename)

        if dest.exists() and not replace:
            skipped.append(f"{filename} (ya existe)")
            existing.append(filename)
            continue

        try:
            content = await file.read(MAX_UPLOAD_BYTES + 1)
            if len(content) > MAX_UPLOAD_BYTES:
                skipped.append(f"{filename} (más de 1 MB)")
                continue
            await asyncio.to_thread(dest.write_bytes, content)  # Sync write offloaded
            uploaded += 1
        except Exception:
            log.exception("project_file_upload_failed", file=str(dest))
            skipped.append(f"{filename} (no se pudo guardar)")

    return {
        "uploaded_count": uploaded,
        "skipped": skipped,
        "existing": existing,
    }


@router.delete("/api/{project_uuid}/files")
async def delete_file(
    request: Request,
    project_uuid: UUID,
    body: CreateFileRequest,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    current_user: dict = Depends(get_current_editor_or_admin),
):
    base_path, project = await get_project_base(
        project_uuid, db, current_user, need_edit=True
    )
    target_file = _validate_file_path(base_path, body.path.strip())

    if not target_file.exists():
        raise HTTPException(status_code=404, detail="Ese archivo ya no existe.")
    if not target_file.is_file():
        raise HTTPException(
            status_code=400, detail="Esa ruta es una carpeta, no un archivo."
        )
    if target_file.suffix.lower() not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400, detail="Ese tipo de archivo no se puede manejar aquí."
        )

    try:
        await asyncio.to_thread(target_file.unlink)
    except OSError as e:
        raise HTTPException(
            status_code=500, detail=f"No se pudo eliminar el archivo: {e}"
        )

    # Clean up empty parent directories (up to the project root)
    parent = target_file.parent
    while parent != base_path and parent.is_dir():
        try:
            await asyncio.to_thread(parent.rmdir)  # only removes if empty
            parent = parent.parent
        except OSError:
            break  # directory not empty, stop

    return {"message": "File deleted", "path": body.path}


@router.get("/{project_uuid}/files/{file_path:path}/download")
async def download_file(
    request: Request,
    project_uuid: UUID,
    file_path: str,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    current_user: dict = Depends(get_current_project_viewer),
):
    base_path, project = await get_project_base(project_uuid, db, current_user)
    target_file = _validate_file_path(base_path, file_path)

    if not target_file.exists() or not target_file.is_file():
        raise HTTPException(status_code=404, detail="Ese archivo ya no existe.")
    if target_file.suffix.lower() not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400, detail="Ese tipo de archivo no se puede manejar aquí."
        )

    return FileResponse(
        path=str(target_file),
        filename=target_file.name,
        media_type="application/octet-stream",
    )


@router.get("/{project_uuid}/download")
async def download_project(
    request: Request,
    project_uuid: UUID,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    current_user: dict = Depends(get_current_project_viewer),
):
    base_path, project = await get_project_base(project_uuid, db, current_user)

    if not base_path.is_dir():
        raise HTTPException(
            status_code=404, detail="La carpeta del proyecto no está en el servidor."
        )

    # Offload blocking ZIP creation to a thread
    zip_buffer, file_count = await asyncio.to_thread(
        _create_zip_sync, base_path, ALLOWED_EXTENSIONS
    )

    if file_count == 0:
        raise HTTPException(
            status_code=404, detail="El proyecto no tiene archivos para descargar."
        )

    timestamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    zip_filename = f"{project['project_name']}_{timestamp}.zip"

    return StreamingResponse(
        zip_buffer,
        media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename={zip_filename}"},
    )


@router.post("/api/{project_uuid}/files")
async def create_file(
    request: Request,
    project_uuid: UUID,
    body: CreateFileRequest,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    current_user: dict = Depends(get_current_editor_or_admin),
):
    base_path, project = await get_project_base(
        project_uuid, db, current_user, need_edit=True
    )
    file_path_str = body.path.strip()

    if not file_path_str:
        raise HTTPException(status_code=400, detail="Escribe un nombre de archivo.")

    target_file = _validate_file_path(base_path, file_path_str)

    if target_file.suffix.lower() not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Extensión no permitida. Usa: {', '.join(sorted(ALLOWED_EXTENSIONS))}",
        )

    if target_file.exists():
        raise HTTPException(
            status_code=409,
            detail=f"Ya existe {file_path_str}; elige otro nombre.",
        )

    try:
        await asyncio.to_thread(target_file.parent.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(target_file.touch)
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"No se pudo crear el archivo: {e}")

    return {"message": "File created", "path": file_path_str}


@router.post("/{project_uuid}/files", response_class=HTMLResponse)
async def list_project_files_htmx(
    request: Request,
    project_uuid: UUID,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    ctx: RuntimeContext = Depends(get_default_context),
    current_user: dict = Depends(get_current_project_viewer),
):
    base_path, project = await get_project_base(project_uuid, db, current_user)

    if not base_path.is_dir():
        raise HTTPException(
            status_code=404, detail="La carpeta del proyecto no está en el servidor."
        )

    files = list_project_files(
        project["owner_username"],
        project["project_name"],
        allowed_extensions=ALLOWED_EXTENSIONS,
    )
    # Already sorted by folder, so this keeps the order
    groups: dict[str, list[dict]] = {}
    for f in files:
        f["size_label"] = _size_label(f["size"])
        groups.setdefault(f["dir"], []).append(f)

    return ctx.templates_api.TemplateResponse(
        request=request,
        name="projects/files_list_content.html",
        context={
            "request": request,
            "project": project,
            "files": files,
            "groups": groups,
            "can_edit": await _can_edit(project_uuid, db, current_user),
            "plugins": [str(p.relative_to(base_path)) for p in python_files(base_path)],
            "allowed_extensions": sorted(ALLOWED_EXTENSIONS),
        },
    )


def _size_label(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


async def _can_edit(project_uuid: UUID, db: AsyncSession, current_user: dict) -> bool:
    """Editors/admins who own the project or are members with edit permission."""
    if current_user["role"] not in ("editor", "admin"):
        return False
    try:
        await get_project_base(project_uuid, db, current_user, need_edit=True)
    except HTTPException:
        return False
    return True


@router.get("/{project_uuid}/readme", response_class=HTMLResponse)
async def get_project_readme_htmx(
    request: Request,
    project_uuid: UUID,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    ctx: RuntimeContext = Depends(get_default_context),
    current_user: dict = Depends(get_current_project_viewer),
):
    """HTMX endpoint: renders the project's README (if any) as sanitized HTML."""
    base_path, project = await get_project_base(project_uuid, db, current_user)

    readme_path = None
    for filename in README_FILENAMES:
        candidate = base_path / filename
        if candidate.is_file():
            readme_path = candidate
            break

    if readme_path is None:
        return HTMLResponse(content="")

    content_text = await asyncio.to_thread(readme_path.read_text, encoding="utf-8")
    _, content_html = render_markdown(content_text)

    return ctx.templates_api.TemplateResponse(
        request=request,
        name="projects/readme_content.html",
        context={
            "request": request,
            "content": content_html,
            "filename": readme_path.name,
        },
    )


def _parse_changes(status: str, numstat: str) -> list[dict]:
    """Join `git status --porcelain` with `git diff --numstat HEAD` per path."""
    counts = {}
    for line in numstat.splitlines():
        added, deleted, path = line.split("\t", 2)
        # Renames show as "old => new"; key on the new name like status does
        counts[path.split(" => ")[-1]] = (added, deleted)
    changes = []
    for line in status.splitlines():
        code, path = line[:2].strip(), line[3:].split(" -> ")[-1]
        added, deleted = counts.get(path, ("", ""))
        changes.append(
            {"status": code, "path": path, "added": added, "deleted": deleted}
        )
    return changes


async def _render_changes(
    request: Request,
    ctx: RuntimeContext,
    base_path: Path,
    project: dict,
    can_edit: bool,
) -> Response:
    """The git changes card, or nothing when the project isn't a git repo."""
    if not (base_path / ".git").exists():
        return HTMLResponse(content="")

    try:
        last_commit, status, numstat = await asyncio.gather(
            run_git(base_path, "log", "-1", "--format=%h · %s · %cr"),
            run_git(base_path, "status", "--porcelain", "--untracked-files=all"),
            run_git(base_path, "diff", "--numstat", "HEAD"),
        )
    except GitImportError:
        log.exception("project_changes_failed", project_uuid=str(project["uuid"]))
        return HTMLResponse(content="")

    return ctx.templates_api.TemplateResponse(
        request=request,
        name="projects/changes_content.html",
        context={
            "request": request,
            "project": project,
            "can_reload": can_edit
            and bool(project["source_url"])
            and project["import_status"] in ("ready", "review"),
            "last_commit": last_commit.strip(),
            "changes": _parse_changes(status, numstat),
        },
    )


@router.get("/{project_uuid}/changes", response_class=HTMLResponse)
async def get_project_changes_htmx(
    request: Request,
    project_uuid: UUID,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    ctx: RuntimeContext = Depends(get_default_context),
    current_user: dict = Depends(get_current_project_viewer),
):
    """HTMX endpoint: files changed since the last commit, for git projects."""
    base_path, project = await get_project_base(project_uuid, db, current_user)
    can_edit = await _can_edit(project_uuid, db, current_user)
    return await _render_changes(request, ctx, base_path, project, can_edit)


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


@router.post(
    "/{project_uuid}/files/{filename:path}/editor-htmx", response_class=HTMLResponse
)
async def get_file_editor_htmx(
    request: Request,
    project_uuid: UUID,
    filename: str,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    ctx: RuntimeContext = Depends(get_default_context),
    current_user: dict = Depends(get_current_project_viewer),
):
    """HTMX endpoint that reads the file and returns the partial HTML."""
    base_path, project = await get_project_base(project_uuid, db, current_user)
    target_file = _validate_file_path(base_path, filename)

    if not target_file.exists() or target_file.suffix.lower() not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=404, detail="Ese archivo no existe o no se puede editar aquí."
        )

    try:
        content = await asyncio.to_thread(target_file.read_text, encoding="utf-8")
    except Exception:
        log.exception("project_file_read_failed", file=str(target_file))
        raise HTTPException(status_code=500, detail="No se pudo leer el archivo.")

    can_edit = await _can_edit(project_uuid, db, current_user)
    files = list_project_files(
        project["owner_username"],
        project["project_name"],
        allowed_extensions=ALLOWED_EXTENSIONS,
    )

    return ctx.templates_api.TemplateResponse(
        request=request,
        name="projects/file_editor_content.html",
        context={
            "request": request,
            "project": project,
            "filename": filename,
            "content": content,
            "can_edit": can_edit,
            "files": [f["rel_path"] for f in files],
            # The version the editor started from; a save from an older one is a conflict.
            "mtime": str(target_file.stat().st_mtime_ns),
            "commands": sorted(COMMANDS),
        },
    )


def _content_problem(filename: str, content: str) -> dict | None:
    """Why a YAML file would break its bot: bad YAML, or a script line that
    won't parse. None when it looks fine (or isn't YAML)."""
    if Path(filename).suffix.lower() not in (".yaml", ".yml"):
        return None
    try:
        data = yaml.safe_load(content)
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        return {
            "message": "El YAML no es válido; revisa la sangría, los dos puntos, "
            f"las comillas y los corchetes. Detalle: {getattr(e, 'problem', None) or e}",
            "line": mark.line + 1 if mark else None,
        }
    if isinstance(data, dict) and "script" in data:
        try:
            errors = script_errors(data)
        except Exception as e:  # a malformed section shape, e.g. strategies as a list
            errors = [str(e)]
        if errors:
            return {"message": "Error en el guion: " + "; ".join(errors), "line": None}
    return None


@router.post("/{project_uuid}/files/{filename:path}")
async def save_file(
    request: Request,
    project_uuid: UUID,
    filename: str,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    content: str = Form(...),
    mtime: str | None = Form(None),
    force: bool = Form(False),
    current_user: dict = Depends(get_current_editor_or_admin),
):
    """Saves the file. Called by standard JS fetch.

    Refuses (409) when the file changed since `mtime`, and (422) when YAML
    wouldn't load as a bot, unless `force` is set."""
    base_path, project = await get_project_base(
        project_uuid, db, current_user, need_edit=True
    )
    target_file = _validate_file_path(base_path, filename)

    if target_file.suffix.lower() not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Extensión no permitida. Usa: {', '.join(sorted(ALLOWED_EXTENSIONS))}",
        )

    if not force:
        if (
            mtime
            and target_file.exists()
            and str(target_file.stat().st_mtime_ns) != mtime
        ):
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "El archivo cambió en el servidor desde que lo abriste."
                },
            )
        problem = _content_problem(filename, content)
        if problem:
            raise HTTPException(status_code=422, detail=problem)

    try:
        await asyncio.to_thread(target_file.write_text, content, encoding="utf-8")
        return {"success": True, "mtime": str(target_file.stat().st_mtime_ns)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error saving file: {str(e)}")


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
        limit=items_per_page,  # FIXED: was (page) * items_per_page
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

    if not errors:
        try:
            create_project_directory(current_user["username"], project_name)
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


@router.delete("/{project_uuid}", response_class=Response)
async def delete_project_htmx(
    project_uuid: UUID,
    request: Request,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    current_user: dict = Depends(get_current_editor_or_admin),
):
    project = await crud_projects.get(db, uuid=project_uuid, is_deleted=False)

    # FIXED: Standardized dict access for current_user and project
    if not project or project["owner_id"] != current_user["id"]:
        raise HTTPException(status_code=404, detail="Proyecto no encontrado")

    await crud_projects.delete(
        db,
        uuid=project_uuid,
    )

    # Move the files aside: frees the name for reuse and stops the bot from
    # running. .trash/<user>/<name>-<ts> can't match a /<username>/<script> URL.
    owner = await crud_users.get(db, id=project["owner_id"])
    project_dir = CONVERSATIONS_DIR / owner["username"] / project["project_name"]
    if project_dir.is_dir():
        timestamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
        trash_dir = CONVERSATIONS_DIR / ".trash" / owner["username"]
        await asyncio.to_thread(trash_dir.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(
            shutil.move,
            project_dir,
            trash_dir / f"{project['project_name']}-{timestamp}",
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
    # Timestamps sort lexically, so the last match is the newest trashed copy.
    trashed = sorted(trash_dir.glob(f"{project['project_name']}-*"))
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

    # FIXED: Standardized dict access for current_user and project
    if not project or project["owner_id"] != current_user["id"]:
        raise HTTPException(status_code=404, detail="Proyecto no encontrado")

    # FIXED: Pass id as kwarg, don't inject it into the schema object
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


@router.get("/{project_uuid}/members/list", response_class=HTMLResponse)
async def get_members_list_htmx(
    request: Request,
    project_uuid: UUID,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    ctx: RuntimeContext = Depends(get_default_context),
    current_user: dict = Depends(get_current_user),
    error: str | None = None,
):
    """HTMX endpoint: Returns the HTML list of members for the modal."""
    project = await crud_projects.get(db, uuid=project_uuid)
    if not project or project["owner_id"] != current_user["id"]:
        raise HTTPException(status_code=404, detail="Project not found")

    # Query members and join with User to get usernames
    stmt = (
        select(ProjectMember, User.username)
        .join(User, ProjectMember.user_id == User.id)
        .where(ProjectMember.project_id == project["id"])
    )
    result = await db.execute(stmt)
    members_data = result.all()

    # Format for template: list of dicts
    members = [
        {
            "id": m.ProjectMember.id,
            "user_id": m.ProjectMember.user_id,
            "username": m.username,
            "permission": m.ProjectMember.permission,
        }
        for m in members_data
    ]

    return ctx.templates_api.TemplateResponse(
        request=request,
        name="projects/members_list.html",
        context={
            "request": request,
            "project_uuid": project_uuid,
            "members": members,
            "owner_id": project["owner_id"],
            "owner_username": current_user["username"],
            "error": error,
        },
    )


@router.post("/{project_uuid}/members", response_class=HTMLResponse)
async def add_member_htmx(
    request: Request,
    project_uuid: UUID,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    ctx: RuntimeContext = Depends(get_default_context),
    current_user: dict = Depends(get_current_user),
    identifier: str = Form(..., min_length=1),
    permission: str = Form(..., pattern="^(view|edit)$"),
):
    """HTMX endpoint: Adds a member and returns the updated list."""
    project = await crud_projects.get(db, uuid=project_uuid)
    if not project or project["owner_id"] != current_user["id"]:
        raise HTTPException(status_code=404, detail="Project not found")

    # 1. Fetch the actual ORM User object by username or email
    user_stmt = select(User).where(
        or_(User.username == identifier, User.email == identifier)
    )
    user_result = await db.execute(user_stmt)
    db_user = user_result.scalar_one_or_none()

    async def list_with(error: str) -> HTMLResponse:
        # 200 with the message inline: htmx doesn't swap error responses.
        return await get_members_list_htmx(
            request, project_uuid, db, ctx, current_user, error=error
        )

    if not db_user:
        return await list_with(f"No existe ningún usuario «{identifier}».")

    if db_user.id == project["owner_id"]:
        return await list_with("Eres el propietario; ya tienes acceso completo.")

    # Check if already a member
    existing_stmt = select(ProjectMember).where(
        and_(
            ProjectMember.project_id == project["id"],
            ProjectMember.user_id == db_user.id,
        )
    )
    existing_result = await db.execute(existing_stmt)
    if existing_result.scalar_one_or_none():
        return await list_with(f"«{identifier}» ya es miembro de este proyecto.")

    # 2. Fetch the actual ORM Project object
    # (We do this because crud_projects.get returns a dict, not an ORM object)
    project_stmt = select(Project).where(Project.uuid == project_uuid)
    project_orm_result = await db.execute(project_stmt)
    db_project = project_orm_result.scalar_one_or_none()

    # 3. Instantiate by passing the ORM objects to the relationships
    new_member = ProjectMember(project=db_project, user=db_user, permission=permission)

    db.add(new_member)
    await db.commit()
    await db.refresh(new_member)

    # Re-fetch the list to return updated HTML
    response = await get_members_list_htmx(request, project_uuid, db, ctx, current_user)
    return _hx_trigger(response, memberAdded=None, projectUpdated=None)


@router.delete("/{project_uuid}/members/{user_id}", response_class=Response)
async def remove_member_htmx(
    request: Request,
    project_uuid: UUID,
    user_id: int,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    current_user: dict = Depends(get_current_user),
):
    """HTMX endpoint: Removes a member."""
    project = await crud_projects.get(db, uuid=project_uuid)
    if not project or project["owner_id"] != current_user["id"]:
        raise HTTPException(status_code=404, detail="Project not found")

    stmt = select(ProjectMember).where(
        and_(
            ProjectMember.project_id == project["id"], ProjectMember.user_id == user_id
        )
    )
    result = await db.execute(stmt)
    member = result.scalar_one_or_none()

    if member:
        await db.delete(member)
        await db.commit()

    return _hx_trigger(
        Response(status_code=204), memberUpdated=None, projectUpdated=None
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


@router.patch("/{project_uuid}/members/{user_id}", response_class=Response)
async def update_member_permission_htmx(
    project_uuid: UUID,
    user_id: int,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    current_user: dict = Depends(get_current_user),
    permission: str = Form(..., pattern="^(view|edit)$"),
):
    """Change a member's permission in place."""
    project = await crud_projects.get(db, uuid=project_uuid)
    if not project or project["owner_id"] != current_user["id"]:
        raise HTTPException(status_code=404, detail="Proyecto no encontrado")

    result = await db.execute(
        update(ProjectMember)
        .where(
            ProjectMember.project_id == project["id"],
            ProjectMember.user_id == user_id,
        )
        .values(permission=permission)
    )
    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="Esa persona ya no es miembro")
    await db.commit()
    return _hx_trigger(
        Response(status_code=204), memberPermission=None, projectUpdated=None
    )
