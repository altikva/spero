# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-30
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Agent sessions reported by other machines: document, rules, alerts.

"""Agent sessions reported by other machines: the document, the rules, the alerts.

A session is one run of a coding agent (Claude Code, Codex, ...). It is not a target:
nobody declares it, it comes and goes, and Spero has nothing to repair on it. One
program per machine sends the complete list of its sessions. The functions here say
what a report changes and which alerts should be open; ``spero.core.session_watch``
applies that to the store and the alert channel. Nothing here reaches the remediation
engine.
"""

from __future__ import annotations

from collections.abc import Sequence, Set
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Protocol

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    field_validator,
)

REPORT_VERSION = 1
MAX_SESSIONS = 500  # in one report
MAX_KEPT = 2000  # per machine, finished sessions included
MAX_REPORTS_PER_MINUTE = 60  # per machine
_TRIP_S = 5.0  # the longest a report travels

# No free text: whatever a session sends can end up in an alert.
LABEL_PATTERN = r"^[A-Za-z0-9.-]{1,64}$"
Label = Annotated[str, StringConstraints(pattern=LABEL_PATTERN)]
# Tells the accounts of a machine apart without saying whose they are.
Account = Annotated[str, StringConstraints(pattern=r"^[0-9]{1,6}$")]
# Above this, a JSON number is no longer exact, and no real metric comes close.
Metric = Annotated[float, Field(ge=0, le=2**53, allow_inf_nan=False)]


class SessionState(StrEnum):
    working = "working"
    idle = "idle"
    waiting = "waiting"
    ended = "ended"
    stopped = "stopped"  # ended on purpose
    unknown = "unknown"  # the machine could not read it


class WaitingFor(StrEnum):
    permission = "permission"
    question = "question"
    limit = "limit"  # an account limit was reached
    other = "other"


# Set by Spero, never accepted in a report: the session left the list without saying it ended.
LOST = "lost"
FINISHED = frozenset({SessionState.ended.value, SessionState.stopped.value, LOST})


class SessionMetrics(BaseModel):
    context_tokens: Metric | None = None
    context_limit: Metric | None = None
    rss_bytes: Metric | None = None


class ReportedSession(BaseModel):
    """One entry of a report. Unknown fields are ignored and not kept."""

    model_config = ConfigDict(hide_input_in_errors=True)

    id: Label
    tool: Label
    name: Label | None = None
    account: Account | None = None
    state: SessionState
    waiting_for: WaitingFor | None = None
    since: AwareDatetime | None = None
    metrics: SessionMetrics = Field(default_factory=SessionMetrics)

    @field_validator("since")
    @classmethod
    def _representable(cls, value: datetime | None) -> datetime | None:
        if value is not None:
            try:
                usable = value.timestamp() >= 0
            except (OverflowError, ValueError):
                usable = False
            if not usable:
                raise ValueError("out of range")
        return value


class SessionMatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool: str | None = None
    machine: str | None = None


class SessionRule(BaseModel):
    """Limits for the sessions it matches. Each one that is unset raises nothing."""

    # A misspelled limit would otherwise be one that never alerts.
    model_config = ConfigDict(extra="forbid")

    match: SessionMatch = Field(default_factory=SessionMatch)
    waiting_s: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    rss_gb: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    context_percent: float | None = Field(default=None, gt=0, le=100)
    lost: bool = False

    def matches(self, session: Session) -> bool:
        return self.match.tool in (None, session.tool) and self.match.machine in (
            None,
            session.machine,
        )


class SessionsSpec(BaseModel):
    """The ``sessions`` block of a policy. Without it no report is accepted."""

    model_config = ConfigDict(extra="forbid")

    # A machine that reported and then stopped. Reports come every minute at least.
    machine_silent_s: float | None = Field(default=None, ge=120, allow_inf_nan=False)
    keep_ended_h: float = Field(default=24, gt=0, allow_inf_nan=False)
    show_names: bool = False  # put the session's name in its alerts
    rules: list[SessionRule] = Field(default_factory=list)

    def rule_for(self, session: Session) -> SessionRule | None:
        return next((r for r in self.rules if r.matches(session)), None)


@dataclass(slots=True, frozen=True)
class Session:
    """What Spero keeps of a session. Times are epoch seconds."""

    machine: str
    id: str
    tool: str
    state: str
    since: float
    waiting_for: str | None = None
    name: str | None = None
    account: str | None = None
    context_tokens: float | None = None
    context_limit: float | None = None
    rss_bytes: float | None = None

    @property
    def finished(self) -> bool:
        return self.state in FINISHED


@dataclass(slots=True, frozen=True)
class Machine:
    """A machine that holds a token, and when its last report arrived here."""

    name: str
    created_at: float
    last_report_at: float | None = None


