from datetime import UTC, datetime
from typing import Any

from sqlalchemy import insert, select
from sqlalchemy.exc import IntegrityError

from ..core.db.database_sync import get_db_ctx
from ..models import KB


class SqlAlchemyMemoryStore:
    def remember(self, user_id: int, project_path: str, variable: str, value: Any):
        try:
            self._remember(user_id, project_path, variable, value)
        except IntegrityError:
            # Another thread inserted this user's first row meanwhile
            # (uq_kb_user_project): it exists now, so this pass updates it.
            self._remember(user_id, project_path, variable, value)

    def _remember(self, user_id: int, project_path: str, variable: str, value: Any):
        # shortcut: read-modify-write of the whole payload; two sessions of the
        # same user+project writing at once can drop one key. Fine while one
        # session per user+script runs; use a per-key table if that changes.
        with get_db_ctx() as db:
            kb = db.execute(
                select(KB).filter_by(user_id=user_id, project_path=project_path)
            ).scalar_one_or_none()

            if kb is None:
                # Core insert, not KB(...): the dataclass sets `user=None`,
                # which would null user_id on flush.
                db.execute(
                    insert(KB).values(
                        user_id=user_id,
                        project_path=project_path,
                        payload={variable: value},
                        created_at=datetime.now(UTC),
                    )
                )
            else:
                # A soft-deleted memory starts over instead of reviving old keys.
                payload = {} if kb.is_deleted else dict(kb.payload or {})
                payload[variable] = value
                kb.payload = payload
                kb.is_deleted = False
                kb.deleted_at = None
                kb.updated_at = datetime.now(UTC)
