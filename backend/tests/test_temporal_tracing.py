"""One trace from the HTTP request, through Temporal, into the worker's activities and
their SQL (UC-43 AC1/AC2), on a real Temporal server.

The request goes through the real TemporalJobPublisher / TemporalApplicationProcessor
on the API's own client (app.core.temporal.get_temporal_client), and a real worker —
built by app/worker.py, on the client app.worker.connect() makes — runs the workflow on
a private task queue against the test database. Deleting the tracing interceptor from
either production client fails these tests. Skips (or fails, with
--require-infra) when Temporal is unreachable.
"""

import asyncio
import logging
import uuid
from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio
from httpx import AsyncClient
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy.ext.asyncio import async_sessionmaker
from temporalio.client import Client
from temporalio.contrib.opentelemetry import TracingInterceptor

from app import worker as worker_module
from app.applications import processor as processor_module
from app.applications.processor import TemporalApplicationProcessor, get_application_processor
from app.core.config import settings
from app.core.logging import TraceContextFilter
from app.main import app
from app.publishing import publisher as publisher_module
from app.publishing.publisher import TemporalJobPublisher, get_job_publisher
from app.worker import build_worker
from tests.factories import apply, make_candidate, make_job
from tests.infra import infra_unavailable
from tests.observability import in_trace, server_span, sql_spans


@pytest_asyncio.fixture
async def worker_client(request: pytest.FixtureRequest, traced_temporal: Client) -> Client:
    """The worker's own client, from app.worker.connect() — the production wiring. (The
    API's client is lazy, and the SDK refuses a lazy client for a worker.) Requested
    after `traced_temporal`, which has already skipped if the server is down."""
    try:
        return await asyncio.wait_for(worker_module.connect(attempts=1), timeout=10)
    except Exception as exc:  # noqa: BLE001 - any failure means "no server to test against"
        infra_unavailable(request.config, "temporal", f"worker connect: {type(exc).__name__}")


@pytest_asyncio.fixture
async def traced_worker(
    engine,
    client: AsyncClient,
    traced_temporal: Client,
    worker_client: Client,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[Client]:
    """The API's workflow starters on the API's own tracing client, and a worker — on the
    worker's own client — polling a private task queue, never the Compose worker's."""
    queue = f"test-tracing-{uuid.uuid4()}"
    monkeypatch.setattr(settings, "temporal_task_queue", queue)
    # After `client` set its inline fakes; `client` clears every override at teardown.
    app.dependency_overrides[get_job_publisher] = lambda: TemporalJobPublisher(traced_temporal)
    app.dependency_overrides[get_application_processor] = lambda: TemporalApplicationProcessor(
        traced_temporal
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with build_worker(worker_client, queue, sessions):
        yield traced_temporal


def assert_sql_under_activities(trace: list[ReadableSpan]) -> None:
    activity_ids = {s.context.span_id for s in trace if s.name.startswith("RunActivity:")}
    assert any(s.parent is not None and s.parent.span_id in activity_ids for s in sql_spans(trace))


async def test_publishing_is_one_trace_from_request_to_activity_sql(
    client: AsyncClient,
    traced_worker: Client,
    spans: InMemorySpanExporter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    job = await make_job(client, publish=False)
    spans.clear()
    caplog.handler.addFilter(TraceContextFilter("smarthire-test"))

    with caplog.at_level(logging.INFO, logger="app.publishing.activities"):
        response = await client.post(f"/jobs/{job['id']}/publish")
        assert response.status_code == 202
        handle = traced_worker.get_workflow_handle(
            publisher_module.workflow_id_for(uuid.UUID(job["id"]))
        )
        result = await handle.result()

    assert result["published"] is True
    server = server_span(spans, "/jobs/{job_id}/publish")
    trace = in_trace(spans.get_finished_spans(), server.context.trace_id)
    names = [s.name for s in trace]
    assert "StartWorkflow:PublishJob" in names
    assert "RunWorkflow:PublishJob" in names
    for step in ("extract_skills_and_keywords", "store_job_content"):
        assert f"RunActivity:{step}" in names
    # Exactly once: a tracing interceptor on both the client and the worker would
    # record every activity twice.
    assert names.count("RunActivity:mark_job_published") == 1
    assert_sql_under_activities(trace)
    assert response.headers["X-Trace-ID"] == format(server.context.trace_id, "032x")

    # The worker's log line carries the request's trace id (UC-43 AC2).
    (marked,) = [r for r in caplog.records if r.getMessage().startswith("job_mark_published")]
    assert marked.trace_id == response.headers["X-Trace-ID"]


async def test_applying_is_one_trace_from_request_to_scoring(
    client: AsyncClient, traced_worker: Client, spans: InMemorySpanExporter
) -> None:
    job = await make_job(client, publish=False)
    await client.post(f"/jobs/{job['id']}/publish")
    await traced_worker.get_workflow_handle(
        publisher_module.workflow_id_for(uuid.UUID(job["id"]))
    ).result()
    candidate = await make_candidate(client)
    spans.clear()

    response = await apply(client, job, candidate)
    assert response.status_code == 201
    application_id = uuid.UUID(response.json()["id"])
    await traced_worker.get_workflow_handle(
        processor_module.workflow_id_for(application_id)
    ).result()

    server = server_span(spans, "/jobs/{job_id}/applications")
    trace = in_trace(spans.get_finished_spans(), server.context.trace_id)
    names = [s.name for s in trace]
    assert "StartWorkflow:ProcessApplication" in names
    assert names.count("RunActivity:score_application") == 1
    assert_sql_under_activities(trace)


async def test_a_worker_adds_tracing_only_when_its_client_has_none(
    temporal: Client, worker_client: Client
) -> None:
    """The Worker prepends the client's interceptors itself; adding another would
    duplicate every span. A plain client still gets one."""
    plain = build_worker(temporal, f"test-unused-{uuid.uuid4()}")
    traced = build_worker(worker_client, f"test-unused-{uuid.uuid4()}")

    assert [type(i) for i in plain.config()["interceptors"]] == [TracingInterceptor]
    assert traced.config()["interceptors"] == []


# --- the production clients carry the interceptor (no server needed) ----------------------------


def _capture_connect(monkeypatch: pytest.MonkeyPatch, module) -> dict:
    """Replaces Client.connect as `module` sees it; returns the kwargs it is called with."""
    captured: dict = {}

    async def fake_connect(*args, **kwargs):
        captured.update(kwargs)
        return "client"

    monkeypatch.setattr(module.Client, "connect", fake_connect)
    return captured


async def test_the_api_client_traces(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without it, publishing and applying lose their StartWorkflow span and the worker's
    spans start a trace of their own (UC-43 AC1, FR-10.2)."""
    from app.core import temporal

    monkeypatch.setattr(temporal, "_client", None)
    captured = _capture_connect(monkeypatch, temporal)

    assert await temporal.get_temporal_client() == "client"
    assert [type(i) for i in captured["interceptors"]] == [TracingInterceptor]


async def test_the_worker_client_traces_and_serves_temporal_metrics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import worker

    runtime = object()
    monkeypatch.setattr(worker, "_metrics_runtime", lambda: runtime)
    captured = _capture_connect(monkeypatch, worker)

    assert await worker.connect() == "client"
    assert [type(i) for i in captured["interceptors"]] == [TracingInterceptor]
    assert captured["runtime"] is runtime  # TEMPORAL_METRICS_PORT > 0

    monkeypatch.setattr(worker, "_metrics_runtime", lambda: None)
    captured.clear()
    await worker.connect()
    assert "runtime" not in captured  # the SDK's default runtime when metrics are off