@dataclass(slots=True, frozen=True)
class Snapshot:
    machines: list[Machine]
    sessions: list[Session]
    open_alerts: set[str]


@dataclass(slots=True, frozen=True)
class Receipt:
    accepted: int
    refused: list[dict[str, object]] = field(default_factory=list)


class InvalidSessionReport(ValueError):
    """The report as a whole cannot be read."""


class TooManyReports(Exception):
    """This machine reports more often than allowed."""


class SessionStore(Protocol):
    def machine_for(self, token: str) -> str | None: ...

    def has_tokens(self) -> bool: ...

    def sessions(self, machine: str | None = None) -> list[Session]: ...

    def record(
        self, machine: str, save: Sequence[Session], delete: Sequence[str], at: float
    ) -> bool: ...

    def snapshot(self) -> Snapshot: ...

    def purge(self, before: float) -> None: ...

    def open_alert(self, key: str, at: float) -> None: ...

    def close_alert(self, key: str) -> None: ...


def parse_report(data: object) -> tuple[list[ReportedSession], list[dict[str, object]], set[str]]:
    """The valid sessions, why the others were refused, and the ids of the refused ones.

    One bad session does not lose the rest of the list. A reason names the field and
    never quotes what was sent.
    """
    if not isinstance(data, dict) or not isinstance(data.get("sessions"), list):
        raise InvalidSessionReport("expected an object with a list under `sessions`")
    if data.get("version") != REPORT_VERSION:
        raise InvalidSessionReport(f"`version` must be {REPORT_VERSION}")
    entries = data["sessions"]
    if len(entries) > MAX_SESSIONS:
        raise InvalidSessionReport(f"more than {MAX_SESSIONS} sessions")
    good: dict[str, ReportedSession] = {}
    refused: list[dict[str, object]] = []
    refused_ids: set[str] = set()
    for index, entry in enumerate(entries):
        try:
            session = ReportedSession.model_validate(entry)
        except ValidationError as exc:
            error = exc.errors(include_url=False, include_input=False, include_context=False)[0]
            where = ".".join(str(part) for part in error["loc"])
            reason = f"{where}: {error['msg']}" if where else str(error["msg"])
            refused.append({"index": index, "reason": reason})
            if isinstance(entry, dict) and isinstance(entry.get("id"), str):
                refused_ids.add(entry["id"])
            continue
        if session.id in good:
            refused.append({"index": index, "reason": "id: already in this report"})
            continue
        good[session.id] = session
    return list(good.values()), refused, refused_ids


def clock_offset(data: object, now: float) -> float:
    """How far the clock of the sender is ahead of this one, 0 if it does not say.

    A few seconds are the time of the trip, and are left alone.
    """
    sent_at = data.get("sent_at") if isinstance(data, dict) else None
    if sent_at is None:
        return 0
    try:
        ahead = TypeAdapter(AwareDatetime).validate_python(sent_at).timestamp() - now
    except (ValidationError, OverflowError, ValueError):
        raise InvalidSessionReport("`sent_at` must be a date with its time zone") from None
    return ahead if abs(ahead) > _TRIP_S else 0


def merge(
    machine: str,
    known: Sequence[Session],
    reported: Sequence[ReportedSession],
    refused_ids: set[str],
    now: float,
    keep_ended_s: float,
    offset: float = 0,
) -> tuple[list[Session], list[str]]:
    """What to save and which ids to delete, given the complete list a machine sent."""
    before = {s.id: s for s in known}
    after: dict[str, Session] = {}
    for r in reported:
        waiting_for = None
        if r.state is SessionState.waiting:
            waiting_for = (r.waiting_for or WaitingFor.other).value
        old = before.get(r.id)
        same = old is not None and (old.state, old.waiting_for) == (r.state.value, waiting_for)
        kept = old.since if old is not None and same else None
        said = max(0.0, r.since.timestamp() - offset) if r.since is not None else None
        if said is not None and said <= now and (kept is None or abs(said - kept) > _TRIP_S):
            since = said
        else:  # not said, still in the future, or the same up to the time of the trip
            since = now if kept is None else kept
        session = Session(
            machine=machine,
            id=r.id,
            tool=r.tool,
            state=r.state.value,
            since=since,
            waiting_for=waiting_for,
            name=r.name,
            account=r.account,
            context_tokens=r.metrics.context_tokens,
            context_limit=r.metrics.context_limit,
            rss_bytes=r.metrics.rss_bytes,
        )
        if session.finished and since < now - keep_ended_s:
            continue  # over for too long already: do not bring it back
        after[r.id] = session
    listed = {r.id for r in reported} | refused_ids
    for old in known:
        if old.id in listed:
            continue
        after[old.id] = old if old.finished else replace(old, state=LOST, since=now)
    finished = sorted((s for s in after.values() if s.finished), key=lambda s: s.since)
    for session in finished[: max(0, len(after) - MAX_KEPT)]:
        del after[session.id]
    save = [s for s in after.values() if before.get(s.id) != s]
    delete = [id for id in before if id not in after and id not in refused_ids]
    return save, delete


