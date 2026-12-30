# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-03
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: FastAPI application factory.

"""FastAPI application factory.

Phase 0 ships a health endpoint and a policy view so the control plane is real
and testable. Phase 1 adds the resource routers (nodes, events, targets, heal).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import yaml
from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import PlainTextResponse, StreamingResponse
from pydantic import ValidationError

from spero import __version__
from spero.api.auth import make_auth_dependency
from spero.api.sessions import session_router
from spero.config import Settings
from spero.config import settings as default_settings
from spero.core.policy import load_policy

# Upper bound for `kubectl logs --tail`, so a caller cannot request an enormous tail.
_MAX_LOG_TAIL = 5000
_MAX_INVESTIGATIONS = 200


async def _kubectl_result(coro: Awaitable[str], name: str, key: str) -> dict[str, str]:
    """Await a supervisor inspect/logs call and map its errors to HTTP status codes.

    KeyError -> 404 (unknown target), LookupError -> 422 (target has no such
    object), RuntimeError -> 502 (kubectl itself failed).
    """
    try:
        return {key: await coro}
    except KeyError:
        raise HTTPException(404, f"unknown target: {name}") from None
    except LookupError as exc:
        raise HTTPException(422, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(502, f"kubectl error: {exc}") from exc


if TYPE_CHECKING:
    from spero.api.supervisor import Supervisor


def create_app(settings: Settings | None = None, supervisor: Supervisor | None = None) -> FastAPI:
    """Build the control-plane app.

    With a ``supervisor`` attached (what ``spero serve`` does), the app drives the
    supervision loop in the background and serves its live state at /status and
    /events. Without one, those endpoints return 503 (the plain `uvicorn
    spero.api.app:app` import target is a static policy view only).
    """
    settings = settings or default_settings

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if supervisor is not None:
            await supervisor.start()
        try:
            yield
        finally:
            if supervisor is not None:
                await supervisor.stop()

    app = FastAPI(
        title="Spero",
        version=__version__,
        summary="Self-healing supervision agent for Linux hosts and Kubernetes.",
        lifespan=lifespan,
    )
    # /health stays open (kubelet probes it); every other route is token-guarded
    # when settings.api_token is set, and open otherwise (localhost dev default).
    auth = Depends(make_auth_dependency(settings.api_token))

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.get("/status", dependencies=[auth])
    def status() -> dict[str, object]:
        if supervisor is None:
            raise HTTPException(503, "not supervising; run `spero serve`")
        return supervisor.status()

    @app.get("/events", dependencies=[auth])
    def events(limit: int = 50) -> dict[str, object]:
        if supervisor is None:
            raise HTTPException(503, "not supervising; run `spero serve`")
        return {"events": supervisor.events(limit), "dropped": supervisor.dropped_events()}

    @app.get("/investigations", dependencies=[auth])
    async def investigations(target: str | None = None, limit: int = 20) -> dict[str, object]:
        if supervisor is None:
            raise HTTPException(503, "not supervising; run `spero serve`")
        limit = max(1, min(limit, _MAX_INVESTIGATIONS))
        return {"investigations": await supervisor.investigations(target, limit)}

    @app.get("/objects/{name}", dependencies=[auth])
    async def object_yaml(name: str) -> dict[str, str]:
        if supervisor is None:
            raise HTTPException(503, "not supervising; run `spero serve`")
        return await _kubectl_result(supervisor.object_yaml(name), name, "yaml")

    @app.get("/logs/{name}", dependencies=[auth])
    async def object_logs(name: str, tail: int = 200) -> dict[str, str]:
        if supervisor is None:
            raise HTTPException(503, "not supervising; run `spero serve`")
        tail = max(1, min(tail, _MAX_LOG_TAIL))  # bound the tail; reject non-positive
        return await _kubectl_result(supervisor.object_logs(name, tail=tail), name, "logs")

    @app.get("/logs/{name}/stream", dependencies=[auth])
    async def logs_stream(name: str, tail: int = 200) -> StreamingResponse:
        if supervisor is None:
            raise HTTPException(503, "not supervising; run `spero serve`")
        tail = max(1, min(tail, _MAX_LOG_TAIL))
        try:
            agen = supervisor.stream_logs(name, tail=tail)  # validates eagerly
        except KeyError:
            raise HTTPException(404, f"unknown target: {name}") from None
        except LookupError as exc:
            raise HTTPException(422, str(exc)) from exc

        async def sse() -> AsyncIterator[str]:
            async for line in agen:
                yield f"data: {line}\n\n"

        return StreamingResponse(sse(), media_type="text/event-stream")

    @app.get("/metrics", dependencies=[auth])
    def metrics() -> PlainTextResponse:
        if supervisor is None:
            raise HTTPException(503, "not supervising; run `spero serve`")
        return PlainTextResponse(supervisor.metrics())

    @app.post("/targets/{name}/stop", dependencies=[auth])
    async def stop_target(name: str, reason: str = "") -> dict[str, object]:
        """Stop supervising a target on request: no probe, remediation or alert."""
        if supervisor is None:
            raise HTTPException(503, "not supervising; run `spero serve`")
        try:
            changed = await supervisor.stop_target(name, reason)
        except KeyError:
            raise HTTPException(404, f"unknown target: {name}") from None
        return {"target": name, "stopped": True, "changed": changed}

    @app.post("/targets/{name}/start", dependencies=[auth])
    async def start_target(name: str) -> dict[str, object]:
        """Resume supervising a target stopped on request."""
        if supervisor is None:
            raise HTTPException(503, "not supervising; run `spero serve`")
        try:
            changed = await supervisor.start_target(name)
        except KeyError:
            raise HTTPException(404, f"unknown target: {name}") from None
        return {"target": name, "stopped": False, "changed": changed}

    @app.get("/targets", dependencies=[auth])
    def targets() -> dict[str, object]:
        try:
            policy = load_policy(settings.policy_path)
        except FileNotFoundError as exc:
            raise HTTPException(503, f"policy file not found: {settings.policy_path}") from exc
        except (yaml.YAMLError, ValidationError) as exc:
            raise HTTPException(422, f"invalid policy: {exc}") from exc
        return {
            "frozen": policy.frozen,
            "targets": [
                {
                    "name": t.name,
                    "provider": t.provider,
                    "probe": t.probe.type,
                    "remediations": [r.type for r in t.remediations],
                }
                for t in policy.targets
            ],
        }

    app.include_router(session_router(supervisor, auth))
    return app


# Module-level instance for uvicorn's "spero.api.app:app" import target.
app = create_app()
