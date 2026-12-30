# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-30
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: SQL-backed agent sessions, machine tokens and open session alerts.

"""Agent sessions kept in the store, with the machines allowed to report them."""

from __future__ import annotations

import hashlib
import secrets
import time
from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import Engine, delete, select

from spero.core.sessions import FINISHED, Machine, Session, Snapshot
from spero.store.db import session_scope
from spero.store.investigations import to_timestamp
from spero.store.models import SessionAlertRow, SessionMachineRow, SessionRow

_FIELDS = (
    "machine",
    "id",
    "tool",
    "state",
    "waiting_for",
    "name",
    "account",
    "context_tokens",
    "context_limit",
    "rss_bytes",
)


def _digest(token: str) -> str:
    # The token is 256 random bits, so a plain hash cannot be reversed by guessing.
    return hashlib.sha256(token.encode()).hexdigest()


def _date(value: float) -> datetime:
    return datetime.fromtimestamp(value, UTC)


def _session(row: SessionRow) -> Session:
    return Session(since=to_timestamp(row.since), **{f: getattr(row, f) for f in _FIELDS})


def _machine(row: SessionMachineRow) -> Machine:
    last = row.last_report_at
    return Machine(
        row.machine, to_timestamp(row.created_at), None if last is None else to_timestamp(last)
    )


class SQLSessionStore:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    # -- machines and their tokens -------------------------------------------------

    def add_machine(self, machine: str) -> str | None:
        """Create the token of a machine and return it. None if it already has one.

        Only its hash is kept, so it cannot be shown again.
        """
        token = f"spero_{secrets.token_urlsafe(32)}"
        with session_scope(self.engine) as db:
            if db.get(SessionMachineRow, machine) is not None:
                return None
            db.add(
                SessionMachineRow(
                    machine=machine, digest=_digest(token), created_at=_date(time.time())
                )
            )
        return token

    def remove_machine(self, machine: str) -> bool:
        """Revoke the token of a machine and forget its sessions. False if unknown."""
        with session_scope(self.engine) as db:
            row = db.get(SessionMachineRow, machine)
            if row is None:
                return False
            db.delete(row)
            db.execute(delete(SessionRow).where(SessionRow.machine == machine))
        return True

    def machines(self) -> list[Machine]:
        with session_scope(self.engine) as db:
            stmt = select(SessionMachineRow).order_by(SessionMachineRow.machine)
            return [_machine(row) for row in db.scalars(stmt)]

    def machine_for(self, token: str) -> str | None:
        with session_scope(self.engine) as db:
            stmt = select(SessionMachineRow.machine).where(
                SessionMachineRow.digest == _digest(token)
            )
            return db.scalars(stmt).first()

    def has_tokens(self) -> bool:
        with session_scope(self.engine) as db:
            return db.scalars(select(SessionMachineRow.machine).limit(1)).first() is not None

    # -- sessions ------------------------------------------------------------------

    def sessions(self, machine: str | None = None) -> list[Session]:
        stmt = select(SessionRow).order_by(SessionRow.machine, SessionRow.since)
        if machine is not None:
            stmt = stmt.where(SessionRow.machine == machine)
        with session_scope(self.engine) as db:
            return [_session(row) for row in db.scalars(stmt)]

    def record(
        self, machine: str, save: Sequence[Session], delete: Sequence[str], at: float
    ) -> bool:
        """Apply a report in one transaction. False if the machine has no token any more."""
        with session_scope(self.engine) as db:
            row = db.get(SessionMachineRow, machine)
            if row is None:
                return False
            row.last_report_at = _date(at)
            for s in save:
                fields = {f: getattr(s, f) for f in _FIELDS}
                db.merge(SessionRow(since=_date(s.since), **fields))
            for id in delete:
                gone = db.get(SessionRow, (machine, id))
                if gone is not None:
                    db.delete(gone)
        return True

    def purge(self, before: float) -> None:
        """Forget the sessions that were over before that time."""
        with session_scope(self.engine) as db:
            db.execute(
                delete(SessionRow).where(
                    SessionRow.state.in_(FINISHED), SessionRow.since < _date(before)
                )
            )

    def snapshot(self) -> Snapshot:
        with session_scope(self.engine) as db:
            return Snapshot(
                [_machine(row) for row in db.scalars(select(SessionMachineRow))],
                [_session(row) for row in db.scalars(select(SessionRow))],
                set(db.scalars(select(SessionAlertRow.key))),
            )

    # -- alerts --------------------------------------------------------------------

    def open_alert(self, key: str, at: float) -> None:
        with session_scope(self.engine) as db:
            db.merge(SessionAlertRow(key=key, opened_at=_date(at)))

    def close_alert(self, key: str) -> None:
        with session_scope(self.engine) as db:
            db.execute(delete(SessionAlertRow).where(SessionAlertRow.key == key))
