"""Tracing: one request, one trace, from the API through Temporal to the worker's SQL.

Tracing is off for the rest of the suite. The `spans` fixture turns it on for one test,
collecting finished spans in memory instead of sending them to Jaeger, so none of these
need a Jaeger running.
"""

import logging
import uuid
from collections.abc import Callable

import pytest
from httpx import AsyncClient
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from temporalio.client import Client
from temporalio.contrib.opentelemetry import TracingInterceptor

from app.core import telemetry
from app.core.config import settings
from app.core.logging import CorrelationFilter
from app.core.telemetry import configure_tracing, current_trace_id, trace_queries
from app.core.temporal import close_temporal_client, get_temporal_client
from app.main import app
from app.publishing.workflow import PublishJobInput, PublishJobWorkflow
from app.worker import build_worker, connect
from tests.factories import make_job

Spans = Callable[[], list[ReadableSpan]]


@pytest.fixture(scope="module")
def exported() -> InMemorySpanExporter:
    return InMemorySpanExporter()


@pytest.fixture(scope="module")
def provider(engine: AsyncEngine, exported: InMemorySpanExporter) -> TracerProvider:
    """Handed to each library rather than set globally: OpenTelemetry lets a process set
    its global provider once, so it could never be switched off again. The engine keeps
    its listeners after this module, but they do nothing outside a trace."""
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exported))
    trace_queries(engine, provider)
    return provider


