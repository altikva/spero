# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-28
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Open the store that holds supervision state (requested stops, breaker), prove it
#              can be written, or keep that state in memory for the default location.

"""Open the store that holds supervision state, and prove it can be written.

A store that opens and reads but fails at the first write is worse than none: the
restarts it cannot record never trip the crash-loop breaker. So every command
that supervises checks the store when it opens it.

`spero serve` and `spero top` keep requested stops in the store even when they do
not persist events. Nobody asked them for a database, so a read-only working
directory must not stop them from supervising: with the default location they
keep the state in memory, starting from what can still be read.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass

from sqlalchemy import Engine
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError

from spero.config import Settings, settings
from spero.core.breaker import BreakerStore, MemoryBreakerStore
from spero.core.stop import MemoryStopStore, StopStore
from spero.store.breaker import SQLBreakerStore
from spero.store.db import check_writable, error_reason, init_db, make_engine
from spero.store.stop import SQLStopStore

logger = logging.getLogger(__name__)


class StoreUnavailable(Exception):
    """A store that has to be used cannot be opened or written."""


@dataclass(slots=True, frozen=True)
class StateStores:
    """Where requested stops and breaker state live for one process."""

    stops: StopStore
    breakers: BreakerStore
    engine: Engine | None = None  # None: the state is kept in memory


def open_writable_store() -> Engine:
    """The configured store, opened and checked for writing.

    The check leaves nothing in the store. Raises :class:`StoreUnavailable` with
    one line naming the location and the variable that sets it.
    """
    try:
        engine = make_engine(settings.database_url)
        try:
            init_db(engine)
            check_writable(engine, keep=False)
        except SQLAlchemyError:
            engine.dispose()
            raise
    except (SQLAlchemyError, ImportError) as exc:
        raise StoreUnavailable(
            f"cannot write the state store {_location()} ({error_reason(exc)}); make it "
            "writable or set SPERO_DATABASE_URL to a writable location"
        ) from exc
    return engine


def open_state_store(*, required: bool = False) -> StateStores:
    """The stores a supervising command uses, in memory if the default one is unusable.

    A location set on purpose, or ``required``, raises instead: falling back would
    silently ignore what is recorded there.
    """
    try:
        engine = open_writable_store()
    except StoreUnavailable as exc:
        if required or settings.database_url != Settings.model_fields["database_url"].default:
            raise
        logger.warning(
            "%s. State such as requested stops and breaker restarts is kept in memory and "
            "lost on exit, and other spero commands do not see it",
            exc,
        )
        return _memory_copy()
    return StateStores(SQLStopStore(engine), SQLBreakerStore(engine), engine)


def _memory_copy() -> StateStores:
    """Memory stores holding the stops, clean exits and breaker states still readable.

    Without this, the fallback would restart a target stopped on purpose, one that
    exited cleanly, or one whose breaker had tripped.
    """
    stops, breakers = MemoryStopStore(), MemoryBreakerStore()
    url = make_url(settings.database_url)
    if url.drivername.startswith("sqlite") and not os.path.exists(url.database or ""):
        return StateStores(stops, breakers)  # nothing was ever recorded there
    engine = make_engine(settings.database_url)
    try:
        try:
            for target, stop in SQLStopStore(engine).all().items():
                stops.stop(target, stop)
        except SQLAlchemyError as exc:
            logger.warning("no recorded stop could be read (%s)", error_reason(exc))
        try:
            for target, exited_at in SQLStopStore(engine).clean_exits().items():
                stops.record_clean_exit(target, exited_at)
        except SQLAlchemyError as exc:
            logger.warning("no recorded clean exit could be read (%s)", error_reason(exc))
        try:
            for target, state in SQLBreakerStore(engine).all().items():
                breakers.save(target, state)
        except SQLAlchemyError as exc:
            logger.warning("no recorded breaker state could be read (%s)", error_reason(exc))
    finally:
        engine.dispose()
    return StateStores(stops, breakers)


def _location() -> str:
    """The configured store URL, without any password."""
    try:
        url = make_url(settings.database_url)
    except ArgumentError:
        return "(unparseable URL)"
    return url.set(query={}).render_as_string(hide_password=True)
