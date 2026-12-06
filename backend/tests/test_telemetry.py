"""Tracing in the API: one SERVER span per request, SQL spans under it, and the trace id
on the response, in the error body and on the request's log lines (FR-10.1, FR-10.12).

The `spans` fixture installs an in-memory exporter behind the same RedactingSpanExporter
production uses. "No provider" cases run in a subprocess: the provider the fixture
installs cannot be removed again.
"""

import json
import logging
import re
import subprocess
import sys
import uuid
from collections.abc import AsyncGenerator
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import AsyncClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import NonRecordingSpan, SpanContext, SpanKind, TraceFlags, use_span
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.logging import TraceContextFilter
from app.core.telemetry import instrument_engine
from tests.factories import make_job
from tests.observability import get_jobs_failing_with, server_spans, sql_spans, statement_of
from tests.observability import hex_trace_id as trace_id_of

BACKEND_DIR = Path(__file__).resolve().parents[1]
TRACE_ID = re.compile(r"[0-9a-f]{32}")


async def test_a_request_is_one_server_span_with_sql_children(
    client: AsyncClient, spans: InMemorySpanExporter
) -> None:
    job = await make_job(client)
    spans.clear()

    response = await client.get(f"/jobs/{job['id']}", headers={"X-Request-ID": "req-abc"})

    assert response.status_code == 200
    (server,) = server_spans(spans)  # exactly one: FastAPI's native layer is off
    assert server.attributes["http.route"] == "/jobs/{job_id}"
    assert server.attributes["smarthire.request_id"] == "req-abc"
    assert response.headers["X-Trace-ID"] == trace_id_of(server)
    assert TRACE_ID.fullmatch(response.headers["X-Trace-ID"])

    sql = sql_spans(spans)
    assert sql, "the request ran SQL, so it has SQL spans"
    assert all(s.parent is not None and s.parent.span_id == server.context.span_id for s in sql)
    assert {trace_id_of(s) for s in spans.get_finished_spans()} == {trace_id_of(server)}
    # No FastAPI operation spans, no per-message receive/send spans: SERVER and the
    # database CLIENT spans only.
    assert {s.kind for s in spans.get_finished_spans()} == {SpanKind.SERVER, SpanKind.CLIENT}


