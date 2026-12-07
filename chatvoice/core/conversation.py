import os
from pathlib import Path

import yaml
from sqlalchemy import select

from ..models import KB
from .config import get_settings
from .db.database_sync import get_db_ctx
from .logger import get_logger

log = get_logger(__name__)


def kb_key(project_pathname: str | Path) -> str:
    """KB row key: the project path relative to the conversations dir, so
    memory survives moving the install (or running it in Docker)."""
    path = Path(project_pathname).resolve()
    try:
        return path.relative_to(get_settings().resolved_conversation_dir()).as_posix()
    except ValueError:
        return str(path)  # project outside the conversations dir (console use)


def _inside(root: str, rel: str) -> str:
    """root/rel, refusing paths that leave root: a bot can't read another
    project's files (or the server's)."""
    root = os.path.realpath(root)
    path = os.path.realpath(os.path.join(root, rel))
    if os.path.commonpath([root, path]) != root:
        raise ValueError(f"{rel} is outside {root}")
    return path


def script_errors(definition: dict) -> list[str]:
    """Problems in the script, cleanup and strategies lines of a parsed
    conversation YAML: lines that don't parse, or name an unknown command."""
    from .commands import COMMANDS  # commands imports this module
    from .parser import parse_line, parse_structured_command

    sections = {
        "script": definition.get("script") or [],
        "cleanup": definition.get("cleanup") or [],
    }
    sections.update(
        {
            f"strategies.{k}": v or []
            for k, v in (definition.get("strategies") or {}).items()
        }
    )
    errors = []
    for section, lines in sections.items():
        for i, line in enumerate(lines, 1):
            try:
                chain = (
                    parse_structured_command(line)
                    if isinstance(line, dict)
                    else parse_line(str(line))
                )
                for c in chain.commands:
                    if not c.name.startswith(".") and c.name not in COMMANDS:
                        raise ValueError(f"comando desconocido {c.name!r}")
            except ValueError as e:
                errors.append(f"{section}, línea {i} ({line!r}): {e}")
    return errors


