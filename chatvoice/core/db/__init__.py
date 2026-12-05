from sqlalchemy.orm import DeclarativeBase, MappedAsDataclass


class Base(MappedAsDataclass, DeclarativeBase):
    pass


def sqlite_pragmas(dbapi_connection, _record) -> None:
    """Many chats write turns at once, each from its own thread. WAL lets
    readers run while one writer writes, and the long busy timeout makes a
    writer wait for the lock instead of failing with "database is locked"."""
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA busy_timeout=30000")
    cursor.execute("PRAGMA synchronous=NORMAL")  # safe with WAL, much faster
    cursor.close()
