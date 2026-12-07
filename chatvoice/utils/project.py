import asyncio
import os
import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path
from urllib.parse import urlsplit

from ..core.config import APP_ROOT, get_settings

# Hosts allowed for the "import from Git" feature. Kept narrow on purpose:
# self-hosted git servers or arbitrary schemes (file://, ssh://, git@...)
# aren't validated the same way and could be used to reach internal hosts.
ALLOWED_GIT_HOSTS = {"github.com", "www.github.com", "gitlab.com", "www.gitlab.com"}

GIT_CLONE_TIMEOUT_SECONDS = 90

settings = get_settings()
# Where bots run from (see core/dependencies/paths.py): files must land here too.
CONVERSATIONS_DIR = settings.resolved_conversation_dir()


class GitImportError(Exception):
    """Raised when a project cannot be imported from a git repository."""


def validate_git_url(git_url: str) -> str:
    """
    Validate that git_url is an HTTPS URL pointing at github.com or gitlab.com.

    Returns the URL unchanged (for convenient chaining) or raises ValueError.
    """
    git_url = git_url.strip()
    parsed = urlsplit(git_url)

    if parsed.scheme != "https":
        raise ValueError("La URL debe usar https://")
    if parsed.username or parsed.password:
        raise ValueError("La URL no debe incluir credenciales")
    if parsed.hostname not in ALLOWED_GIT_HOSTS:
        raise ValueError("Solo se admiten repositorios de github.com o gitlab.com")
    if not parsed.path.strip("/"):
        raise ValueError("La URL debe incluir la ruta del repositorio")

    return git_url


def derive_project_name_from_git_url(git_url: str) -> str:
    """Derive a repo-name slug from a git URL, e.g. .../org/my-repo.git -> my-repo."""
    path = urlsplit(git_url).path.strip("/")
    name = path.rsplit("/", 1)[-1]
    if name.endswith(".git"):
        name = name[: -len(".git")]
    return name


def _clone_error_message(stderr: str) -> str:
    """Plain Spanish for the git failures authors actually hit."""
    low = stderr.lower()
    if "not found" in low or "does not exist" in low:
        return "No encontramos el repositorio. Revisa la URL y que sea público."
    if "could not read username" in low or "authentication" in low:
        return "El repositorio es privado o pide contraseña; solo se pueden importar repositorios públicos."
    if "could not resolve host" in low or "unable to access" in low:
        return "No pudimos conectar con el servidor del repositorio. Inténtalo de nuevo en un momento."
    first = next((line for line in stderr.splitlines() if line.strip()), "")
    return f"git clone falló: {first}"[:300] if first else "git clone falló"