class Conversation:
    def __init__(
        self,
        project_pathname: str,
        user_id: int,
        filename: str = "main.yaml",
        settings: dict = {},
        slots: dict = {},
    ):
        self.project_pathname = project_pathname
        self.stacks_: list[list] = []
        self.commands: list = []
        self.cleanup: list = []
        self.strategies: dict = {}
        self.templates: dict = {}
        self.prompts: dict = {}
        self._restricted_locals: dict = {}
        self.conversations: dict = {}
        self.slots: dict = {}
        self.return_: dict = {}
        self.user_id = user_id
        self.kb_key = kb_key(project_pathname)
        self.name = os.path.splitext(filename)[-2]
        self._load_conversation(project_pathname, filename, settings, slots)

    def _load_conversation(
        self,
        project_pathname: str,
        filename: str = "main.yaml",
        settings_: dict = {},
        slots_: dict = {},
    ):
        log.info(f"Starting loading conversation from: {project_pathname}")
        filename = _inside(project_pathname, filename)
        with open(filename, "r", encoding="utf-8") as stream:
            try:
                definition = yaml.safe_load(stream)
            except yaml.YAMLError as exc:
                raise ValueError(f"Invalid YAML in {filename}: {exc}") from exc

        settings = definition.get("settings", {})
        settings.update(settings_)
        self.load_settings(settings)

        slots = definition.get("slots", {})
        slots.update(slots_)
        # The merged settings (defaults < main.yaml < caller), so templates can
        # read e.g. `_settings['_name_system']` on every transport.
        slots.update({"_settings": self.settings})
        self.load_slots(slots, filename.endswith("main.yaml"))

        self.commands = list(definition.get("script", {}))
        # Runs once, in the background, after the session ends (see
        # Interpreter.run_cleanup / ChatSession._run) -- not part of the
        # normal script flow.
        self.cleanup = list(definition.get("cleanup", {}))
        self.load_strategies(definition.get("strategies", {}))
        self.load_templates(definition.get("templates", {}))
        self.load_prompts(definition.get("prompts", {}))

        self.plugins = self.load_plugins(definition.get("plugins", {}))

        self.load_conversations(
            definition.get("conversations", {}), settings=self.settings
        )
        self.check_script(filename)

        log.info(f"Finishing loading conversation from: {filename}")

    def check_script(self, filename: str) -> None:
        """Parse every line now, so a typo fails when the bot loads with its
        location, not mid-chat when a participant reaches it."""
        errors = script_errors(
            {
                "script": self.commands,
                "cleanup": self.cleanup,
                "strategies": self.strategies,
            }
        )
        if errors:
            raise ValueError(
                f"Errors in {os.path.basename(filename)}:\n" + "\n".join(errors)
            )

    def load_templates(self, templates={}, path="resources"):
        for template in templates:
            template = _inside(self.project_pathname, os.path.join(path, template))
            log.info(f"Starting loading templates from: {template}")
            with open(template, "r", encoding="utf-8") as stream:
                try:
                    template_ = yaml.safe_load(stream)
                    for k in template_.keys():
                        if k in self.templates:
                            log.error(f"Template {k} already defined")
                    self.templates.update(template_)
                except yaml.YAMLError as exc:
                    raise ValueError(f"Invalid YAML in {template}: {exc}") from exc

    def load_prompts(self, prompts={}, path="resources"):
        for prompts_ in prompts:
            prompts_ = _inside(self.project_pathname, os.path.join(path, prompts_))
            with open(prompts_, "r", encoding="utf-8") as stream:
                try:
                    prompts_ = yaml.safe_load(stream)
                    for k in prompts_.keys():
                        if k in self.prompts:
                            log.error(f"Prompt {k} already defined")
                    self.prompts.update(prompts_)
                except yaml.YAMLError as exc:
                    raise ValueError(f"Invalid YAML in {prompts_}: {exc}") from exc

    def load_plugins(self, plugins_: dict):
        # NOT a sandbox: limited __builtins__ is trivially escapable. Plugins
        # are trusted server code: git-imported .py files wait for `review-plugins`.
        safe_builtins = {
            "print": print,
            "len": len,
            "range": range,
            "int": int,
            "dict": dict,
            "str": str,
            "list": list,
        }

        restricted_globals = {"__builtins__": safe_builtins}
        restricted_locals = self._restricted_locals
        plugins_dir = os.path.join(self.project_pathname, "plugins")
        for filename in plugins_:
            # Else "../../other/project/plugins/x.py" loads unreviewed code.
            plugin_path = _inside(plugins_dir, filename)
            # Only .py waits for review: editors can write plugins/x.txt.
            if not plugin_path.endswith(".py"):
                raise ValueError(f"Plugins must be .py files: {filename}")
            with open(plugin_path, "r") as f:
                code = f.read()
            compiled_code = compile(code, plugin_path, "exec")
            exec(compiled_code, restricted_globals, restricted_locals)

    def load_slots(self, slots_: dict, main: bool = True):
        if main:
            with get_db_ctx() as db:
                result = db.execute(
                    select(KB).filter_by(
                        user_id=self.user_id,
                        project_path=self.kb_key,
                        is_deleted=False,
                    )
                )
                kb = result.scalar_one_or_none()
                if kb:
                    self.slots = dict(kb.payload)
                else:
                    self.slots = dict()
        self.slots.update(slots_)

    def load_strategies(self, strategies_: dict):
        self.strategies = {}
        self.strategies.update(strategies_)

    def load_conversations(self, conversations_: dict, settings: dict = {}):
        self.conversations = {}
        for filename in conversations_:
            basename = os.path.splitext(os.path.basename(filename))[0]
            if basename not in self.conversations:
                log.info(f"Loading conversation '{filename}'")
                self.conversations[basename] = {
                    "project_pathname": self.project_pathname,
                    "filename": filename,
                    "user_id": self.user_id,
                }
            else:
                log.info(
                    f"Conversation '{filename}' already in {self.basename}, it will be ignored"
                )

    def load_settings(self, settings_: dict):
        self.settings = {"_name_user": "USER", "_name_system": "Bot"}
        self.settings.update(settings_)
