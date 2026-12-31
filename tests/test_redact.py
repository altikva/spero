# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-07
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Tests for ai.redact: secret/PII scrubbing before LLM egress.

"""Tests for spero.ai.redact.redact."""

from __future__ import annotations

import time

import pytest

from spero.ai.redact import redact


@pytest.mark.parametrize(
    "secret",
    [
        "Authorization: Bearer abc123.DEF-456_ghi",
        "password=hunter2supersecret",
        "api_key: sk-livesomethinglongenough1234",
        "AKIAIOSFODNN7EXAMPLE",
        "deadbeefdeadbeefdeadbeefdeadbeef0123",  # 36 hex chars
        "user@example.com",
        "eyJhbGciOi.JhbGciOiJIUzI1NiIsInR5.cCI6IkpXVCJ9abc",  # jwt-ish
    ],
)
def test_redact_scrubs_secrets(secret: str) -> None:
    out = redact(f"log line before {secret} and after")
    assert "[REDACTED]" in out or "[EMAIL]" in out
    # the raw secret token must not survive verbatim
    raw = secret.split(":")[-1].split("=")[-1].strip()
    assert raw not in out


@pytest.mark.parametrize(
    "line",
    [
        '{"password": "HIDE ME", "user": "ana"}',
        '{"db_password":"HIDE\\"ME","user":"ana"}',
        "{'apiKey': 'HIDE', 'user': 'ana'}",
        r'{"msg": "{\"client_secret\": \"HIDE ME\", \"user\": \"ana\"}"}',
        "DB_PASSWORD=HIDE user=ana",
        "AWS_SECRET_ACCESS_KEY=HIDE user=ana",
        "SECRET_KEY_BASE=HIDE user=ana",
        "DB_PASSWORD_2: HIDE user=ana",
        "/pay?access_token=HIDE user=ana",
        "app --db-password=HIDE --user=ana",
        "app --db-password HIDE --user=ana",
        "postgres://ana:HIDE@db.internal/orders",
        "redis://:HIDE@cache:6379 user=ana",
        "amqp://ana:HI@DE@mq/ up",
        "Authorization: Basic HIDE user=ana",
        '"password": "HIDE ME cut before its clos',
    ],
)
def test_redact_knows_the_shapes_of_a_log_line(line: str) -> None:
    out = redact(line)
    assert "[REDACTED]" in out
    for piece in ("HIDE", "ME", "HI@", "DE@"):
        assert piece not in out
    if "ana" in line:
        assert "ana" in out  # the rest of the line is still there


@pytest.mark.parametrize(
    "unit",
    [
        "a",
        "a.",
        "-",
        "eyJ",
        "-eyJ",
        "eyJa.",
        "a@",
        "://a:",
        "password",
        "password ",
        "\\",
        'token="',
        "-----BEGIN PRIVATE KEY-----",
        "-----BEGIN PRIVATE KEY-----" + "a" * 20_000,
    ],
)
def test_redact_stays_fast_on_a_hostile_line(unit: str) -> None:
    text = "password=" + unit * (200_000 // len(unit))
    for line in (text, text.removeprefix("password=")):
        start = time.perf_counter()
        redact(line)
        assert time.perf_counter() - start < 10


@pytest.mark.parametrize("newline", ["\n", "\\n", " "])
def test_redact_masks_a_whole_private_key(newline: str) -> None:
    lines = ["-----BEGIN RSA PRIVATE KEY-----", "HIDE", "HIDE==", "-----END RSA PRIVATE KEY-----"]
    assert redact(f"key {newline.join(lines)} loaded") == "key [REDACTED] loaded"
    assert "HIDE" not in redact(newline.join(lines[:3]))


def test_redact_leaves_ordinary_text_alone() -> None:
    for text in (
        "nginx.service inactive (exit code 3) after 2 failures",
        "no Google Cloud credentials: no answer after 30 s",
        "GET http://orders:8080/pay 503 in 12ms, tokens: 5, monkey=1",
        '{"level": "error", "msg": "disk full", "attempt": 3}',
    ):
        assert redact(text) == text
