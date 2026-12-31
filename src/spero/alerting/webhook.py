# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-07
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Generic webhook alerter. POSTs a JSON event to a URL, never raises.

"""Generic webhook alerter. POSTs a JSON event to a URL, never raises.

Alerting is best-effort: if the endpoint is down or slow, the supervision loop
keeps running. So every network error is caught and swallowed, matching how the
rest of the alerting layer degrades.
"""

from __future__ import annotations

import httpx

from spero.alerting.base import Alerter, brief
from spero.investigators.base import Report

# A bounded timeout so a hung endpoint can never stall a supervision cycle.
DEFAULT_TIMEOUT = 5.0


class WebhookAlerter(Alerter):
    def __init__(self, url: str, *, timeout: float = DEFAULT_TIMEOUT) -> None:
        self.url = url
        self.timeout = timeout

    async def fire(self, target: str, detail: str) -> bool:
        return await self._post({"event": "fire", "target": target, "detail": detail})

    async def unread(self, target: str, detail: str) -> bool:
        # Still a "fire": a receiver that knows no other event keeps being told.
        return await self._post(
            {"event": "fire", "target": target, "detail": detail, "unread": True}
        )

    async def resolve(self, target: str, detail: str) -> bool:
        return await self._post({"event": "resolve", "target": target, "detail": detail})

    async def report(self, target: str, report: Report, *, recovered: bool = False) -> None:
        await self._post(
            {
                "event": "report",
                "target": target,
                "detail": brief(report),
                "status": report.status.value,
                "recovered": recovered,
            }
        )

    async def _post(self, payload: dict[str, object]) -> bool:
        """Whether the message went through."""
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                answer = await client.post(self.url, json=payload)
        except httpx.HTTPError:
            # Endpoint unreachable, timed out, or refused. Drop the alert and
            # let supervision continue; alerting is never allowed to crash it.
            return False
        return answer.is_success
