# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-29
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: SQL-backed investigations: when each ran, and its report.

"""Investigations kept in the store: when each one ran, and its report."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import Engine, select

from spero.core.investigate import Investigation
from spero.investigators import InvalidReport, Report
from spero.store.db import session_scope
from spero.store.models import InvestigationRow


def to_timestamp(value: datetime) -> float:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)  # SQLite drops the zone
    return value.timestamp()


def _investigation(row: InvestigationRow) -> Investigation:
    report = None
    if row.report:
        try:
            report = Report.parse(row.report)
        except InvalidReport as exc:  # written by another version of Spero
            report = Report.failure(f"the stored report cannot be read: {exc}")
    return Investigation(
        id=row.id,
        target=row.target,
        investigator=row.investigator,
        started_at=to_timestamp(row.started_at),
        finished_at=to_timestamp(row.finished_at) if row.finished_at is not None else None,
        report=report,
    )


class SQLInvestigationStore:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def begin(self, investigation: Investigation) -> None:
        with session_scope(self.engine) as session:
            session.add(
                InvestigationRow(
                    id=investigation.id,
                    target=investigation.target,
                    investigator=investigation.investigator,
                    started_at=datetime.fromtimestamp(investigation.started_at, UTC),
                )
            )

    def finish(self, id: str, report: Report, finished_at: float) -> None:
        with session_scope(self.engine) as session:
            row = session.get(InvestigationRow, id)
            if row is not None:
                row.report = report.model_dump_json()
                row.finished_at = datetime.fromtimestamp(finished_at, UTC)

    def since(self, when: float) -> list[Investigation]:
        stmt = select(InvestigationRow).where(
            InvestigationRow.started_at >= datetime.fromtimestamp(when, UTC)
        )
        with session_scope(self.engine) as session:
            return [_investigation(row) for row in session.scalars(stmt)]

    def recent(self, target: str | None = None, limit: int = 20) -> list[Investigation]:
        stmt = select(InvestigationRow).order_by(InvestigationRow.started_at.desc()).limit(limit)
        if target is not None:
            stmt = stmt.where(InvestigationRow.target == target)
        with session_scope(self.engine) as session:
            return [_investigation(row) for row in session.scalars(stmt)]
