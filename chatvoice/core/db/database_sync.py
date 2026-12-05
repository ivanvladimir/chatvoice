from contextlib import contextmanager

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from ...models import *
from ..config import settings
from ..db import Base

DATABASE_URL = f"{settings.SQLITE_SYNC_PREFIX}{settings.SQLITE_URI}"

engine = create_engine(DATABASE_URL, echo=False, future=True)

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


def init_db():
    Base.metadata.create_all(bind=engine)
