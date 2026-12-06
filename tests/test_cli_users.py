import csv

import pytest
from sqlalchemy import select

from chatvoice.core.db.database_sync import get_db_ctx
from chatvoice.core.security import verify_password
from chatvoice.models import User
from chatvoice.schemas.user import UserCreate, UserRole
from chatvoice.utils.user import _add_user, create_batch_users


def _users(prefix):
    with get_db_ctx() as session:
        return {
            u.username: u.hashed_password
            for u in session.execute(
                select(User).where(User.username.startswith(prefix))
            ).scalars()
        }


def test_batch_users_creates_then_skips(tmp_path):
    out = tmp_path / "creds.csv"
    assert create_batch_users("tbatch", 3, out)[:2] == (3, 0)

    hashes = _users("tbatch")
    with out.open() as fh:
        rows = list(csv.DictReader(fh))
    assert [r["username"] for r in rows] == ["tbatch1", "tbatch2", "tbatch3"]
    for r in rows:
        assert verify_password(r["password"], hashes[r["username"]])

    assert create_batch_users("tbatch", 3, tmp_path / "again.csv")[:2] == (0, 3)


def test_batch_users_unwritable_output_creates_nobody(tmp_path):
    with pytest.raises(OSError):
        create_batch_users("tnowrite", 2, tmp_path)  # a directory, not a file
    assert _users("tnowrite") == {}


def test_add_user_rejects_taken_username():
    def make(email):
        return UserCreate(
            name="Dup", username="tdup", email=email, password="Str1ngst!"
        )

    with get_db_ctx() as session:
        assert _add_user(session, make("a@example.com"), UserRole.admin) is not None
    with get_db_ctx() as session:
        assert _add_user(session, make("b@example.com"), UserRole.user) is None
    with get_db_ctx() as session:
        user = session.execute(select(User).filter_by(username="tdup")).scalar_one()
        assert user.role == UserRole.admin and user.is_verified