def breaches(
    spec: SessionsSpec,
    machines: Sequence[Machine],
    sessions: Sequence[Session],
    opened: Set[str] = frozenset(),
    *,
    now: float = 0,
    listening_since: float = 0,
) -> dict[str, str]:
    """Every alert that should be open now: its name, and what to say.

    Durations are measured at the machine's last report. While a machine sleeps its
    sessions are not waiting any longer, as far as anybody can tell.

    ``opened`` holds the alerts already open. A session that cannot be read closes none of
    them: nobody knows whether it still waits. One about memory or context closes 10%
    below its limit, so that a value moving around the limit does not flood the channel.
    ``listening_since`` is when this process started to listen: silence before that says
    nothing about a machine.
    """
    seen = {m.name: m.last_report_at for m in machines}
    alerts: dict[str, str] = {}
    # One alert each, whatever the count of sessions.
    unreadable: dict[str, int] = {}
    limited: dict[tuple[str, str, str | None], int] = {}
    maybe_limited: set[str] = set()  # alerts about an account with an unreadable session
    moving: set[str] = set()  # and with one that works, so the limit is over
    for s in sessions:
        rule = spec.rule_for(s)
        at = seen.get(s.machine)
        if rule is None or at is None:
            continue
        base = f"session/{s.machine}/{s.id}"
        label = f"{s.tool} {s.name}" if spec.show_names and s.name else s.tool
        if s.finished:
            if s.state == LOST and rule.lost:
                alerts[f"{base}/lost"] = f"{label}: gone without saying it ended"
            continue
        limit_key = f"session/{s.machine}/limit/{s.tool}/{s.account or 'default'}"
        if s.state == SessionState.unknown:
            maybe_limited.add(limit_key)
            for kind, known in (
                ("waiting", None),
                ("memory", s.rss_bytes),
                ("context", s.context_tokens),
            ):
                if known is None and f"{base}/{kind}" in opened:
                    alerts[f"{base}/{kind}"] = f"{label}: cannot be read any more"
        elif s.state == SessionState.working:
            moving.add(limit_key)
        elapsed = at - s.since
        if rule.waiting_s is not None and elapsed >= rule.waiting_s:
            if s.state == SessionState.unknown:
                unreadable[s.machine] = unreadable.get(s.machine, 0) + 1
            elif s.waiting_for == WaitingFor.limit:
                whom = (s.machine, s.tool, s.account)
                limited[whom] = limited.get(whom, 0) + 1
            elif s.state == SessionState.waiting:
                what = {"permission": "a permission", "question": "an answer"}.get(
                    s.waiting_for or "", "someone"
                )
                alerts[f"{base}/waiting"] = f"{label}: waiting for {what} for {duration(elapsed)}"
        key = f"{base}/memory"
        ease = 0.9 if key in opened else 1
        if rule.rss_gb is not None and (s.rss_bytes or 0) >= rule.rss_gb * 1e9 * ease:
            alerts[key] = (
                f"{label}: uses {(s.rss_bytes or 0) / 1e9:.1f} GB of memory (limit {rule.rss_gb:g})"
            )
        if rule.context_percent is not None and s.context_tokens and s.context_limit:
            percent = 100 * s.context_tokens / s.context_limit
            key = f"{base}/context"
            if percent >= rule.context_percent * (0.9 if key in opened else 1):
                alerts[key] = (
                    f"{label}: context {percent:.0f}% full (limit {rule.context_percent:g}%)"
                )
    if spec.machine_silent_s is not None:
        for name, last in seen.items():
            silent = now - max(last or now, listening_since)
            if silent >= spec.machine_silent_s:
                alerts[f"session/{name}/silent"] = f"no report for {duration(silent)}"
    for key in (maybe_limited - moving) & opened:
        alerts[key] = "the sessions of this account cannot be read any more"
    for (machine, tool, account), count in limited.items():
        whose = f"a limit of account {account}" if account else "an account limit"
        alerts[f"session/{machine}/limit/{tool}/{account or 'default'}"] = (
            f"{count} {tool} session{'s' if count > 1 else ''} held back by {whose}"
        )
    for machine, count in unreadable.items():
        alerts[f"session/{machine}/unknown"] = (
            f"the state of {count} session{'s' if count > 1 else ''} cannot be read"
        )
    return alerts


def duration(seconds: float) -> str:
    """A rounded duration, in the largest unit that leaves at least two of it."""
    for unit, size in (("days", 86400), ("h", 3600), ("min", 60)):
        if seconds >= 2 * size:
            return f"{seconds / size:.0f} {unit}"
    return f"{seconds:.0f} s"
