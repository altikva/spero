# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-31
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Post a message to an HTTP channel and say whether it was taken.

"""Post a message to an HTTP channel and say whether it was taken.

The difference that matters is between a message that surely did not arrive, which is
worth sending again for as long as it takes, and one that left without a clear answer:
the receiver may have it.
"""

from __future__ import annotations

import httpx

from spero.alerting.base import Delivery

# The request did not leave.
_NOT_SENT = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.ProxyError,
    httpx.UnsupportedProtocol,
    httpx.LocalProtocolError,
    httpx.InvalidURL,
)


async def post(url: str, payload: dict[str, object], timeout: float) -> Delivery:
    """Never raises. The reason never holds the address, which is a secret."""
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            status = (await client.post(url, json=payload)).status_code
    except _NOT_SENT as exc:
        return Delivery(False, type(exc).__name__)
    except httpx.HTTPError as exc:  # it left, whole or in part, and no answer came
        return Delivery(None, type(exc).__name__)
    if 200 <= status < 300:
        return Delivery(True)
    # A redirection is not followed, and the receiver may have read the message first. So
    # may the one behind a relay that got no good answer from it.
    unknown = 300 <= status < 400 or status in (502, 504)
    return Delivery(None if unknown else False, f"HTTP {status}")
