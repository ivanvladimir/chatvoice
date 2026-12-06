from typing import TYPE_CHECKING

import bcrypt
from rich.console import Console as PConsole
from rich.markdown import Markdown
from rich.prompt import Prompt
from sqlalchemy import select

from ..core.db.database_sync import get_db_ctx, init_db
from ..core.logger import get_logger
from ..models import User
from ..schemas.user import UserRead
from ..sessions.manager import SessionManager

if TYPE_CHECKING:
    from ..core.interpreter import Interpreter

log = get_logger(__name__)


class Console:
    def __init__(self):
        """Initializating the console"""
        init_db()
        self.session_manager = SessionManager()
        self.console = PConsole(record=True)
        log.info("Starting console chat")

    def authenticate_user(self) -> UserRead | None:
        """Managing authentification"""
        username_or_email = Prompt.ask("Enter your username or email")
        password = Prompt.ask("Enter your password", password=True)

        with get_db_ctx() as db:
            if "@" in username_or_email:
                query = select(User).filter_by(
                    email=username_or_email, is_deleted=False, is_verified=True
                )
            else:
                query = select(User).filter_by(
                    username=username_or_email, is_deleted=False, is_verified=True
                )
            result = db.execute(query)
            db_user = result.scalar_one_or_none()

            if not db_user:
                log.error(
                    "Username or email not found", username_or_email=username_or_email
                )
                return None

            if not bcrypt.checkpw(password.encode(), db_user.hashed_password.encode()):
                log.error(
                    "Authentication failed for user",
                    username_or_email=username_or_email,
                )
                return None
            user_read = UserRead.model_validate(db_user)
            db.expunge(db_user)
        return user_read

    def run(self, user_id: int, interpreter: "Interpreter"):
        """Run the script"""
        session = self.session_manager.create(user_id, interpreter)
        self.console.print("\n====== Starting conversation =====")
        while True:
            m = session.recv()
            if m is None:
                break
            if m["cmd"] == "say" and len(m["args"]) > 0:
                for msg in m["args"]:
                    self.console.print(
                        f"[blue]{interpreter.settings['_name_system']}[/]:", end=" "
                    )
                    self.console.print(Markdown(msg))
                    self.console.file.flush()
            elif m["cmd"] == "listen":
                try:
                    text = self.console.input(
                        f"[red]{interpreter.settings['_name_user']}[/]: "
                    )
                except (EOFError, KeyboardInterrupt):
                    break
                session.send(text)
                self.console.print()
                self.console.file.flush()
            elif m["cmd"] == "info" and len(m["args"]) > 0:
                self.console.print("[yellow]INFO: [/]")
                for label, info in m["args"]:
                    self.console.print(f"[cyan]  {label: <10}: {info}[/]")
                self.console.print()
                self.console.file.flush()
            elif m["cmd"] == "tag" and len(m["args"]) > 0:
                line = f"-- TAG: {m['args'][0]} "
                self.console.print(f"[yellow]{line:-<50} [/]")
                for text in m["args"][1:]:
                    self.console.print(f"[cyan]   {text}[/]")
                self.console.print()
                self.console.file.flush()

        self.session_manager.shutdown()
        self.console.print("\n====== Conversation finished =====")