async def test_an_error_body_carries_the_trace_id_of_its_request(
    client: AsyncClient, spans: InMemorySpanExporter, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.handler.addFilter(TraceContextFilter("smarthire-test"))
    spans.clear()

    with caplog.at_level(logging.INFO, logger="app.core.errors"):
        response = await client.get(f"/jobs/{uuid.uuid4()}")

    assert response.status_code == 404
    (server,) = server_spans(spans)
    body = response.json()["error"]
    assert body["trace_id"] == response.headers["X-Trace-ID"] == trace_id_of(server)
    # A log line written inside the request carries the same trace id (UC-43 AC2).
    (logged,) = [r for r in caplog.records if r.getMessage().startswith("domain_error")]
    assert logged.trace_id == trace_id_of(server)


async def test_a_500_carries_the_trace_id_too(
    client: AsyncClient, spans: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rendered by Starlette's outermost error middleware, which the tracing middleware
    wraps: the span is still current when the 500 body is built."""
    spans.clear()
    response = await get_jobs_failing_with(client, monkeypatch, RuntimeError("boom"))

    assert response.status_code == 500
    (server,) = server_spans(spans)
    assert response.json()["error"]["trace_id"] == trace_id_of(server)
    assert response.headers["X-Trace-ID"] == trace_id_of(server)


# --- SQL spans: every engine, once; none for an unsampled trace ----------------------------------


def _statements(spans: InMemorySpanExporter) -> list[str]:
    return [statement_of(s) for s in sql_spans(spans)]


@pytest_asyncio.fixture
async def other_engines(engine) -> AsyncGenerator[tuple[AsyncEngine, AsyncEngine]]:
    """Two more engines on the test database, made the two ways code can: through the
    name this module imported before any instrumentation (core.db's style), and through
    the module attribute, which the instrumentor would wrap. Made after the `spans`
    fixture installed the instrumentor, as F3's per-thread Celery engines are."""
    import sqlalchemy.ext.asyncio as sqlalchemy_asyncio

    by_name = create_async_engine(engine.url)
    via_module = sqlalchemy_asyncio.create_async_engine(engine.url)
    try:
        yield by_name, via_module
    finally:
        await by_name.dispose()
        await via_module.dispose()


async def test_every_engine_is_traced_once_however_it_was_created(
    spans: InMemorySpanExporter, other_engines: tuple[AsyncEngine, AsyncEngine]
) -> None:
    """None may go untraced, and none traced twice (instrument_engine twice on one)."""
    by_name, via_module = other_engines
    for extra in (by_name, via_module, by_name):
        instrument_engine(extra, force=True)
    spans.clear()

    for extra, marker in ((by_name, 101), (via_module, 202)):
        async with extra.connect() as connection:
            await connection.execute(text(f"SELECT {marker}"))

    statements = _statements(spans)
    assert statements.count("SELECT 101") == 1
    assert statements.count("SELECT 202") == 1


async def test_an_unsampled_trace_makes_no_sql_spans(
    engine,
    spans: InMemorySpanExporter,
    other_engines: tuple[AsyncEngine, AsyncEngine],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At a production ratio of 0.05-0.1 most requests are not sampled; their SQL spans
    would be dropped anyway, so none is even started (NFR-30). On every engine, however
    it was created: one from the instrumentor's wrapped factory would carry its plain
    tracer, which starts them. SQL outside any span still starts a trace of its own.

    Watched at Tracer.start_span, not at the exporter: under an unsampled parent the
    plain tracer's span is not recorded either, so the exported spans look the same
    whether the work was skipped or done and thrown away."""
    from opentelemetry.sdk.trace import Tracer

    started: list[str] = []
    start_span = Tracer.start_span

    def watched(self, name, *args, **kwargs):
        started.append(name)
        return start_span(self, name, *args, **kwargs)

    monkeypatch.setattr(Tracer, "start_span", watched)
    unsampled = NonRecordingSpan(
        SpanContext(
            trace_id=0x4BF92F3577B34DA6A3CE929D0E0E4736,
            span_id=0x00F067AA0BA902B7,
            is_remote=True,
            trace_flags=TraceFlags(TraceFlags.DEFAULT),
        )
    )
    for extra in other_engines:
        instrument_engine(extra, force=True)
    spans.clear()

    for marker, each in enumerate((engine, *other_engines)):
        started.clear()
        with use_span(unsampled):
            async with each.connect() as connection:
                await connection.execute(text(f"SELECT {303 + marker}"))
        # The pool checkout's "connect" span is the instrumentor's own, and cheap.
        assert [name for name in started if name != "connect"] == [], each
        async with each.connect() as connection:
            await connection.execute(text(f"SELECT {404 + marker}"))

    statements = _statements(spans)
    for marker in range(3):
        assert f"SELECT {303 + marker}" not in statements
        assert statements.count(f"SELECT {404 + marker}") == 1


_INSTRUMENT_FROM_THREADS = """
import json, threading, time
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from sqlalchemy.engine.base import Engine
from sqlalchemy.ext.asyncio import create_async_engine
from app.core import telemetry

# Widen the window between "not installed yet?" and "installed" as a slow first import
# would, so threads that share no lock reliably install twice.
install = SQLAlchemyInstrumentor._instrument
def slow_install(self, **kwargs):
    time.sleep(0.2)
    return install(self, **kwargs)
SQLAlchemyInstrumentor._instrument = slow_install

shared = create_async_engine("postgresql+asyncpg://u:p@127.0.0.1:9/x")
own = [create_async_engine("postgresql+asyncpg://u:p@127.0.0.1:9/x") for _ in range(4)]
barrier = threading.Barrier(4)
def first_task(engine):
    barrier.wait()
    telemetry.instrument_engine(engine, force=True)
    telemetry.instrument_engine(shared, force=True)
threads = [threading.Thread(target=first_task, args=(engine,)) for engine in own]
for thread in threads: thread.start()
for thread in threads: thread.join()

from opentelemetry.instrumentation.sqlalchemy.engine import EngineTracer
def tracers(engine):
    # Each tracer registers seven listeners, one of them before_cursor_execute.
    return sum(ref() is engine.sync_engine and event == "before_cursor_execute"
               for ref, event, _ in EngineTracer._remove_event_listener_params)
print("RESULT " + json.dumps({
    "connect_wrapped_twice": hasattr(getattr(Engine.connect, "__wrapped__", None), "__wrapped__"),
    "tracers": [tracers(engine) for engine in own],
    "shared_tracers": tracers(shared),
}))
"""


def test_engines_instrumented_from_many_threads_at_once_are_wrapped_once() -> None:
    """F3's Celery threads each make an engine on their first task, together at startup.
    Engine.connect must be wrapped once (one "connect" span per checkout), and every
    engine, a shared one too, must get exactly one tracer."""
    completed = subprocess.run(
        [sys.executable, "-c", _INSTRUMENT_FROM_THREADS],
        cwd=BACKEND_DIR,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    assert "already instrumented" not in completed.stderr
    (line,) = [x for x in completed.stdout.splitlines() if x.startswith("RESULT ")]
    result = json.loads(line.removeprefix("RESULT "))

    assert result["connect_wrapped_twice"] is False
    assert result["tracers"] == [1, 1, 1, 1]
    assert result["shared_tracers"] == 1


async def test_the_health_probes_make_no_spans_at_all(
    client: AsyncClient, spans: InMemorySpanExporter
) -> None:
    """Compose calls readiness every 10 s. Excluding only its HTTP span would still
    leave its SELECT 1 and PING as orphan traces in Jaeger. The `spans` fixture
    instruments both the engine and Redis, so either would show up here."""
    spans.clear()

    assert (await client.get("/health")).status_code == 200
    assert (await client.get("/health/ready")).status_code in (200, 503)

    assert spans.get_finished_spans() == ()


# --- no provider, and a provider whose exporter cannot reach anything ---------------------

_REQUEST_IN_A_FRESH_PROCESS = """
import asyncio, json, time, warnings
import httpx

from app.core.db import engine
from app.core import telemetry
from app.main import app
from opentelemetry import trace
from opentelemetry.sdk.trace import SpanProcessor

# Sees each span the request recorded. An unsampled span is never recorded, so the
# processor never sees it: an empty list means nothing was sampled.
class SampledFlags(SpanProcessor):
    seen = []
    def on_start(self, span, parent_context=None):
        self.seen.append(span.get_span_context().trace_flags.sampled)

# The ASGI lifespan, as uvicorn drives it: FastAPI configures its native telemetry
# (an OpenTelemetry LoggerProvider among it, if switched on) only here.
async def lifespan(phase, to_app, from_app):
    await to_app.put({"type": "lifespan." + phase})
    sent = await asyncio.wait_for(from_app.get(), timeout=30)
    assert sent["type"] == "lifespan." + phase + ".complete", sent

def logger_provider():
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        from opentelemetry._logs import get_logger_provider
    return type(get_logger_provider()).__name__

async def main():
    provider = trace.get_tracer_provider()
    if hasattr(provider, "add_span_processor"):
        provider.add_span_processor(SampledFlags())
    to_app, from_app = asyncio.Queue(), asyncio.Queue()
    server = asyncio.create_task(
        app({"type": "lifespan", "asgi": {"version": "3.0"}, "state": {}}, to_app.get, from_app.put)
    )
    await lifespan("startup", to_app, from_app)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        started = time.perf_counter()
        response = await client.get("/no-such-route")
        elapsed = time.perf_counter() - started
    await lifespan("shutdown", to_app, from_app)
    await server
    result = {
        "status": response.status_code,
        "body": response.json(),
        "trace_header": response.headers.get("X-Trace-ID"),
        "elapsed": elapsed,
        "provider": type(provider).__name__,
        "sampled": any(SampledFlags.seen),
        # The API's own engine — not a test engine — has a SQL tracer (main.py, at import).
        "sql_tracer": telemetry._has_sql_tracer(engine),
        "logger_provider": logger_provider(),
    }
    sampler = getattr(provider, "sampler", None)
    if sampler is not None:
        result["sampler"] = sampler.get_description()
        processor = provider._active_span_processor._span_processors[0]  # the exporter's
        batch = processor._batch_processor
        result["batch"] = [
            batch._max_queue_size, batch._max_export_batch_size, batch._schedule_delay_millis
        ]
        # The chain production really installs, not a test's copy of it: the redaction
        # tests only prove RedactingSpanExporter works, not that it sits in front of OTLP.
        result["exporter"] = type(batch._exporter).__name__
        result["inner_exporter"] = type(batch._exporter._inner).__name__
        result["endpoint"] = batch._exporter._inner._endpoint
        result["service_name"] = provider.resource.attributes["service.name"]
        from opentelemetry.instrumentation.redis import RedisInstrumentor
        result["redis_instrumented"] = RedisInstrumentor().is_instrumented_by_opentelemetry
    print("RESULT " + json.dumps(result))

asyncio.run(main())
"""


def _run_fresh_process(**env: str) -> dict:
    import os

    completed = subprocess.run(
        [sys.executable, "-c", _REQUEST_IN_A_FRESH_PROCESS],
        cwd=BACKEND_DIR,
        env={
            **os.environ,
            "METRICS_PORT": "0",
            "TEMPORAL_METRICS_PORT": "0",
            # What would make FastAPI's native telemetry install an OpenTelemetry
            # LoggerProvider at lifespan startup, were main.py not switching it off.
            "FASTAPI_OTEL_AUTO_CONFIGURE": "true",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:9",
            **env,
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    (line,) = [x for x in completed.stdout.splitlines() if x.startswith("RESULT ")]
    return json.loads(line.removeprefix("RESULT "))


def test_with_tracing_off_there_is_no_trace_id() -> None:
    result = _run_fresh_process(OTEL_ENABLED="false")

    assert result["status"] == 404
    assert result["body"]["error"]["trace_id"] is None
    assert result["trace_header"] is None
    assert result["provider"] == "ProxyTracerProvider"  # never installed
    assert result["sql_tracer"] is False


def test_an_unreachable_collector_does_not_slow_or_break_requests() -> None:
    """FR-10.11: spans are exported from a background thread; with nothing listening,
    the request answers as usual. Sampling 1.0, so the span really is queued for an
    export that cannot succeed. Also checks the exporter's bounded queue (NFR-31)."""
    result = _run_fresh_process(
        OTEL_ENABLED="true",
        OTEL_EXPORTER_OTLP_ENDPOINT="http://127.0.0.1:9",
        OTEL_TRACES_SAMPLER_ARG="1.0",
    )

    assert result["status"] == 404
    assert result["sampled"] is True
    assert TRACE_ID.fullmatch(result["body"]["error"]["trace_id"])
    assert result["trace_header"] == result["body"]["error"]["trace_id"]
    assert result["elapsed"] < 2
    assert result["batch"] == [2048, 512, 2000]
    assert result["sql_tracer"] is True  # UC-43 AC1: the API's own SQL reaches Jaeger
    # FR-10.8: every span leaves through the redacting exporter, to the collector's
    # traces path; Jaeger finds the API under its service name; Redis calls are traced.
    assert result["exporter"] == "RedactingSpanExporter"
    assert result["inner_exporter"] == "OTLPSpanExporter"
    assert result["endpoint"] == "http://127.0.0.1:9/v1/traces"
    assert result["service_name"] == "smarthire-api"
    assert result["redis_instrumented"] is True


def test_no_opentelemetry_logger_provider_is_installed() -> None:
    """Logs stay on stdout. FastAPI's native telemetry would otherwise ship validation
    failures, submitted values included, as OpenTelemetry logs.

    FastAPI installs that LoggerProvider at lifespan startup when `logs` and
    `auto_configure` are on and an OTLP endpoint is set. The configuration is asserted
    directly: with the pinned versions (FastAPI 0.162, opentelemetry-api 1.46) FastAPI
    looks for the API's proxy provider under its old module name and gives up with a
    warning, so the behaviour alone could not fail today. The fresh process (endpoint
    and FASTAPI_OTEL_AUTO_CONFIGURE set, lifespan run) checks the outcome too, for the
    version that fixes that. `_telemetry` is private; pinned like `route_template`."""
    from app.main import app

    assert app._telemetry["logs"] is False
    assert app._telemetry["auto_configure"] is False

    result = _run_fresh_process(OTEL_ENABLED="true", OTEL_TRACES_SAMPLER_ARG="0.0")
    assert result["logger_provider"] != "LoggerProvider"


def test_an_unsampled_request_still_has_a_trace_id() -> None:
    """The contract (docs/OBSERVABILITY.md §2): with tracing on, every request has a
    trace id — in the body, the header and every log line, so api and worker lines
    still correlate — but Jaeger only holds the sampled ones. Ratio 0 samples nothing.
    Also checks the configured sampler (FR-10.4)."""
    result = _run_fresh_process(
        OTEL_ENABLED="true",
        OTEL_EXPORTER_OTLP_ENDPOINT="http://127.0.0.1:9",
        OTEL_TRACES_SAMPLER_ARG="0.0",
    )

    assert result["status"] == 404
    assert result["sampled"] is False
    assert TRACE_ID.fullmatch(result["body"]["error"]["trace_id"])
    assert result["trace_header"] == result["body"]["error"]["trace_id"]
    assert result["sampler"].startswith("ParentBased{root:TraceIdRatioBased{0.0}")
