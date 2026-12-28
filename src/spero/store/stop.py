# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-05
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: SQL-backed requested stops, so a stopped target stays stopped across restarts.

"""SQL-backed requested stops, so a stopped target stays stopped across restarts.

One row per stopped target in ``target_stop``, and one per cleanly exited owned
process in ``clean_exit``. ``spero stop`` / ``spero start`` and
the daemon share it, and the engine reads it before every check, so a stop issued
from another process takes effect at the target's next check.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import Engine, delete, select

from spero.core.stop import StopState
from spero.store.db import session_scope
from spero.store.models import CleanExitRow, StopRow


def _timestamp(value: datetime) -> float:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)  # SQLite drops the zone
    return value.timestamp()


def _state(row: StopRow) -> StopState:
    return StopState(stopped_at=_timestamp(row.stopped_at), reason=row.reason)


class SQLStopStore:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def get(self, target: str) -> StopState | None:
        with session_scope(self.engine) as session:
            row = session.get(StopRow, target)
            return _state(row) if row is not None else None

    def stop(self, target: str, state: StopState) -> bool:
        with session_scope(self.engine) as session:
            if session.get(StopRow, target) is not None:
                return False
            session.add(
                StopRow(
                    target=target,
                    stopped_at=datetime.fromtimestamp(state.stopped_at, UTC),
                    reason=state.reason,
                )
            )
            return True

    def start(self, target: str) -> bool:
        with session_scope(self.engine) as session:
            stopped = session.execute(delete(StopRow).where(StopRow.target == target))
            exited = session.execute(delete(CleanExitRow).where(CleanExitRow.target == target))
            return bool(getattr(stopped, "rowcount", 0) or getattr(exited, "rowcount", 0))

    def clean_exits(self) -> dict[str, float]:
        """Every cleanly exited target, with when it exited."""
        with session_scope(self.engine) as session:
            return {
                row.target: _timestamp(row.exited_at)
                for row in session.scalars(select(CleanExitRow))
            }

    def record_clean_exit(self, target: str, exited_at: float) -> None:
        with session_scope(self.engine) as session:
            session.merge(
                CleanExitRow(target=target, exited_at=datetime.fromtimestamp(exited_at, UTC))
            )

    def clean_exit(self, target: str) -> float | None:
        with session_scope(self.engine) as session:
            row = session.get(CleanExitRow, target)
            return _timestamp(row.exited_at) if row is not None else None

    def all(self) -> dict[str, StopState]:
        with session_scope(self.engine) as session:
            return {row.target: _state(row) for row in session.scalars(select(StopRow))}
