# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-03
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Engine and session helpers: make_engine, init_db, session_scope,
#              check_writable.

"""Engine and session helpers: make_engine, init_db, session_scope, check_writable."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine, create_engine, select
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from spero.store.models import Base, BreakerRow, Event

# Key of the row written to prove the store can be written. It never stays there.
_WRITE_CHECK = "__spero_write_check__"


def make_engine(url: str = "sqlite:///spero.db", *, echo: bool = False) -> Engine:
    return create_engine(url, echo=echo, future=True)


def init_db(engine: Engine) -> None:
    Base.metadata.create_all(engine)


def check_writable(engine: Engine, *, keep: bool = True) -> None:
    """Raise if the store cannot be written. No row is left behind.

    A row has to be inserted: taking SQLite's write lock is not enough, it succeeds
    on a read-only file and in a read-only directory. With ``keep=False`` the
    insert is rolled back and the store is not touched at all; with ``keep=True``
    the transaction commits (insert, then delete), so a full disk shows too.
    """
    with session_scope(engine) as session:
        row = BreakerRow(target=_WRITE_CHECK)
        session.add(row)
        session.flush()
        if keep:
            session.delete(row)
        else:
            session.rollback()


def error_reason(exc: BaseException) -> str:
    """One line on why a store call failed, without the statement or its values."""
    original = getattr(exc, "orig", None)
    if original is None and isinstance(exc, SQLAlchemyError):
        return type(exc).__name__  # the message may quote the URL and its password
    return " ".join(str(original or exc).split()) or type(exc).__name__


def recent_events(engine: Engine, *, target: str | None = None, limit: int = 200) -> list[Event]:
    """Most recent events (optionally for one target), newest first."""
    stmt = select(Event).order_by(Event.created_at.desc()).limit(limit)
    if target is not None:
        stmt = stmt.where(Event.target == target)
    with session_scope(engine) as session:
        return list(session.scalars(stmt).all())


@contextmanager
def session_scope(engine: Engine) -> Iterator[Session]:
    """Transactional session: commit on success, roll back on error, always close."""
    factory = sessionmaker(engine, expire_on_commit=False)
    session = factory()
    broken = False
    try:
        yield session
        session.commit()
    except Exception as exc:
        session.rollback()
        broken = isinstance(exc, OperationalError)
        raise
    finally:
        session.close()
        if broken:
            # A connection opened while the file was read-only stays read-only, so
            # drop the pool: the next call sees the store as it is then.
            engine.dispose()
