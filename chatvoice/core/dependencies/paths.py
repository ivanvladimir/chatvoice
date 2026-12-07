import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import jinja2
from fastapi.templating import Jinja2Templates
from jinja2.sandbox import SandboxedEnvironment

from ..config import get_settings

settings = get_settings()


def _sandboxed_templates(
    directory: str | Path | list[str | Path],
) -> Jinja2Templates:
    """Build a Jinja2Templates backed by a SandboxedEnvironment.

    Project directories (templates_front/templates_api) are writable by
    editor-role users via the project file editor. The sandbox keeps their
    Jinja from running code on the *server*.

    In the *browser* editors are trusted: their HTML runs as whoever opens the
    bot (Alpine/htmx evaluate attributes like x-init/hx-on, so a CSP header
    can't stop it) and can read the login token in localStorage. Only give the
    editor role to people you'd trust with visitors' accounts.
    """
    env = SandboxedEnvironment(
        loader=jinja2.FileSystemLoader(directory),
        autoescape=jinja2.select_autoescape(),
    )
    return Jinja2Templates(env=env)


@dataclass(frozen=True)
class RuntimeContext:
    root: Path
    content_dir: Path
    templates_front: Jinja2Templates
    templates_api: Jinja2Templates
    default: bool
    # `[chat]` in the project's config.toml: chat-page switches such as
    # typing_animation, emoji_picker, presence, room_name, notice.
    chat: dict = field(default_factory=dict)


default_runtime_context = RuntimeContext(
    root=settings.resolved_conversation_dir(),
    content_dir=settings.CONTENT_DIR_PATH,
    templates_front=_sandboxed_templates(
        [settings.TEMPLATES_FRONT_PATH, settings.TEMPLATES_API_PATH]
    ),
    templates_api=_sandboxed_templates(settings.TEMPLATES_API_PATH),
    default=True,
)


# @lru_cache(maxsize=None)
def _build_jinja(username: str | None, project_name: str | None) -> RuntimeContext:
    if not project_name:
        return default_runtime_context
    root = Path(settings.resolved_conversation_dir()).resolve()
    raw = root / username / project_name if username else root / project_name
    directory = raw.resolve()
    if directory == root or not directory.is_relative_to(root):
        return default_runtime_context

    config_path = directory / "config.toml"
    if config_path.exists():
        try:
            with open(config_path, "rb") as f:  # must open in binary mode
                data = tomllib.load(f)
        except tomllib.TOMLDecodeError:
            return default_runtime_context
        dirs = {
            key: directory / data.get(key, default)
            for key, default in (
                ("content_dir", settings.CONTENT_DIR_PATH),
                ("templates_front", settings.TEMPLATES_FRONT_PATH),
                ("templates_api", settings.TEMPLATES_API_PATH),
            )
        }
        # A project's own paths must stay inside it: else content_dir = "/"
        # serves any .md on the server, or another project's pages.
        if any(
            key in data and not dirs[key].resolve().is_relative_to(directory.resolve())
            for key in dirs
        ):
            return default_runtime_context
        return RuntimeContext(
            root=directory,
            content_dir=dirs["content_dir"],
            # Project templates first, core as fallback: a project overrides only
            # the files (or blocks) it customizes instead of copying everything.
            templates_front=_sandboxed_templates(
                [
                    dirs["templates_front"],
                    settings.TEMPLATES_FRONT_PATH,
                    settings.TEMPLATES_API_PATH,
                ]
            ),
            templates_api=_sandboxed_templates(
                [dirs["templates_api"], settings.TEMPLATES_API_PATH]
            ),
            default=False,
            chat=data.get("chat", {}),
        )
    else:
        return default_runtime_context


def get_project_context(username: str = None, script: str = None) -> RuntimeContext:
    return _build_jinja(username, project_name=script)


def get_default_context() -> RuntimeContext:
    return default_runtime_context
