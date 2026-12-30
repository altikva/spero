# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-03
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Alerter interface: fire on first failure, resolve on recovery.

"""Alerter interface: fire on first failure, resolve on recovery.

An alert opens once per failing target and closes when the target recovers. The
alerter keeps no state of its own: the engine tracks which alerts are open.

``fire`` and ``resolve`` answer False when the message did not go through, for callers
that try again. Any other answer means there is nothing to try again.
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from spero.investigators.base import Report


class Alerter(ABC):
    @abstractmethod
    async def fire(self, target: str, detail: str) -> bool | None:
        """A target just transitioned to unhealthy."""

    @abstractmethod
    async def resolve(self, target: str, detail: str) -> bool | None:
        """A previously-unhealthy target recovered."""

    async def report(self, target: str, report: Report, *, recovered: bool = False) -> None:
        """An investigation ended. A channel that does not override this drops it.

        ``recovered`` is true when the target is healthy again by then.
        """
        return None


class NullAlerter(Alerter):
    """Does nothing. The default when no channel is configured."""

    async def fire(self, target: str, detail: str) -> bool | None:
        return None

    async def resolve(self, target: str, detail: str) -> bool | None:
        return None
