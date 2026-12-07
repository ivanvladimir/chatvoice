import asyncio
import io
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated
from uuid import UUID

import yaml
from fastapi import (
    APIRouter,
    Depends,
    Form,
    HTTPException,
    Request,
    Response,
    UploadFile,
)
from fastapi import File as FileForm
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.commands import COMMANDS
from ...core.conversation import script_errors
from ...core.db.database import async_get_db
from ...core.dependencies.paths import RuntimeContext, get_default_context
from ...core.logger import get_logger
from ...utils.markdown import render_markdown
from ...utils.project import (
    GitImportError,
    list_project_files,
    python_files,
    run_git,
)
from ..dependencies import get_current_editor_or_admin, get_current_project_viewer
from .project import ALLOWED_EXTENSIONS, _can_edit, get_project_base

router = APIRouter(prefix="/projects", tags=["projects"])
log = get_logger(__name__)

README_FILENAMES = ("README.md", "readme.md", "Readme.md", "README")
# Project files are scripts and text; matches Starlette's 1 MB cap on the
# editor's save form, so an upload can't hold more than the editor can save.
MAX_UPLOAD_BYTES = 1024 * 1024
_MONTHS = "ene feb mar abr may jun jul ago sep oct nov dic".split()


class CreateFileRequest(BaseModel):
    path: str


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


def _size_label(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def _parse_commit(line: str) -> dict:
    """`git log --format=%h%x1f%s%x1f%cs` -> hash, message, Spanish date."""
    sha, _, rest = line.strip().partition("\x1f")
    message, _, day = rest.partition("\x1f")
    try:
        y, m, d = (int(x) for x in day.split("-"))
        day = f"{d} {_MONTHS[m - 1]} {y}"
    except ValueError:
        pass
    return {"sha": sha, "message": message, "date": day}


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
            run_git(base_path, "log", "-1", "--format=%h%x1f%s%x1f%cs"),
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
            "commit": _parse_commit(last_commit),
            "host": "GitLab" if "gitlab" in (project["source_url"] or "") else "GitHub",
            "changes": _parse_changes(status, numstat),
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
        # Plugins too: authors download the ZIP as a backup before risky actions.
        _create_zip_sync, base_path, ALLOWED_EXTENSIONS | {".py"}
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
    # Edited or new since the last commit: a reload from git replaces these.
    git_status = {}
    if (base_path / ".git").exists():
        try:
            status = await run_git(
                base_path, "status", "--porcelain", "--untracked-files=all"
            )
            git_status = {c["path"]: c["status"] for c in _parse_changes(status, "")}
        except GitImportError:
            log.exception("project_status_failed", project_uuid=str(project_uuid))
    # Already sorted by folder, so this keeps the order
    groups: dict[str, list[dict]] = {}
    for f in files:
        f["size_label"] = _size_label(f["size"])
        f["git_status"] = git_status.get(f["rel_path"])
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
