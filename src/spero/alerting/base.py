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

import re
from abc import ABC, abstractmethod

from spero.investigators.base import Report

MAX_SUMMARY = 1000  # characters of a report's summary sent to a channel

# scheme://host, //host, mailto:, www.host, and host.tld/path without a scheme.
_ADDRESS = re.compile(
    r"(?i)(?:[a-z][a-z0-9+.-]{0,20}:)?//\S+|\bmailto:\S+|\bwww\.\S+"
    r"|(?<![\w.-])[\w-]+(?:\.[\w-]+)*\.[a-z]{2,24}/\S*"
)

# A bare name that a chat client could take for a domain and turn into a link. Endings
# that are no top-level domain are left as they are: files, units, cluster names.
_NAME = re.compile(
    r"(?i)(?<![\w-])((?:[\w-]+\.)*[\w-]+)\."
    r"(?!(?:svc|local|internal|json|ya?ml|toml|xml|csv|txt|log|conf|cfg|lock|sql|db|sock|jar|"
    r"js|ts|service|socket|timer)\b)"
    r"(?=(?:[^\W\d_]{2,24}|xn--[\w-]+)(?![\w-]|\.\w))"
)


def brief(report: Report) -> str:
    """The summary of ``report``, for an alert channel: bounded, without web addresses.

    A report can quote what an outsider wrote in a log. A channel makes an address
    clickable, and people trust what Spero posts there. The rest of the report,
    excerpts included, stays in Spero. A bare name such as ``evil.example`` is kept
    readable and no longer a link: ``evil[.]example``.
    """
    text = report.summary
    if len(text) > MAX_SUMMARY:
        text = f"{text[:MAX_SUMMARY]} [cut]"
    return _NAME.sub(r"\1[.]", _ADDRESS.sub("[address removed]", text))


def where_to_read(target: str) -> str:
    return f"Full report: spero investigations {target}"


class Alerter(ABC):
    @abstractmethod
    async def fire(self, target: str, detail: str) -> bool | None:
        """A target just transitioned to unhealthy."""

    async def unread(self, target: str, detail: str) -> bool | None:
        """A target can no longer be read: nobody knows whether it is healthy.

        ``resolve`` follows when it reads healthy again, ``fire`` when it reads
        unhealthy. A channel that does not override this gets it as a ``fire``.
        """
        return await self.fire(target, f"could not be read: {detail}")

    @abstractmethod
    async def resolve(self, target: str, detail: str) -> bool | None:
        """A target that was unhealthy, or could not be read, is healthy again."""

    async def report(self, target: str, report: Report, *, recovered: bool = False) -> None:
        """An investigation ended. A channel that does not override this drops it.

        ``recovered`` is true when the target is healthy again by then. Send
        :func:`brief`, not the report: its excerpts come from logs.
        """
        return None


class NullAlerter(Alerter):
    """Does nothing. The default when no channel is configured."""

    async def fire(self, target: str, detail: str) -> bool | None:
        return None

    async def unread(self, target: str, detail: str) -> bool | None:
        return None

    async def resolve(self, target: str, detail: str) -> bool | None:
        return None