async def clone_project_directory(
    username: str,
    project_name: str,
    git_url: str,
    base_path: str | Path = CONVERSATIONS_DIR,
) -> Path:
    """
    Clone git_url into base_path/username/project_name.

    Args:
        username: Owner's username (used as a subdirectory).
        project_name: Project's normalized name (used as a subdirectory).
        git_url: HTTPS URL of the repository to clone. Must already be
            validated with validate_git_url().
        base_path: Root directory under which user/project folders live.

    Returns:
        Path to the newly cloned project directory.

    Raises:
        FileExistsError: If the target project directory already exists.
        GitImportError: If the clone fails or times out.
    """
    project_dir = Path(base_path) / username / project_name

    if project_dir.exists():
        raise FileExistsError(f"Project directory already exists: {project_dir}")

    project_dir.parent.mkdir(parents=True, exist_ok=True)

    process = await asyncio.create_subprocess_exec(
        "git",
        "clone",
        # Links become plain files: a link like notes.md -> plugins/x.py would
        # let the file editor rewrite plugin code after an admin approved it.
        "-c",
        "core.symlinks=false",
        "--depth",
        "1",
        "--",
        git_url,
        str(project_dir),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    try:
        _, stderr = await asyncio.wait_for(
            process.communicate(), timeout=GIT_CLONE_TIMEOUT_SECONDS
        )
    except TimeoutError:
        process.kill()
        await process.wait()
        shutil.rmtree(project_dir, ignore_errors=True)
        raise GitImportError("Tiempo de espera agotado al clonar el repositorio")

    if process.returncode != 0:
        shutil.rmtree(project_dir, ignore_errors=True)
        raise GitImportError(_clone_error_message(stderr.decode(errors="replace")))

    if not (project_dir / "main.yaml").is_file():
        shutil.rmtree(project_dir, ignore_errors=True)
        raise GitImportError(
            "El repositorio no parece un proyecto chatvoice (falta main.yaml)"
        )

    return project_dir


async def run_git(
    project_dir: Path, *args: str, timeout: float = 10, network: bool = False
) -> str:
    """Run git in an existing project checkout; GitImportError on failure."""
    process = await asyncio.create_subprocess_exec(
        "git",
        "-c",
        "core.quotepath=false",
        # Same rule as the clone: links become plain files (see above).
        "-c",
        "core.symlinks=false",
        "-C",
        str(project_dir),
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        # Never wait on a password prompt for a repo that went private
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    try:
        out, err = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except TimeoutError:
        process.kill()
        await process.wait()
        raise GitImportError("Tiempo de espera agotado con git")
    if process.returncode != 0:
        stderr = err.decode(errors="replace")
        raise GitImportError(
            _clone_error_message(stderr) if network else f"git {args[0]} falló"
        )
    return out.decode(errors="replace")


async def reload_project_directory(
    project_dir: Path,
    git_url: str,
    before_change: Callable[[], Awaitable[None]] | None = None,
) -> bool:
    """Replace the project's files with the repository's latest commit.

    Local edits and new files are discarded. Returns True when any .py
    file is new or changed, so the caller can send it back to review.
    `before_change` runs once the fetch succeeded, just before files change."""
    await run_git(
        project_dir,
        "fetch",
        "--depth",
        "1",
        "--",
        validate_git_url(git_url),
        "HEAD",
        timeout=GIT_CLONE_TIMEOUT_SECONDS,
        network=True,
    )
    try:
        await run_git(project_dir, "cat-file", "-e", "FETCH_HEAD:main.yaml")
    except GitImportError:
        raise GitImportError(
            "La versión del repositorio ya no es un proyecto chatvoice (falta main.yaml)"
        )

    def snapshot() -> dict[Path, bytes]:
        return {p: p.read_bytes() for p in python_files(project_dir)}

    before = await asyncio.to_thread(snapshot)
    if before_change:
        await before_change()
    await run_git(project_dir, "reset", "--hard", "FETCH_HEAD")
    await run_git(project_dir, "clean", "-fd")
    return await asyncio.to_thread(snapshot) != before


def python_files(project_dir: Path) -> list[Path]:
    """Every .py in the project (outside .git). Plugins run unsandboxed on the
    server, so a git import holding any of these waits for `review-plugins`."""
    return sorted(
        p
        for p in project_dir.rglob("*.py")
        if ".git" not in p.relative_to(project_dir).parts
    )


def review_plugins() -> None:
    """Admin CLI: show each .py of projects in "review", accept or delete it,
    then mark the project ready. Editors can't add or edit .py files through
    the app, so what is accepted here is what runs."""
    from rich import print
    from rich.prompt import Confirm
    from rich.rule import Rule
    from rich.syntax import Syntax
    from sqlalchemy import select

    from ..core.db.database_sync import get_db_ctx, init_db
    from ..models import Project, User

    init_db()
    with get_db_ctx() as db:
        rows = db.execute(
            select(Project, User.username)
            .join(User, User.id == Project.owner_id)
            .where(Project.import_status == "review", Project.is_deleted.is_(False))
        ).all()
        if not rows:
            print("[green]No projects waiting for plugin review.[/]")
            return

        for project, username in rows:
            project_dir = CONVERSATIONS_DIR / username / project.project_name
            print(
                f"\n[bold]Project: {username}/{project.project_name}[/]  ({project.source_url})"
            )
            for path in python_files(project_dir):
                rel = path.relative_to(project_dir)
                print(Rule(str(rel), align="left"))
                code = path.read_text(encoding="utf-8", errors="replace")
                print(Syntax(code, "python", line_numbers=True, word_wrap=True))
                if Confirm.ask(f"Accept [cyan]{rel}[/]?", default=False):
                    print(f"[green]accepted {rel}[/]")
                else:
                    path.unlink()
                    print(f"[red]deleted {rel}[/]")
            project.import_status = "ready"
            db.commit()  # keep finished projects if the admin stops midway
            print(f"[green]Project {username}/{project.project_name} is now ready.[/]")


def create_project_directory(
    username: str,
    project_name: str,
    template_dir: str | Path = APP_ROOT.parent / "conversations" / "hello_world",
    base_path: str | Path = CONVERSATIONS_DIR,
) -> Path:
    """
    Create a project directory at base_path/username/project_name and populate
    it with the contents of template_dir.

    Args:
        username: Owner's username (used as a subdirectory).
        project_name: Project's normalized name (used as a subdirectory).
        template_dir: Path to the template directory to copy files from.
        base_path: Root directory under which user/project folders live.

    Returns:
        Path to the newly created project directory.

    Raises:
        FileNotFoundError: If template_dir doesn't exist.
        FileExistsError: If the target project directory already exists.
    """
    template_dir = Path(template_dir)
    if not template_dir.is_dir():
        raise FileNotFoundError(f"Template directory not found: {template_dir}")

    project_dir = Path(base_path) / username / project_name

    if project_dir.exists():
        raise FileExistsError(f"Project directory already exists: {project_dir}")

    # Create parent dirs (base_path/username) if needed
    project_dir.parent.mkdir(parents=True, exist_ok=True)

    # Copy template contents into the new project directory
    shutil.copytree(template_dir, project_dir)

    return project_dir


def project_directory_exists(
    username: str,
    project_name: str,
    base_path: str | Path = CONVERSATIONS_DIR,
) -> bool:
    """
    Check whether the project directory for a given username/project_name exists.

    Args:
        username: Owner's username.
        project_name: Project's normalized name.
        base_path: Root directory under which user/project folders live.

    Returns:
        True if the directory exists (and is a directory), False otherwise.
    """
    project_dir = Path(base_path) / username / project_name
    return project_dir.is_dir()


def list_project_files(
    username: str,
    project_name: str,
    base_path: str | Path = CONVERSATIONS_DIR,
    allowed_extensions: set[str] | None = None,
) -> list[dict]:
    """
    Return a list of file paths inside the project directory, relative to the
    project directory itself (i.e. without the base_path/username/project_name
    prefix), including files nested in subdirectories.

    Args:
        username: Owner's username.
        project_name: Project's normalized name.
        base_path: Root directory under which user/project folders live.
        allowed_extensions: If provided, only files with these extensions are
            returned (e.g. {".py", ".md", ".txt"}). Matching is case-insensitive.
            If None, all files are returned.

    Returns:
        List of relative file paths as strings (e.g. "src/main.py").

    Raises:
        FileNotFoundError: If the project directory doesn't exist.
    """
    project_dir = Path(base_path) / username / project_name

    if not project_dir.is_dir():
        raise FileNotFoundError(f"Project directory not found: {project_dir}")

    if allowed_extensions is not None:
        allowed_extensions = {
            ext.lower() if ext.startswith(".") else f".{ext.lower()}"
            for ext in allowed_extensions
        }

    files = []

    for f in project_dir.rglob("*"):
        if f.is_file() and (
            allowed_extensions is None or f.suffix.lower() in allowed_extensions
        ):
            # Get the path relative to the project root (e.g., "templates/base.html")
            rel_path = f.relative_to(project_dir)

            # Directory part (e.g. "templates"); "" for the project root
            dir_name = "" if rel_path.parent == Path(".") else str(rel_path.parent)

            files.append(
                {
                    "name": f.name,
                    "size": f.stat().st_size,
                    "dir": dir_name,
                    "rel_path": str(rel_path),  # Crucial: used for the <a> href
                }
            )

    # Root first (main.yaml on top), then the folders a bot is made of, then the rest
    order = {"": 0, "resources": 1, "content": 2}
    files.sort(
        key=lambda f: (
            order.get(f["dir"], 3 if f["dir"].startswith("templates") else 4),
            f["dir"],
            f["name"] != "main.yaml",
            f["name"].lower(),
        )
    )
    return files
