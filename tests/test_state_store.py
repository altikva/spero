# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-28
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Tests for running in a directory where the default store cannot be created.

"""Tests for running in a directory where the default store cannot be created."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from spero.config import Settings, settings
from spero.core.policy import load_policy_str
from spero.core.stop import MemoryStopStore
from spero.store.state import StoreUnavailable, open_state_store

POLICY = """
version: 1
targets:
  - name: web
    probe: {type: http, params: {url: "http://127.0.0.1:9/"}}
"""
DEPLOYMENT = Path(__file__).parent.parent / "deploy/k8s/base/deployment.yaml"


@pytest.fixture
def unwritable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A working directory where `spero.db` cannot be opened, even by root."""
    (tmp_path / "spero.db").mkdir()
    monkeypatch.chdir(tmp_path)
    default = Settings.model_fields["database_url"].default
    monkeypatch.setattr(settings, "database_url", default)
    return tmp_path


def _serve(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[object, list[FastAPI]]:
    from spero.cli import app

    policy = tmp_path / "policy.yaml"
    policy.write_text(POLICY)
    served: list[FastAPI] = []
    monkeypatch.setattr("uvicorn.run", lambda api, **_kw: served.append(api))
    return CliRunner().invoke(app, ["serve", "--policy", str(policy)]), served


def test_serve_starts_without_a_store(
    unwritable: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    result, served = _serve(unwritable, monkeypatch)
    assert result.exit_code == 0, result.output  # type: ignore[attr-defined]
    assert "SPERO_DATABASE_URL" in caplog.text
    with TestClient(served[0]) as client:
        assert client.post("/targets/web/stop", json={}).status_code == 200
        assert client.get("/status").json()["targets"][0]["stopped"] is True


def test_serve_refuses_a_configured_store_that_fails(
    unwritable: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{unwritable}/missing/spero.db")
    result, served = _serve(unwritable, monkeypatch)
    assert result.exit_code == 1  # type: ignore[attr-defined]
    assert "SPERO_DATABASE_URL" in result.stderr  # type: ignore[attr-defined]
    assert served == []


def test_state_store_is_used_when_it_opens(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{tmp_path / 'spero.db'}")
    assert open_state_store().engine is not None
    assert (tmp_path / "spero.db").is_file()


async def test_top_starts_without_a_store(
    unwritable: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from spero import dashboard

    async def leave(events: list[asyncio.Event], timeout: float | None) -> None:
        events[0].set()

    monkeypatch.setattr(dashboard, "_wait_first", leave)
    await dashboard.run_top(load_policy_str(POLICY), interval=999, store=False)
    with pytest.raises(StoreUnavailable):
        await dashboard.run_top(load_policy_str(POLICY), interval=999, store=True)


def test_top_app_starts_without_a_store(unwritable: Path) -> None:
    pytest.importorskip("textual")
    from spero.tui import SperoTopApp

    app = SperoTopApp(load_policy_str(POLICY), interval=999, store=False)
    assert isinstance(app.engine.stop_store, MemoryStopStore)
    with pytest.raises(StoreUnavailable):
        SperoTopApp(load_policy_str(POLICY), interval=999, store=True)


def test_manifest_store_is_on_a_writable_volume() -> None:
    pod = yaml.safe_load(DEPLOYMENT.read_text())["spec"]["template"]["spec"]
    container = pod["containers"][0]
    env = {e["name"]: e.get("value") for e in container["env"]}
    prefix, path = env["SPERO_DATABASE_URL"].split("sqlite:///")
    assert prefix == ""
    scratch = {v["name"] for v in pod["volumes"] if "emptyDir" in v}
    writable = [m["mountPath"] for m in container["volumeMounts"] if m["name"] in scratch]
    assert any(Path(path).is_relative_to(mount) for mount in writable)
