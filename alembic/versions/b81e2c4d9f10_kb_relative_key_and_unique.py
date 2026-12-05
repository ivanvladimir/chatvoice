"""kb: project_path relative to conversations dir, one row per user+project

Revision ID: b81e2c4d9f10
Revises: 5c4216b73e26
Create Date: 2026-12-05 12:00:00.000000

"""

import json
from pathlib import Path
from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op
from chatvoice.core.config import settings

# revision identifiers, used by Alembic.
revision: str = "b81e2c4d9f10"
down_revision: Union[str, Sequence[str], None] = "5c4216b73e26"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _relative_key(project_path: str) -> str:
    # Same rule as chatvoice.core.conversation.kb_key, frozen here.
    path = Path(project_path).resolve()
    try:
        return path.relative_to(settings.resolved_conversation_dir()).as_posix()
    except ValueError:
        return str(path)


def upgrade() -> None:
    """Rekey rows, merge duplicates (newer keys win), then add the constraint."""
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT id, user_id, project_path, payload, is_deleted FROM kb ORDER BY id"
        )
    ).fetchall()

    keep: dict[tuple, list] = {}  # group -> [row_id, payload, is_deleted]
    drop: list[int] = []
    for row_id, user_id, project_path, payload, is_deleted in rows:
        if isinstance(payload, str):
            payload = json.loads(payload)
        group = (user_id, _relative_key(project_path))
        if group not in keep:
            keep[group] = [
                row_id,
                {} if is_deleted else dict(payload or {}),
                is_deleted,
            ]
            continue
        drop.append(row_id)
        if not is_deleted:
            keep[group][1].update(payload or {})
            keep[group][2] = False

    if drop:
        bind.execute(
            sa.text("DELETE FROM kb WHERE id IN :ids").bindparams(
                sa.bindparam("ids", expanding=True)
            ),
            {"ids": drop},
        )
    for (user_id, key), (row_id, payload, is_deleted) in keep.items():
        bind.execute(
            sa.text(
                "UPDATE kb SET project_path = :key, payload = :payload,"
                " is_deleted = :deleted WHERE id = :id"
            ),
            {
                "key": key,
                "payload": json.dumps(payload),
                "deleted": bool(is_deleted),
                "id": row_id,
            },
        )

    with op.batch_alter_table("kb") as batch_op:
        batch_op.alter_column(
            "project_path", existing_type=sa.String(64), type_=sa.String(255)
        )
        batch_op.create_unique_constraint(
            "uq_kb_user_project", ["user_id", "project_path"]
        )


def downgrade() -> None:
    """Drop the constraint; keys stay relative (old code would not find them)."""
    with op.batch_alter_table("kb") as batch_op:
        batch_op.drop_constraint("uq_kb_user_project", type_="unique")
        batch_op.alter_column(
            "project_path", existing_type=sa.String(255), type_=sa.String(64)
        )
