# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-07
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Tests for EmailAlerter STARTTLS + SMTP auth (with a stub smtplib).

"""Tests for the EmailAlerter, with a stub SMTP so nothing leaves the test."""

from __future__ import annotations

import asyncio
import smtplib
import socket
from typing import ClassVar

import pytest

from spero.alerting.base import Delivery
from spero.alerting.email import EmailAlerter


class _StubSMTP:
    """Records the calls EmailAlerter makes; stands in for smtplib.SMTP."""

    calls: ClassVar[list[str]] = []
    login_args: ClassVar[tuple[str, str] | None] = None

    def __init__(self, host: str, port: int, *, timeout: float) -> None:
        _StubSMTP.calls = []
        _StubSMTP.login_args = None
        self.host = host
        self.port = port

    def __enter__(self) -> _StubSMTP:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def starttls(self) -> None:
        _StubSMTP.calls.append("starttls")

    def login(self, user: str, password: str) -> None:
        _StubSMTP.calls.append("login")
        _StubSMTP.login_args = (user, password)

    def send_message(self, msg: object) -> None:
        _StubSMTP.calls.append("send")


@pytest.fixture(autouse=True)
def _stub_smtp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(smtplib, "SMTP", _StubSMTP)


async def test_plain_smtp_no_tls_no_login() -> None:
    alerter = EmailAlerter(host="mail", sender="s@x", recipients=["r@x"])
    await alerter.fire("nginx", "down")
    assert _StubSMTP.calls == ["send"]


@pytest.mark.parametrize(
    ("step", "error", "expected"),
    [
        ("login", smtplib.SMTPAuthenticationError(535, b"no"), Delivery(False, "SMTP 535")),
        ("login", TimeoutError(), Delivery(False, "TimeoutError")),
        ("send_message", smtplib.SMTPDataError(554, b"no"), Delivery(False, "SMTP 554")),
        ("send_message", TimeoutError(), Delivery(None, "TimeoutError")),
        (
            "send_message",
            smtplib.SMTPServerDisconnected("mail.example.com"),
            Delivery(None, "SMTPServerDisconnected"),
        ),
    ],
)
async def test_says_whether_the_message_may_have_arrived(
    monkeypatch: pytest.MonkeyPatch, step: str, error: Exception, expected: Delivery
) -> None:
    def fail(*_: object) -> None:
        raise error

    monkeypatch.setattr(_StubSMTP, step, fail)
    alerter = EmailAlerter(
        host="mail", sender="s@x", recipients=["r@x"], username="u", password="p"
    )
    assert await alerter.fire("nginx", "down") == expected


async def test_a_silent_server_is_not_waited_for_without_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.undo()  # the real smtplib
    ours, theirs = socket.socketpair()

    def connect(_smtp: smtplib.SMTP, _host: str, _port: int, timeout: float) -> socket.socket:
        ours.settimeout(timeout)
        return ours

    monkeypatch.setattr(smtplib.SMTP, "_get_socket", connect)
    alerter = EmailAlerter(host="mail", sender="s@x", recipients=["r@x"], timeout=0.05)
    with ours, theirs:  # connected, and never says a word
        async with asyncio.timeout(2):
            assert await alerter.fire("nginx", "down") == Delivery(False, "SMTPServerDisconnected")


async def test_starttls_and_login() -> None:
    alerter = EmailAlerter(
        host="mail",
        sender="s@x",
        recipients=["r@x"],
        use_tls=True,
        username="u",
        password="p",
    )
    await alerter.resolve("nginx", "up")
    assert _StubSMTP.calls == ["starttls", "login", "send"]
    assert _StubSMTP.login_args == ("u", "p")
