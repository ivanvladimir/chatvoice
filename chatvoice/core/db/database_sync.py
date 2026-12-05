from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import create_engine, event, inspect
from sqlalchemy.orm import sessionmaker

from ...models import *
from ..config import settings
from ..db import Base, sqlite_pragmas
from ..logger import get_logger

log = get_logger(__name__)

DATABASE_URL = f"{settings.SQLITE_SYNC_PREFIX}{settings.SQLITE_URI}"

engine = create_engine(DATABASE_URL, echo=False, future=True)
event.listen(engine, "connect", sqlite_pragmas)

local_session = sessionmaker(engine)


@contextmanager
def get_db_ctx():
    db = local_session()
    try:
        yield db
        db.commit()  # commit if no exceptions
    except Exception:
        db.rollback()  # rollback on error
        raise
    finally:
        db.close()  # always close the session


ALEMBIC_INI = Path(__file__).resolve().parents[3] / "alembic.ini"


def create_schema(connection, only_if_empty: bool = False) -> None:
    """Create missing tables; on an *empty* database also stamp the newest
    migration. The oldest migrations were generated against an existing DB
    and can't build one from nothing, so a fresh DB must start at head.

    `only_if_empty` is for alembic: on an older DB, tables created here would
    clash with the migrations that create them."""
    from alembic.config import Config
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory

    from . import token_blacklist  # noqa: F401  (not in chatvoice.models)

    tables = set(inspect(connection).get_table_names())
    empty = not tables - {"alembic_version"}
    if only_if_empty and not empty:
        return
    Base.metadata.create_all(connection)
    context = MigrationContext.configure(connection)
    if empty:
        script = ScriptDirectory.from_config(Config(str(ALEMBIC_INI)))
        context.stamp(script, "head")
    elif context.get_current_revision() is None:
        log.warning(
            "Database has tables but no migration version: run "
            "`alembic stamp <revision matching its schema>` then "
            "`alembic upgrade head`."
        )


def init_db():
    with engine.begin() as connection:
        create_schema(connection)
