# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-03
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: SMTP email alerter, built on EmailMessage.

"""SMTP email alerter, built on EmailMessage.

smtplib is blocking, so sends run in a worker thread to stay out of the event loop.
"""

from __future__ import annotations

import asyncio
import smtplib
from collections.abc import Sequence
from email.message import EmailMessage

from spero.alerting.base import Alerter, Delivery, brief, where_to_read
from spero.investigators.base import Report

# For each exchange with the server: a silent one must not hold the other alerts.
DEFAULT_TIMEOUT = 10.0


class EmailAlerter(Alerter):
    def __init__(
        self,
        *,
        host: str,
        sender: str,
        recipients: Sequence[str],
        port: int = 25,
        subject_prefix: str = "[spero]",
        use_tls: bool = False,
        username: str | None = None,
        password: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self.host = host
        self.port = port
        self.sender = sender
        self.recipients = list(recipients)
        self.subject_prefix = subject_prefix
        # Enterprise relays want STARTTLS + login; a local relay (port 25) wants
        # neither, so both stay opt-in and default off to preserve old behavior.
        self.use_tls = use_tls
        self.username = username
        self.password = password
        self.timeout = timeout

    async def fire(self, target: str, detail: str) -> Delivery:
        return await self._send(f"ALERT {target}", f"{target} is unhealthy: {detail}")

    async def unread(self, target: str, detail: str) -> Delivery:
        return await self._send(f"NOT READ {target}", f"{target} could not be read: {detail}")

    async def resolve(self, target: str, detail: str) -> Delivery:
        return await self._send(f"RESOLVED {target}", f"{target} recovered: {detail}")

    async def report(self, target: str, report: Report, *, recovered: bool = False) -> None:
        since = " (recovered since)" if recovered else ""
        await self._send(
            f"REPORT {target}",
            f"{target}{since}: {report.status.value}\n\n{brief(report)}\n\n{where_to_read(target)}",
        )

    async def _send(self, subject: str, body: str) -> Delivery:
        msg = EmailMessage()
        msg["Subject"] = f"{self.subject_prefix} {subject}"
        msg["From"] = self.sender
        msg["To"] = ", ".join(self.recipients)
        msg.set_content(body)
        return await asyncio.to_thread(self._send_sync, msg)

    def _send_sync(self, msg: EmailMessage) -> Delivery:
        sent: bool | None = False  # None once the server may have the message
        try:
            with smtplib.SMTP(self.host, self.port, timeout=self.timeout) as smtp:
                if self.use_tls:
                    smtp.starttls()
                if self.username is not None and self.password is not None:
                    smtp.login(self.username, self.password)
                sent = None
                smtp.send_message(msg)
                sent = True
        except smtplib.SMTPResponseException as exc:
            return Delivery(sent or False, f"SMTP {exc.smtp_code}")
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPNotSupportedError) as exc:
            return Delivery(False, type(exc).__name__)
        except OSError as exc:  # a lost connection included
            return Delivery(sent, type(exc).__name__)
        return Delivery(True)
