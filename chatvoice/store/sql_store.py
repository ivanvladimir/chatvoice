import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import case, func
from sqlalchemy.dialects.sqlite import insert

from ..core.db.database_sync import get_db_ctx
from ..models import KB


class SqlAlchemyMemoryStore:
    def remember(self, user_id: int, project_path: str, variable: str, value: Any):
        """Set one key of the user's memory for a project in a single SQL
        statement, so two sessions writing at once can't drop each other's keys."""
        if '"' in variable:
            raise ValueError(f"Memory name can't contain a double quote: {variable!r}")
        path = f'$."{variable}"'
        value_json = func.json(json.dumps(value))
        now = datetime.now(UTC)

        stmt = insert(KB).values(
            user_id=user_id,
            project_path=project_path,
            payload=func.json_object(variable, value_json),
            created_at=now,
            is_deleted=False,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[KB.user_id, KB.project_path],
            set_={
                # A soft-deleted memory starts over instead of reviving old keys.
                "payload": case(
                    (KB.is_deleted, func.json_object(variable, value_json)),
                    else_=func.json_set(
                        func.coalesce(KB.payload, "{}"), path, value_json
                    ),
                ),
                "is_deleted": False,
                "deleted_at": None,
                "updated_at": now,
            },
        )
        with get_db_ctx() as db:
            db.execute(stmt)
