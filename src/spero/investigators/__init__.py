# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-29
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Investigators: who looks for the cause of a failure, plus a registry.

"""Investigators: WHO looks for the cause of a failure, plus a registry to build from policy."""

from __future__ import annotations

from spero.core.models import InvestigatorSpec
from spero.investigators.base import (
    Evidence,
    Incident,
    IncidentEvent,
    InvalidReport,
    Investigator,
    Report,
    ReportStatus,
    Usage,
)
from spero.investigators.claude import ClaudeInvestigator
from spero.investigators.command import CommandInvestigator

INVESTIGATORS: dict[str, type[Investigator]] = {
    cls.type: cls for cls in (ClaudeInvestigator, CommandInvestigator)
}


def build_investigator(spec: InvestigatorSpec) -> Investigator:
    """Construct an Investigator from a policy InvestigatorSpec."""
    try:
        cls = INVESTIGATORS[spec.type]
    except KeyError:
        raise ValueError(
            f"unknown investigator type: {spec.type!r} (have {sorted(INVESTIGATORS)})"
        ) from None
    try:
        return cls(**spec.params)
    except TypeError as exc:
        raise ValueError(f"bad params for investigator {spec.type!r}: {exc}") from exc


__all__ = [
    "INVESTIGATORS",
    "ClaudeInvestigator",
    "CommandInvestigator",
    "Evidence",
    "Incident",
    "IncidentEvent",
    "InvalidReport",
    "Investigator",
    "Report",
    "ReportStatus",
    "Usage",
    "build_investigator",
]
