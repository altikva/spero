# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-07
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Slack incoming-webhook alerter. Posts a {"text": ...} message, never raises.

"""Slack incoming-webhook alerter. Posts a {"text": ...} message, never raises.

Slack's incoming webhooks accept a simple {"text": "..."} body. Same best-effort
contract as WebhookAlerter: a bounded timeout, and network errors are swallowed
so a flaky Slack never stalls or crashes the supervision loop.
"""

from __future__ import annotations

import httpx

from spero.alerting.base import Alerter
from spero.investigators.base import Report

# A bounded timeout so a hung endpoint can never stall a supervision cycle.
DEFAULT_TIMEOUT = 5.0
# Slack cuts longer messages.
MAX_REPORT = 3500


class SlackAlerter(Alerter):
    def __init__(self, url: str, *, timeout: float = DEFAULT_TIMEOUT) -> None:
        self.url = url
        self.timeout = timeout

    async def fire(self, target: str, detail: str) -> bool:
        return await self._post(f":rotating_light: *{target}* is unhealthy: {detail}")

    async def resolve(self, target: str, detail: str) -> bool:
        return await self._post(f":white_check_mark: *{target}* recovered: {detail}")

    async def report(self, target: str, report: Report, *, recovered: bool = False) -> None:
        text = report.as_text()
        if len(text) > MAX_REPORT:
            text = text[:MAX_REPORT] + "\n(cut; the whole report is in `spero investigations`)"
        # A report quotes logs: escaped, they cannot mention people or hide a link.
        text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        since = " (recovered since)" if recovered else ""
        await self._post(f":mag: *{target}*{since}: {text}")

    async def _post(self, text: str) -> bool:
        """Whether the message went through."""
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                answer = await client.post(self.url, json={"text": text})
        except httpx.HTTPError:
            # Slack unreachable or slow. Drop the message; supervision continues.
            return False
        return answer.is_success
