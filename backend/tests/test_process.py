"""How every process wires up observability: run_process (the shared start and stop of
long-running background processes), the Temporal worker and the API's lifespan, and the
rule that command-line tools never start a metrics server.

Each wiring step is a single line whose loss no other test notices: without the metrics
server the Prometheus target goes DOWN, without the SQL tracer the process's statements
vanish from Jaeger. The real engine's SQL tracer is checked in a fresh process in
tests/test_telemetry.py."""

import ast
import asyncio
from pathlib import Path

import pytest

from app.core import process
from app.core.config import settings

APP_DIR = Path(__file__).resolve().parents[1] / "app"


class FakeEngine:
    def __init__(self) -> None:
        self.disposed = 0

    async def dispose(self) -> None:
        self.disposed += 1


@pytest.fixture
def quiet_process(monkeypatch: pytest.MonkeyPatch) -> dict:
    """run_process with its process-wide side effects recorded instead of applied:
    replacing the root log handlers would take pytest's capture away for the session.
    The ports are Compose's, not the tests' 0: with every port 0, a process that bound
    the Temporal runtime's port (or a hard-coded 0) would still pass."""
    calls: dict = {"engine": FakeEngine()}
    monkeypatch.setattr(settings, "metrics_port", 9464)
    monkeypatch.setattr(settings, "temporal_metrics_port", 9465)
    monkeypatch.setattr(process, "engine", calls["engine"])
    monkeypatch.setattr(
        process, "configure_logging", lambda level, *, service: calls.update(logging=service)
    )
    monkeypatch.setattr(process, "configure_telemetry", lambda s: calls.update(telemetry=s))
    monkeypatch.setattr(process, "instrument_engine", lambda e: calls.update(instrumented=e))
    monkeypatch.setattr(process, "start_metrics_server", lambda p: calls.update(metrics=p))
    monkeypatch.setattr(process, "register_pool_gauges", lambda e: calls.update(gauges=e))
    return calls


def test_main_runs_once_and_the_engine_is_disposed(quiet_process: dict) -> None:
    runs: list[asyncio.Event] = []

    async def main(stop: asyncio.Event) -> None:
        runs.append(stop)

    process.run_process(main, service="smarthire-test")

    assert len(runs) == 1 and isinstance(runs[0], asyncio.Event)
    assert quiet_process["engine"].disposed == 1
    assert quiet_process["logging"] == quiet_process["telemetry"] == "smarthire-test"
    assert quiet_process["instrumented"] is quiet_process["engine"]
    assert quiet_process["gauges"] is quiet_process["engine"]
    assert quiet_process["metrics"] == 9464


def test_the_engine_is_disposed_even_when_main_fails(quiet_process: dict) -> None:
    async def main(stop: asyncio.Event) -> None:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        process.run_process(main, service="smarthire-test")

    assert quiet_process["engine"].disposed == 1


class Started(Exception):
    """Stops worker.main right after its observability steps, before it needs Temporal."""


def test_the_worker_starts_logging_tracing_and_metrics(
    quiet_process: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import worker

    async def connect() -> None:
        raise Started

    monkeypatch.setattr(worker, "connect", connect)
    with pytest.raises(Started):
        asyncio.run(worker.main())

    assert quiet_process["logging"] == quiet_process["telemetry"] == "smarthire-worker"
    assert quiet_process["instrumented"] is quiet_process["engine"]
    assert quiet_process["gauges"] is quiet_process["engine"]
    # Its own server on METRICS_PORT; 9465 belongs to the Temporal runtime's exporter.
    assert quiet_process["metrics"] == 9464


async def test_the_api_lifespan_starts_the_metrics_server_on_the_shared_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In the lifespan, not at import (uvicorn --reload imports the app in its supervisor
    too); the import-time steps are checked in a fresh process (test_telemetry.py)."""
    from sqlalchemy.ext.asyncio import AsyncEngine

    from app import main
    from app.core import db

    calls: dict = {}
    monkeypatch.setattr(settings, "metrics_port", 9464)
    monkeypatch.setattr(main, "start_metrics_server", lambda port: calls.update(metrics=port))
    monkeypatch.setattr(main, "register_pool_gauges", lambda e: calls.update(gauges=e))

    async def nothing(*args) -> None:
        return None

    # Shutdown would close shared clients other tests' event loops opened.
    monkeypatch.setattr(AsyncEngine, "dispose", nothing)
    monkeypatch.setattr(main, "close_temporal_client", nothing)
    monkeypatch.setattr(main, "close_redis", nothing)

    async with main.app.router.lifespan_context(main.app):
        assert calls == {"metrics": 9464, "gauges": db.engine}


FORBIDDEN = {"start_metrics_server", "run_process", "start_observability"}


def _imported_names(source: str) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom):
            names.update(alias.name for alias in node.names)
            if node.module in ("app.core.process",):
                names.add("run_process")
        elif isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
    return names


def test_no_command_line_tool_starts_a_metrics_server() -> None:
    """A CLI runs with `docker compose exec` inside a container whose METRICS_PORT the
    long-running process already holds: binding it would fail, or worse, succeed after
    a restart and leave the real process without metrics."""
    clis = sorted(APP_DIR.rglob("cli.py"))
    assert clis, "app/auth/cli.py at least"
    for cli in clis:
        used = _imported_names(cli.read_text(encoding="utf-8")) & FORBIDDEN
        assert not used, f"{cli.relative_to(APP_DIR.parent)} uses {sorted(used)}"