@pytest.fixture
def spans(
    provider: TracerProvider, exported: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> Spans:
    """Tracing on, for one test. Returns a function that lists the finished spans."""
    exported.clear()
    monkeypatch.setitem(app._telemetry, "tracer_provider", provider)
    return lambda: list(exported.get_finished_spans())


def _server_spans(spans: list[ReadableSpan]) -> list[ReadableSpan]:
    return [span for span in spans if span.kind is SpanKind.SERVER]


def _sql_spans(spans: list[ReadableSpan]) -> list[ReadableSpan]:
    return [span for span in spans if span.name.startswith("SQL ")]


def _trace_ids(spans: list[ReadableSpan]) -> set[int]:
    return {span.context.trace_id for span in spans}


async def test_a_request_is_one_trace_with_its_queries_inside(
    client: AsyncClient, spans: Spans
) -> None:
    await client.get(f"/jobs/{uuid.uuid4()}")

    [request] = _server_spans(spans())
    queries = _sql_spans(spans())
    assert request.name == "GET /jobs/{job_id}"
    assert queries
    assert all(query.parent.span_id == request.context.span_id for query in queries)
    assert len(_trace_ids(spans())) == 1


async def test_an_error_names_the_trace_it_happened_in(client: AsyncClient, spans: Spans) -> None:
    response = await client.get(f"/jobs/{uuid.uuid4()}")

    [request] = _server_spans(spans())
    assert response.status_code == 404
    assert response.json()["error"]["trace_id"] == f"{request.context.trace_id:032x}"


def test_log_lines_carry_the_trace_id(provider: TracerProvider) -> None:
    def logged_trace_id() -> str:
        record = logging.makeLogRecord({"msg": "hello"})
        CorrelationFilter().filter(record)
        return record.trace_id

    with provider.get_tracer("test").start_as_current_span("work") as span:
        assert logged_trace_id() == f"{span.get_span_context().trace_id:032x}"
    assert logged_trace_id() == "-"


async def test_health_probes_are_not_traced(client: AsyncClient, spans: Spans) -> None:
    """They run every 10 seconds; their queries must not become traces either."""
    await client.get("/health")
    ready = await client.get("/health/ready")

    assert ready.json()["database"] == "reachable"
    assert spans() == []


async def test_sql_is_recorded_without_its_values(client: AsyncClient, spans: Spans) -> None:
    await client.get("/candidates", params={"search": "sara.private"})

    statements = [str(span.attributes["db.query.text"]) for span in _sql_spans(spans())]
    assert any("ILIKE $" in statement for statement in statements)
    assert "sara.private" not in "".join(statements)


async def test_a_failed_query_ends_its_span_as_an_error(
    session: AsyncSession, provider: TracerProvider, spans: Spans
) -> None:
    with provider.get_tracer("test").start_as_current_span("work"):
        with pytest.raises(DBAPIError):
            await session.execute(text("SELECT 1 / 0"))

    [query] = _sql_spans(spans())
    assert query.status.status_code is StatusCode.ERROR
    assert query.attributes["error.type"]


async def test_a_workflow_joins_the_trace_of_the_request_that_started_it(
    client: AsyncClient,
    engine: AsyncEngine,
    provider: TracerProvider,
    spans: Spans,
    temporal: Client,
) -> None:
    """The heart of it: context crosses the process boundary in the workflow's headers,
    so the worker's activities and queries land in the caller's trace.

    The worker starts outside the span. Started inside it, its tasks would inherit the
    trace in memory, and this would pass without any headers."""
    job = await make_job(client, publish=False)
    config = temporal.config()
    config["interceptors"] = [TracingInterceptor(provider.get_tracer("temporal"))]
    traced = Client(**config)
    task_queue = f"test-tracing-{uuid.uuid4()}"

    async with build_worker(traced, task_queue, async_sessionmaker(engine, expire_on_commit=False)):
        with provider.get_tracer("test").start_as_current_span("the request") as request:
            await traced.execute_workflow(
                PublishJobWorkflow.run,
                PublishJobInput(job_id=job["id"], max_attempts=1),
                id=f"test-tracing-{uuid.uuid4()}",
                task_queue=task_queue,
            )

    trace_id = request.get_span_context().trace_id
    inside = [span for span in spans() if span.context.trace_id == trace_id]
    names = [span.name for span in inside]
    assert names.count("StartWorkflow:PublishJob") == 1
    assert names.count("RunWorkflow:PublishJob") == 1  # twice = interceptor added twice
    activities = {s.context.span_id for s in inside if s.name.startswith("RunActivity:")}
    assert activities
    assert any(query.parent.span_id in activities for query in _sql_spans(inside))


async def test_the_api_and_the_worker_connect_with_one_interceptor(temporal: Client) -> None:
    """The two real clients. Without it they would each trace alone; twice, every span
    would be doubled. (`temporal` is here to skip when there is no server.)"""
    try:
        clients = [await get_temporal_client(), await connect(attempts=1)]
    finally:
        await close_temporal_client()

    for client in clients:
        assert [type(i) for i in client.config()["interceptors"]] == [TracingInterceptor]


def test_with_tracing_on_the_process_sends_its_spans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real set-up, with only the network end replaced. It never connects."""
    sent = InMemorySpanExporter()
    installed: list[TracerProvider] = []
    monkeypatch.setattr(telemetry, "OTLPSpanExporter", lambda **_: sent)
    monkeypatch.setattr(trace, "set_tracer_provider", installed.append)
    monkeypatch.setattr(settings, "tracing_enabled", True)
    monkeypatch.setattr(settings, "tracing_sample_ratio", 1.0)
    engine = create_async_engine(settings.database_url)

    configure_tracing("smarthire-test", engine)
    [provider] = installed
    provider.get_tracer("test").start_span("work").end()
    provider.shutdown()  # sends what is still queued

    [span] = sent.get_finished_spans()
    assert span.resource.attributes["service.name"] == "smarthire-test"
    assert list(engine.sync_engine.dispatch.before_cursor_execute)  # queries are traced


async def test_with_tracing_off_nothing_is_set_up(
    client: AsyncClient, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "tracing_enabled", False)
    before = trace.get_tracer_provider()

    configure_tracing("smarthire-test", engine)
    response = await client.get(f"/jobs/{uuid.uuid4()}")

    assert trace.get_tracer_provider() is before
    assert current_trace_id() is None
    assert response.json()["error"]["trace_id"] is None
    assert response.json()["error"]["request_id"]
