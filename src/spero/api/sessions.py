# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-30
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Routes that receive and list agent sessions.

"""Routes that receive and list agent sessions.

``POST /sessions/report`` has tokens of its own, one per machine, which open nothing
else. Until the policy has a ``sessions`` block and a token exists, it answers 404 like
any address that is not there.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from fastapi import APIRouter, HTTPException, Request
from fastapi.params import Depends
from sqlalchemy.exc import SQLAlchemyError

from spero.core.investigate import iso
from spero.core.sessions import InvalidSessionReport, Session, TooManyReports

if TYPE_CHECKING:
    from spero.api.supervisor import Supervisor

MAX_BODY = 256 * 1024


def as_dict(s: Session) -> dict[str, object]:
    metrics = {
        "context_tokens": s.context_tokens,
        "context_limit": s.context_limit,
        "rss_bytes": s.rss_bytes,
    }
    return {
        "machine": s.machine,
        "id": s.id,
        "tool": s.tool,
        "name": s.name,
        "account": s.account,
        "state": s.state,
        "waiting_for": s.waiting_for,
        "since": iso(s.since),
        "metrics": {k: v for k, v in metrics.items() if v is not None},
    }


async def _read_json(request: Request) -> object:
    """The body as JSON, read only up to the limit."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            raise HTTPException(413, f"a report is limited to {MAX_BODY} bytes")
    try:
        return json.loads(body)
    except (ValueError, RecursionError):
        raise HTTPException(422, "the body is not valid JSON") from None


def session_router(supervisor: Supervisor | None, auth: Depends) -> APIRouter:
    router = APIRouter()

    @router.get("/sessions", dependencies=[auth])
    async def sessions() -> dict[str, object]:
        if supervisor is None:
            raise HTTPException(503, "not supervising; run `spero serve`")
        if supervisor.sessions is None:
            return {"sessions": []}
        return {"sessions": [as_dict(s) for s in await supervisor.sessions.sessions()]}

    @router.post("/sessions/report", include_in_schema=False)
    async def report(request: Request) -> dict[str, object]:
        watch = supervisor.sessions if supervisor is not None else None
        try:
            if watch is None or not await watch.accepts_reports():
                raise HTTPException(404)
            scheme, _, token = request.headers.get("authorization", "").partition(" ")
            machine = await watch.authenticate(token) if scheme.lower() == "bearer" else None
            if machine is None:
                raise HTTPException(
                    401,
                    "missing or invalid machine token",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            watch.count_report(machine)
            receipt = await watch.receive(machine, await _read_json(request))
        except TooManyReports:
            raise HTTPException(429, "too many reports", headers={"Retry-After": "60"}) from None
        except InvalidSessionReport as exc:
            raise HTTPException(422, str(exc)) from exc
        except SQLAlchemyError as exc:
            raise HTTPException(503, "the state store cannot be used") from exc
        if receipt is None:
            raise HTTPException(401, "missing or invalid machine token")
        return {"accepted": receipt.accepted, "refused": receipt.refused}

    return router
