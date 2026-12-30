# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-07
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Best-effort scrubbing of secrets from text before it leaves the
#              process for the LLM (ask / diagnose). Opt-in via SPERO_REDACT_EVENTS.

"""Best-effort secret redaction for text sent to the LLM.

Event details can carry command output that includes secrets, and `spero ask` /
`spero diagnose` send that text to the model. When SPERO_REDACT_EVENTS is on, the
CLI runs event text through :func:`redact` first. This is a coarse safety net, not
a guarantee: it errs toward over-redaction (a redacted secret is cheap, a leaked
one is not), and it does not replace keeping real secrets out of logs.
"""

from __future__ import annotations

import re

_PLACEHOLDER = "[REDACTED]"

# The end of a key's name: what comes before it (``DB_``, ``--db-``) is part of the key.
_KEY = (
    r"(?:password|passwd|passphrase|pwd|secret|token|api[_-]?key|access[_-]?key|"
    r"private[_-]?key|secret[_-]?key(?:[_-]?base)?)_?\d*"
)
# A value, quoted (its closing quote may have been cut off) or up to the next space. The
# third form is JSON inside a JSON string, whose quotes are escaped.
_VALUE = (
    r'(?:"(?:\\.|[^"\\\n])*"?'
    r"|'(?:\\.|[^'\\\n])*'?"
    r"|(?P<esc>\\+)[\"'].*?(?:(?P=esc)[\"']|$)"
    r"|\S+)"
)

# Ordered most-specific first. Each pattern maps a match to its replacement.
_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # Private keys, up to the next dashes: the end of the block may have been cut off
    (
        re.compile(
            r"-----BEGIN [A-Z ]{0,30}PRIVATE KEY-----(?:(?!-----).){0,20000}"
            r"(?:-----END [A-Z ]{0,30}PRIVATE KEY-----)?",
            re.DOTALL,
        ),
        _PLACEHOLDER,
    ),
    # JWTs (header.payload.signature)
    (
        re.compile(r"(?<![A-Za-z0-9])eyJ[A-Za-z0-9_-]{1,2000}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"),
        _PLACEHOLDER,
    ),
    # Authorization: Bearer <token>
    (re.compile(r"(?i)(bearer)\s+[A-Za-z0-9._\-+/=]+"), r"\1 " + _PLACEHOLDER),
    # Authorization: <any other scheme> <credentials>
    (
        re.compile(r"(?i)(authorization\\*[\"']?\s*[:=]\s*\\*[\"']?\w+)\s+[^\s\"'\\,]+"),
        r"\1 " + _PLACEHOLDER,
    ),
    # scheme://user:password@host. Before the email addresses, which it can look like.
    (re.compile(r"(://[^\s:/?#@\"']*:)[^\s/?#\"']+@"), r"\1" + _PLACEHOLDER + "@"),
    # key=value, key: value and "key": "value" for secret-ish keys
    (
        re.compile(rf"(?im)((?<![\w.-])[\w.-]*{_KEY}(?:\\*[\"'])?\s*(?:=>|[=:])\s*){_VALUE}"),
        r"\1" + _PLACEHOLDER,
    ),
    # --password value
    (re.compile(rf"(?i)((?<![\w-])--[\w-]*{_KEY}\s+)(?!-)\S+"), r"\1" + _PLACEHOLDER),
    # AWS access key id
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), _PLACEHOLDER),
    # Email addresses
    (re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+\.[\w.-]+\b"), "[EMAIL]"),
    # Long hex blobs (hashes, hex-encoded keys)
    (re.compile(r"\b[A-Fa-f0-9]{32,}\b"), _PLACEHOLDER),
    # Long base64-ish blobs (likely keys/tokens)
    (re.compile(r"\b[A-Za-z0-9+/]{40,}={0,2}\b"), _PLACEHOLDER),
]


def redact(text: str) -> str:
    """Return ``text`` with likely secrets and PII replaced by placeholders."""
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text
