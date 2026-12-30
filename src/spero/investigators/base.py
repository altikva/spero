# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-29
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: The contract between Spero and an investigator: incident in, report out.

"""The contract between Spero and an investigator: an incident in, a report out.

Both are versioned JSON documents, the same for every investigator. A report is
text for a human. Nothing in Spero acts on it: it often quotes logs, which anyone
who can reach the supervised service can write to.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, ClassVar, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, JsonValue, ValidationError

from spero.ai.redact import redact

if TYPE_CHECKING:
    from spero.core.models import TargetPolicy

# Terminal escapes and other control characters, tab and newline excepted.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")

MAX_DETAIL = 2000  # characters of the failure's detail
MAX_EVENT_DETAIL = 500


def _clean(text: str) -> str:
    return _CONTROL.sub("", text)


def _bound(text: str, limit: int) -> str:
    text = _clean(text)
    return text if len(text) <= limit else f"{text[:limit]} [cut]"


Short = Annotated[str, Field(max_length=200), AfterValidator(_clean)]
Line = Annotated[str, Field(max_length=1000), AfterValidator(_clean)]
Long = Annotated[str, Field(max_length=4000), AfterValidator(_clean)]


class IncidentEvent(BaseModel):
    at: str  # ISO 8601, UTC
    kind: str
    detail: str


class Incident(BaseModel):
    """What Spero knows about a failure when it asks for an investigation."""

    version: Literal[1] = 1
    id: str
    target: str
    provider: str
    probe: str
    detail: str
    detected_at: str  # ISO 8601, UTC
    failures: int = 0
    events: list[IncidentEvent] = Field(default_factory=list)  # oldest first
    # Copied from the policy: whatever helps the investigator find the service.
    context: dict[str, JsonValue] = Field(default_factory=dict)

    def redacted(self) -> Incident:
        """A copy with likely secrets removed from the probe and event details."""
        events = [e.model_copy(update={"detail": redact(_clean(e.detail))}) for e in self.events]
        return self.model_copy(update={"detail": redact(_clean(self.detail)), "events": events})

    def bounded(self) -> Incident:
        """A copy with short details and no control character.

        A detail can hold what a program or a web site answered, so its length and its
        content are somebody else's choice. Call it after :meth:`redacted`: a secret cut
        in two is no longer recognized.
        """
        events = [
            e.model_copy(update={"detail": _bound(e.detail, MAX_EVENT_DETAIL)}) for e in self.events
        ]
        return self.model_copy(update={"detail": _bound(self.detail, MAX_DETAIL), "events": events})


class ReportStatus(StrEnum):
    completed = "completed"
    inconclusive = "inconclusive"  # looked, and could not establish the cause
    failed = "failed"  # the investigation itself did not work


class Evidence(BaseModel):
    source: Short
    query: Line = ""
    at: Short = ""
    excerpt: Long = ""


class Usage(BaseModel):
    """What a model-backed investigation consumed."""

    model: Short
    turns: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)  # read from the cache or not
    cached_tokens: int = Field(default=0, ge=0)  # the part read from the cache
    output_tokens: int = Field(default=0, ge=0)

    def as_text(self) -> str:
        return (
            f"{self.model}, {self.turns} turn(s), {self.input_tokens} tokens in "
            f"({self.cached_tokens} from cache), {self.output_tokens} out"
        )


class Report(BaseModel):
    """What an investigator found. Unknown fields are ignored."""

    # A validation error is logged: it must not quote the report.
    model_config = ConfigDict(hide_input_in_errors=True)

    version: Literal[1] = 1
    status: ReportStatus
    summary: Annotated[Long, Field(min_length=1)]
    probable_cause: Long = ""
    evidence: list[Evidence] = Field(default_factory=list, max_length=20)
    next_step: Long = ""
    not_read: list[Line] = Field(default_factory=list, max_length=50)
    usage: Usage | None = None

    @classmethod
    def failure(cls, why: str) -> Report:
        return cls(status=ReportStatus.failed, summary=why[:4000] or "unknown error")

    @classmethod
    def parse(cls, raw: str | bytes) -> Report:
        """Read a report from JSON. Raises :class:`InvalidReport`."""
        try:
            return cls.model_validate_json(raw)
        except ValidationError as exc:
            first = exc.errors(include_input=False, include_url=False)[0]
            where = ".".join(str(p) for p in first["loc"])
            raise InvalidReport(f"{where}: {first['msg']}" if where else first["msg"]) from None

    def redacted(self) -> Report:
        """A copy with likely secrets removed from every text field."""

        # A placeholder can be longer than what it replaces: model_copy skips the limits.
        evidence = [
            e.model_copy(
                update={
                    "source": redact(e.source),
                    "query": redact(e.query),
                    "excerpt": redact(e.excerpt),
                }
            )
            for e in self.evidence
        ]
        return self.model_copy(
            update={
                "summary": redact(self.summary),
                "probable_cause": redact(self.probable_cause),
                "evidence": evidence,
                "next_step": redact(self.next_step),
                "not_read": [redact(item) for item in self.not_read],
            }
        )

    def as_text(self) -> str:
        """The report as plain text, for an alert channel or a terminal."""
        lines = [self.summary]
        if self.probable_cause:
            lines += ["", f"Probable cause: {self.probable_cause}"]
        if self.evidence:
            lines += ["", "Evidence:"]
            for e in self.evidence:
                head = " | ".join(p for p in (e.source, e.at, e.query) if p)
                lines.append(f"- {head}")
                lines += [f"    {line}" for line in e.excerpt.splitlines()]
        if self.next_step:
            lines += ["", f"Suggested next step: {self.next_step}"]
        if self.not_read:
            lines += ["", "Not read:", *(f"- {item}" for item in self.not_read)]
        if self.usage is not None:
            lines += ["", f"Usage: {self.usage.as_text()}"]
        return "\n".join(lines)


class InvalidReport(ValueError):
    """What came back is not a report. The message does not quote it."""


class Investigator(ABC):
    """Looks for the cause of one incident.

    Runs beside supervision, bounded in time by the caller, which cancels it when
    the time is up: clean up on cancellation. Raise on failure; the caller turns
    the error into a failed report.
    """

    type: ClassVar[str] = ""
    # True when Spero does the reading, so that a target can say what may be read.
    reads_targets: ClassVar[bool] = False

    def attach(self, target: TargetPolicy, *, redact: bool) -> None:  # noqa: B027
        """Told once, before :meth:`investigate`, which target the incident is about.

        For an investigator that reads the target itself. ``redact`` says whether
        likely secrets have to be removed from what it reads.
        """

    @abstractmethod
    async def investigate(self, incident: Incident) -> Report:
        raise NotImplementedError
