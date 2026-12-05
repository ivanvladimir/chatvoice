import queue
import threading
import time
from typing import Optional

from ..core.interpreter import Interpreter, InterpreterStop
from ..core.logger import get_logger

log = get_logger(__name__)

# Sentinel to unblock the queue when stopping
_STOP_SENTINEL = object()

# A chat waiting this long for the participant ends: otherwise a tab closed
# before the WebSocket connected keeps its thread until the server restarts.
IDLE_TIMEOUT_SECONDS = 60 * 60


class ChatSession:
    def __init__(
        self,
        user_id: str,
        session_id: str,
        interpreter: "Interpreter",
    ):
        self.user_id = user_id
        self.session_id = session_id
        self.interpreter_name = interpreter.name
        self.interpreter = interpreter
        # Debug output (info slots, tags) is only sent to authors/staff.
        self.can_debug = False

        self._inbox: queue.Queue = queue.Queue()
        self._outbox: queue.Queue = queue.Queue()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self):
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            args=(self.interpreter,),
            daemon=True,
            name=f"session-{self.user_id}-{self.session_id[:8]}",
        )
        self._thread.start()

    def stop(self):
        """Signal the interpreter thread to stop."""
        self._stop_event.set()
        # Unblock _recv_from_user if it's waiting
        try:
            self._inbox.put_nowait(_STOP_SENTINEL)
        except queue.Full:
            pass

    def wait(self, timeout: float = 2.0) -> bool:
        """Wait for the thread to finish. Returns True if finished."""
        if self._thread:
            self._thread.join(timeout=timeout)
            return not self._thread.is_alive()
        return True

    # --- Public API (called from WebSocket handler) ---

    def send(self, message: str):
        self._inbox.put(message)

    def recv(self) -> Optional[dict]:
        return self._outbox.get()

    # --- Private API (called from script thread) ---

    def _send_to_user(self, message: dict):
        if not self._stop_event.is_set():
            self._outbox.put(message)

    def _recv_from_user(self) -> str:
        """Blocks until user replies, stop is signaled, or the chat goes idle."""
        deadline = time.monotonic() + IDLE_TIMEOUT_SECONDS
        while not self._stop_event.is_set():
            if time.monotonic() > deadline:
                raise InterpreterStop(Exception("Session idle"))
            try:
                msg = self._inbox.get(timeout=0.5)
                if msg is _STOP_SENTINEL:
                    raise InterpreterStop(Exception("Session stopped"))
                return msg
            except queue.Empty:
                continue
        raise InterpreterStop(Exception("Session stopped"))

    def _run(self, interpreter: "Interpreter"):
        try:
            gen = interpreter.run(self._recv_from_user)
            for message in gen:
                if self._stop_event.is_set():
                    break
                self._send_to_user(message)

        except InterpreterStop:
            log.info(f"Session {self.session_id} stopped")
        except Exception:
            log.exception(f"Error in session {self.session_id}")
            # Details stay in the log: the participant gets no paths or tracebacks.
            self._send_to_user({"cmd": "error", "args": ["Error interno del bot"]})
        finally:
            interpreter.conversation_store.close(interpreter.conversation_log_id)
            # Signal to WebSocket handler that we're done
            self._outbox.put(None)

            # Run the conversation's `cleanup` script (if any) in its own
            # background thread, decoupled from this session's lifecycle --
            # a slow LLM analysis shouldn't delay the WS handler noticing
            # we're done, and it must keep running even after this thread exits.
            threading.Thread(
                target=interpreter.run_cleanup,
                daemon=True,
                name=f"cleanup-{self.session_id[:8]}",
            ).start()
