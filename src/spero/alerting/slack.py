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

from spero.alerting.base import Alerter, brief, where_to_read
from spero.investigators.base import Report

# A bounded timeout so a hung endpoint can never stall a supervision cycle.
DEFAULT_TIMEOUT = 5.0


class SlackAlerter(Alerter):
    def __init__(self, url: str, *, timeout: float = DEFAULT_TIMEOUT) -> None:
        self.url = url
        self.timeout = timeout

    async def fire(self, target: str, detail: str) -> bool:
        return await self._post(f":rotating_light: *{target}* is unhealthy: {detail}")

    async def unread(self, target: str, detail: str) -> bool:
        return await self._post(f":grey_question: *{target}* could not be read: {detail}")

    async def resolve(self, target: str, detail: str) -> bool:
        return await self._post(f":white_check_mark: *{target}* recovered: {detail}")

    async def report(self, target: str, report: Report, *, recovered: bool = False) -> None:
        text = f"{brief(report)}\n{where_to_read(target)}"
        since = " (recovered since)" if recovered else ""
        await self._post(f":mag: *{target}*{since} ({report.status.value}): {text}")

    async def _post(self, text: str) -> bool:
        """Whether the message went through."""
        # A detail can hold what a program or a web site answered, and a summary can quote
        # a log: escaped, they cannot mention people or hide a link.
        text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                answer = await client.post(self.url, json={"text": text})
        except httpx.HTTPError:
            # Slack unreachable or slow. Drop the message; supervision continues.
            return False
        return answer.is_success
