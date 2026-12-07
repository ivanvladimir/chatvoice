from typing import Optional

from ..core.db.database_sync import init_db
from ..core.interpreter import Interpreter
from ..core.logger import get_logger
from ..sessions.manager import SessionManager
from ..sessions.session import ChatSession

log = get_logger(__name__)


class WS:
    def __init__(self):
        """Initialize the WebSocket transport layer."""
        init_db()
        self.session_manager = SessionManager()
        log.info("WS transport initialized")

    def create_session_replacing(
        self,
        user_id: int | str,
        script_name: str,
        interpreter: "Interpreter",
        session_id: Optional[str] = None,
    ) -> ChatSession:
        """
        Create and start a new chat session, atomically replacing any existing
        session(s) for this (user_id, script_name). See
        SessionManager.create_replacing for why this must be atomic rather
        than a separate cleanup-then-create call.
        """
        session = self.session_manager.create_replacing(
            user_id, script_name, interpreter, session_id
        )
        log.info(f"Created session {session.session_id} for user {user_id}")
        return session

    def get_session(self, session_id: str) -> Optional[ChatSession]:
        """Get a session by ID. Returns None if not found or dead."""
        if not session_id:
            return None

        session = self.session_manager.get(session_id)

        # A fast-finishing script (e.g. say-only) can exit before the browser
        # connects, leaving unread messages in _outbox; only drop once drained.
        if session and not session._thread.is_alive() and session._outbox.empty():
            log.warning(f"Session {session_id} found but thread is dead, cleaning up")
            self.remove_session(session_id)
            return None

        return session

    def remove_session(self, session_id: str) -> bool:
        """Stop and remove a session. Returns True if it existed."""
        return self.session_manager.remove(session_id)

    def shutdown(self):
        """Stop all active sessions. Call on app shutdown."""
        log.info("Shutting down WS transport...")
        self.session_manager.shutdown()
        log.info("WS transport shut down")

    def active_count(self) -> int:
        """Return number of active sessions."""
        return self.session_manager.active_count()
