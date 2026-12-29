# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-03
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: SQLAlchemy 2.0 models.

"""SQLAlchemy 2.0 models.

Alerts, changes and operations are one thing: an append-only record of what
happened on which host. Spero keeps a small `Node` registry and a single typed
`Event` audit trail.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import DateTime, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class Node(Base):
    __tablename__ = "nodes"

    id: Mapped[int] = mapped_column(primary_key=True)
    hostname: Mapped[str] = mapped_column(String(255), unique=True)
    provider: Mapped[str] = mapped_column(String(64), default="local")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Event(Base):
    __tablename__ = "events"

    id: Mapped[int] = mapped_column(primary_key=True)
    node: Mapped[str] = mapped_column(String(255), index=True)
    target: Mapped[str] = mapped_column(String(255), index=True)
    # probe_fail | conflict | remediation | breaker | investigation | stop | error | info
    kind: Mapped[str] = mapped_column(String(32), index=True)
    detail: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )


class BreakerRow(Base):
    """Crash-loop breaker state of one target (see ``spero.core.breaker``)."""

    __tablename__ = "breaker_state"

    target: Mapped[str] = mapped_column(String(255), primary_key=True)
    restarts: Mapped[str] = mapped_column(Text, default="[]")  # JSON list of epoch seconds
    tripped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    detail: Mapped[str] = mapped_column(Text, default="")


class StopRow(Base):
    """A target an operator stopped on purpose (see ``spero.core.stop``)."""

    __tablename__ = "target_stop"

    target: Mapped[str] = mapped_column(String(255), primary_key=True)
    stopped_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    reason: Mapped[str] = mapped_column(Text, default="")


class CleanExitRow(Base):
    """An owned process that exited with code 0 and waits for ``spero start``."""

    __tablename__ = "clean_exit"

    target: Mapped[str] = mapped_column(String(255), primary_key=True)
    exited_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class InvestigationRow(Base):
    """One investigation (see ``spero.core.investigate``). No report: running, or cut short."""

    __tablename__ = "investigation"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    target: Mapped[str] = mapped_column(String(255), index=True)
    investigator: Mapped[str] = mapped_column(String(255))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    report: Mapped[str] = mapped_column(Text, default="")  # JSON
