"""Observability edge cases and failure modes (F1 QA): the paths the main telemetry,
metrics and redaction tests do not walk.

- every error shape (401, 413, 422, 500) carries the trace id, each header once;
- a malformed incoming request id never reaches a span; concurrent requests keep their
  own trace ids;
- the span exporter's redaction, unit by unit, including its fail-closed path;
- trace context carriers (the F2 outbox and Kafka headers build on them);
- business counters on the paths that must not count (no-ops, refusals) and on the
  ones not covered elsewhere (withdraw, publish failure, reuse, password change,
  deactivated sign-in);
- "tracing / metrics must never break the product": a taken metrics port, a Temporal
  metrics runtime that cannot bind, tracing disabled or configured twice.
"""

import asyncio
import json
import logging
import uuid
from collections.abc import Iterator

import pytest
from httpx import ASGITransport, AsyncClient
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import Status, StatusCode
from prometheus_client import REGISTRY
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.auth.models import User
from app.core import metrics as metrics_module
from app.core import telemetry
from app.core.config import settings
from app.core.logging import JsonFormatter, TraceContextFilter, _request_id
from app.core.metrics import register_pool_gauges, start_metrics_server
from app.core.telemetry import (
    RedactingSpanExporter,
    current_span_id,
    current_trace_id,
    extract_context,
    inject_context,
)
from app.main import app
from tests.conftest import bearer
from tests.factories import TEST_PASSWORD, apply, make_candidate, make_job
from tests.observability import (
    REQUEST_ID_HEADER,
    TRACE_ID_HEADER,
    get_jobs_failing_with,
    hex_trace_id,
    sample,
    server_spans,
)

# --- every error shape carries the trace id ------------------------------------------------


def _assert_error_carries_its_trace(response, spans: InMemorySpanExporter) -> None:
    (server,) = server_spans(spans)
    body = response.json()["error"]
    assert body["trace_id"] == hex_trace_id(server)
    # Exactly once each: core.errors adds them, RequestContextMiddleware must not again.
    assert response.headers.get_list(TRACE_ID_HEADER) == [body["trace_id"]]
    assert response.headers.get_list(REQUEST_ID_HEADER) == [body["request_id"]]


async def test_a_401_carries_the_trace_id(
    anonymous: AsyncClient, spans: InMemorySpanExporter
) -> None:
    spans.clear()
    response = await anonymous.get("/candidates")

    assert response.status_code == 401
    _assert_error_carries_its_trace(response, spans)


async def test_a_422_carries_the_trace_id(client: AsyncClient, spans: InMemorySpanExporter) -> None:
    spans.clear()
    response = await client.post("/jobs", json={"title": ""})

    assert response.status_code == 422
    _assert_error_carries_its_trace(response, spans)


async def test_a_413_refused_before_routing_carries_the_trace_id(
    client: AsyncClient, spans: InMemorySpanExporter
) -> None:
    """BodySizeLimitMiddleware answers before any route runs; the server span (the
    outermost layer) is already current, so the envelope still gets the trace id."""
    spans.clear()
    response = await client.post(
        "/jobs",
        content=b"x" * (settings.max_request_bytes + 1),
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 413
    _assert_error_carries_its_trace(response, spans)


async def test_a_404_has_each_id_header_exactly_once(
    client: AsyncClient, spans: InMemorySpanExporter
) -> None:
    spans.clear()
    response = await client.get(f"/jobs/{uuid.uuid4()}")

    assert response.status_code == 404
    _assert_error_carries_its_trace(response, spans)


async def test_a_success_has_each_id_header_exactly_once(
    client: AsyncClient, spans: InMemorySpanExporter
) -> None:
    spans.clear()
    response = await client.get("/jobs")

    assert response.status_code == 200
    (server,) = server_spans(spans)
    assert response.headers.get_list(TRACE_ID_HEADER) == [hex_trace_id(server)]
    assert len(response.headers.get_list(REQUEST_ID_HEADER)) == 1


# --- request ids and concurrency --------------------------------------------------------------


@pytest.mark.parametrize("incoming", ["has spaces", "x" * 129, "semi;colon", "ünïcode"])
async def test_a_malformed_request_id_is_replaced_before_it_reaches_the_span(
    client: AsyncClient, spans: InMemorySpanExporter, incoming: str
) -> None:
    spans.clear()
    response = await client.get("/jobs", headers={REQUEST_ID_HEADER: incoming.encode("utf-8")})

    assert response.status_code == 200
    issued = response.headers[REQUEST_ID_HEADER]
    assert issued != incoming
    assert len(issued) == 32 and int(issued, 16) >= 0
    (server,) = server_spans(spans)
    assert server.attributes["smarthire.request_id"] == issued


async def test_concurrent_requests_keep_their_own_trace_ids(
    client: AsyncClient, spans: InMemorySpanExporter
) -> None:
    """Each request runs in its own task with its own context: no trace id, request id
    or log field leaks from one interleaved request into another."""
    job = await make_job(client)
    spans.clear()
    ids = [f"conc-{i}" for i in range(8)]

    responses = await asyncio.gather(
        *(client.get(f"/jobs/{job['id']}", headers={REQUEST_ID_HEADER: rid}) for rid in ids)
    )

    by_request_id = {s.attributes["smarthire.request_id"]: s for s in server_spans(spans)}
    assert set(by_request_id) == set(ids)
    for rid, response in zip(ids, responses, strict=True):
        assert response.status_code == 200
        assert response.headers[REQUEST_ID_HEADER] == rid
        assert response.headers[TRACE_ID_HEADER] == hex_trace_id(by_request_id[rid])
    assert len({r.headers[TRACE_ID_HEADER] for r in responses}) == len(ids)
    # Every SQL span sits in the trace of the request that ran it.
    traces = {s.context.trace_id for s in by_request_id.values()}
    assert {s.context.trace_id for s in spans.get_finished_spans()} == traces


# --- a 500 whose exception message holds personal data ---------------------------------------


async def test_an_unhandled_error_leaks_no_address_into_spans_or_logs(
    client: AsyncClient,
    spans: InMemorySpanExporter,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = RuntimeError("no mailbox for jane.doe@example.com\nDETAIL:  Key (email)=(x@y.io)")
    caplog.handler.addFilter(TraceContextFilter("smarthire-test"))
    spans.clear()
    with caplog.at_level(logging.ERROR, logger="app.core.errors"):
        response = await get_jobs_failing_with(client, monkeypatch, error)

    assert response.status_code == 500
    assert "jane" not in response.text  # the body never echoes the exception
    texts: list[str] = []
    for span in spans.get_finished_spans():
        texts.append(span.status.description or "")
        texts.extend(str(v) for v in (span.attributes or {}).values())
        for event in span.events:
            texts.extend(str(v) for v in (event.attributes or {}).values())
    joined = "\n".join(texts)
    assert "RuntimeError" in joined, "the exception was recorded on a span"
    assert "jane.doe@example.com" not in joined
    assert "x@y.io" not in joined
    assert "Key (email)" not in joined

    (logged,) = [r for r in caplog.records if r.getMessage().startswith("unhandled_error")]
    line = JsonFormatter().format(logged)
    assert "jane.doe@example.com" not in line
    assert "j***@example.com" in json.loads(line)["exc_info"]
    assert json.loads(line)["trace_id"] == response.json()["error"]["trace_id"]


# --- RedactingSpanExporter, unit by unit -------------------------------------------------------


@pytest.fixture
def redacting() -> Iterator[tuple[trace.Tracer, InMemorySpanExporter]]:
    """A private provider (never the global one) behind the production exporter chain."""
    memory = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(RedactingSpanExporter(memory)))
    yield provider.get_tracer("tests.redaction"), memory
    provider.shutdown()


def test_urls_lose_their_query_and_url_query_is_dropped(redacting) -> None:
    tracer, memory = redacting
    with tracer.start_as_current_span("GET /candidates") as span:
        span.set_attribute("url.full", "http://api/candidates?search=Zaphod&limit=5")
        span.set_attribute("http.url", "http://api/candidates?search=Zaphod")
        span.set_attribute("http.target", "/candidates?search=Zaphod")
        span.set_attribute("url.query", "search=Zaphod")
        span.set_attribute("url.path", "/candidates")
        span.set_attribute("http.status_code", 200)

    (exported,) = memory.get_finished_spans()
    attributes = dict(exported.attributes)
    assert attributes["url.full"] == "http://api/candidates"
    assert attributes["http.url"] == "http://api/candidates"
    assert attributes["http.target"] == "/candidates"
    assert "url.query" not in attributes
    assert attributes["url.path"] == "/candidates"
    assert attributes["http.status_code"] == 200  # non-strings untouched


def test_emails_are_masked_in_every_string_and_sequence_attribute(redacting) -> None:
    tracer, memory = redacting
    with tracer.start_as_current_span("op") as span:
        span.set_attribute("db.statement", "SELECT 1 -- jane@example.com")
        span.set_attribute("smarthire.recipients", ["a.b@example.com", "plain"])
        span.add_event("note", {"to": "bob@example.org", "count": 2})

    (exported,) = memory.get_finished_spans()
    assert exported.attributes["db.statement"] == "SELECT 1 -- j***@example.com"
    assert tuple(exported.attributes["smarthire.recipients"]) == ("a***@example.com", "plain")
    (event,) = exported.events
    assert event.attributes == {"to": "b***@example.org", "count": 2}


def test_exception_events_and_status_are_redacted(redacting) -> None:
    tracer, memory = redacting
    message = (
        'duplicate key value violates unique constraint "uq_users_email"\n'
        "DETAIL:  Key (email)=(jane@example.com) already exists.\n"
        "[parameters: ('jane@example.com', 'x')]"
    )
    with tracer.start_as_current_span("INSERT") as span:
        try:
            raise ValueError(message + "\n" + "y" * 3000)
        except ValueError as exc:
            span.record_exception(exc)
        span.set_status(Status(StatusCode.ERROR, message))

    (exported,) = memory.get_finished_spans()
    assert "jane" not in (exported.status.description or "")
    assert "unique constraint" in exported.status.description
    assert exported.status.status_code is StatusCode.ERROR
    (event,) = exported.events
    text = event.attributes["exception.message"]
    stack = event.attributes["exception.stacktrace"]
    assert "jane" not in text and "jane" not in stack
    assert "DETAIL" not in text and "[parameters:" not in stack
    assert len(text) <= 1000  # capped
    assert len(stack) > 1000  # a stack trace is redacted but never cut
    assert event.attributes["exception.type"] == "ValueError"


def test_a_redaction_failure_exports_the_span_bare(
    redacting, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fail closed: the timing survives, nothing that might hold personal data does,
    and the batch is not lost."""
    tracer, memory = redacting

    def broken(_):
        raise RuntimeError("redaction bug")

    monkeypatch.setattr(telemetry, "_redact_attributes", broken)
    with caplog.at_level(logging.WARNING, logger="app.core.telemetry"):
        for _ in range(3):
            with tracer.start_as_current_span("op") as span:
                span.set_attribute("user.email", "jane@example.com")
                span.add_event("e", {"to": "jane@example.com"})
                span.set_status(Status(StatusCode.ERROR, "jane@example.com"))

    exported = memory.get_finished_spans()
    assert len(exported) == 3
    for span in exported:
        assert span.name == "op"
        assert dict(span.attributes) == {}
        assert span.events == ()
        assert span.status.status_code is StatusCode.ERROR
        assert span.status.description is None
    warnings = [r for r in caplog.records if r.getMessage().startswith("span_redaction_failed")]
    assert len(warnings) == 1  # once per exporter, not once per span
    assert "jane" not in warnings[0].getMessage()


def test_shutdown_and_flush_reach_the_inner_exporter() -> None:
    class Inner(InMemorySpanExporter):
        flushed = shut = False

        def force_flush(self, timeout_millis: int = 30_000) -> bool:
            self.flushed = True
            return True

        def shutdown(self) -> None:
            self.shut = True

    inner = Inner()
    exporter = RedactingSpanExporter(inner)

    assert exporter.force_flush(10) is True
    exporter.shutdown()
    assert inner.flushed and inner.shut


# --- trace context carriers --------------------------------------------------------------------


def test_a_carrier_round_trips_the_trace_and_the_request_id() -> None:
    tracer = TracerProvider().get_tracer("tests.carrier")
    token = _request_id.set("req-carrier")
    try:
        with tracer.start_as_current_span("producer") as span:
            carrier = inject_context()
            expected = span.get_span_context()
            assert current_trace_id() == format(expected.trace_id, "032x")
            assert current_span_id() == format(expected.span_id, "016x")
    finally:
        _request_id.reset(token)

    assert carrier["request_id"] == "req-carrier"
    assert format(expected.trace_id, "032x") in carrier["traceparent"]
    restored = trace.get_current_span(extract_context(carrier)).get_span_context()
    assert restored.trace_id == expected.trace_id
    assert restored.span_id == expected.span_id
    assert restored.is_remote


def test_a_carrier_never_carries_baggage() -> None:
    """Baggage is whatever a caller sent (up to 8 KB); a carrier is stored with each
    outbox event and copied into Kafka headers. Trace context and request id only."""
    from opentelemetry import baggage
    from opentelemetry import context as otel_context

    tracer = TracerProvider().get_tracer("tests.carrier")
    token = otel_context.attach(baggage.set_baggage("note", "x" * 100))
    try:
        with tracer.start_as_current_span("producer"):
            carrier = inject_context()
    finally:
        otel_context.detach(token)

    assert "traceparent" in carrier
    assert set(carrier) <= {"traceparent", "tracestate", "request_id"}


def test_outside_a_span_and_request_the_carrier_is_empty() -> None:
    assert current_trace_id() is None
    assert current_span_id() is None
    assert inject_context() == {}


@pytest.mark.parametrize(
    "carrier",
    [{}, {"traceparent": "garbage"}, {"traceparent": "00-" + "0" * 32 + "-" + "0" * 16 + "-01"}],
)
def test_a_missing_or_malformed_carrier_starts_a_new_trace(carrier: dict) -> None:
    context = extract_context(carrier)
    assert trace.get_current_span(context).get_span_context().is_valid is False


# --- configure_telemetry never touches the provider twice, or when off ------------------------


def test_configure_telemetry_is_a_no_op_when_disabled_or_repeated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    installs: list[object] = []
    monkeypatch.setattr(telemetry.trace, "set_tracer_provider", installs.append)

    monkeypatch.setattr(telemetry, "_configured", False)
    monkeypatch.setattr(settings, "otel_enabled", False)
    telemetry.configure_telemetry("smarthire-test")
    assert installs == []
    assert telemetry._configured is False  # a later enable could still configure

    monkeypatch.setattr(telemetry, "_configured", True)
    monkeypatch.setattr(settings, "otel_enabled", True)
    telemetry.configure_telemetry("smarthire-test")
    assert installs == []


# --- metrics servers never stop a process ------------------------------------------------------


def test_a_taken_metrics_port_is_logged_not_raised(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """FR-10.11. Mocked: Windows lets a second socket bind a taken port (SO_REUSEADDR),
    so a real collision is not portable; the behaviour under test is the handling."""

    def taken(port: int, addr: str) -> None:
        raise OSError(98, "Address already in use")

    monkeypatch.setattr(metrics_module, "start_http_server", taken)
    with caplog.at_level(logging.WARNING, logger="app.core.metrics"):
        start_metrics_server(9464)

    assert any("metrics_server_unavailable port=9464" in r.getMessage() for r in caplog.records)


def test_port_zero_starts_no_metrics_server(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    monkeypatch.setattr(metrics_module, "start_http_server", lambda p, addr: calls.append(p))

    start_metrics_server(0)

    assert calls == []


def test_the_worker_runs_without_temporal_metrics_when_the_port_cannot_bind(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from app import worker

    def cannot_bind(**kwargs):
        raise ValueError("Failed starting Prometheus exporter: address in use")

    monkeypatch.setattr(worker, "Runtime", cannot_bind)
    monkeypatch.setattr(settings, "temporal_metrics_port", 9465)
    with caplog.at_level(logging.WARNING, logger="app.worker"):
        assert worker._metrics_runtime() is None
    assert any("temporal_metrics_unavailable port=9465" in r.getMessage() for r in caplog.records)

    monkeypatch.setattr(settings, "temporal_metrics_port", 0)
    assert worker._metrics_runtime() is None  # off: no runtime, no port


async def test_pool_gauges_read_zero_for_a_pool_without_counters(engine) -> None:
    """NullPool has no checkedout()/overflow(): the gauges read 0 instead of failing
    the whole scrape."""
    null_engine = create_async_engine(engine.url, poolclass=NullPool)
    try:
        register_pool_gauges(null_engine)
        assert REGISTRY.get_sample_value("smarthire_db_pool_checked_out") == 0.0
        assert REGISTRY.get_sample_value("smarthire_db_pool_overflow") == 0.0
    finally:
        register_pool_gauges(engine)
        await null_engine.dispose()


# --- /metrics is not an API route, for anyone --------------------------------------------------


@pytest.mark.parametrize("who", ["anonymous", "candidate", "recruiter", "admin"])
async def test_metrics_are_not_served_by_the_api_to_any_role(
    client: AsyncClient, admin: User, recruiter: User, who: str
) -> None:
    headers: dict[str, str] = {}
    if who == "candidate":
        headers = (await make_candidate(client))["auth"]
    elif who == "recruiter":
        headers = bearer(recruiter.id)
    elif who == "admin":
        headers = bearer(admin.id)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as raw:
        for path in ("/metrics", "/metrics/", "/api/metrics"):
            response = await raw.get(path, headers=headers)
            assert response.status_code == 404, (who, path)
            assert "smarthire_" not in response.text


# --- HTTP metrics on the odd paths -------------------------------------------------------------

DURATION = "smarthire_http_request_duration_seconds_count"


async def test_a_nested_route_is_labelled_with_its_full_template(client: AsyncClient) -> None:
    """UC-43 AC3: the dashboard shows /jobs/{job_id}/applications, not the raw path and
    not the router-relative /{job_id}/applications."""
    job = await make_job(client)
    candidate = await make_candidate(client)
    route = "/jobs/{job_id}/applications"
    before = sample(DURATION, method="POST", route=route, status_class="2xx")

    assert (await apply(client, job, candidate)).status_code == 201

    assert sample(DURATION, method="POST", route=route, status_class="2xx") == before + 1


async def test_a_refused_body_is_counted_as_4xx(client: AsyncClient) -> None:
    def refused() -> float:
        return sum(
            sample(DURATION, method="POST", route=route, status_class="4xx")
            for route in ("/jobs", "unmatched")
        )

    before = refused()
    response = await client.post(
        "/jobs",
        content=b"x" * (settings.max_request_bytes + 1),
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 413
    assert refused() == before + 1


async def test_in_flight_returns_to_its_baseline_after_concurrent_requests(
    client: AsyncClient,
) -> None:
    baseline = sample("smarthire_http_requests_in_flight")

    responses = await asyncio.gather(*(client.get("/jobs") for _ in range(10)))

    assert all(r.status_code == 200 for r in responses)
    assert sample("smarthire_http_requests_in_flight") == baseline


# --- business counters: what counts, and what must not ---------------------------------------


async def test_withdrawing_counts_once_under_withdrawn(client: AsyncClient) -> None:
    job = await make_job(client)
    candidate = await make_candidate(client)
    application = (await apply(client, job, candidate)).json()
    before = sample("smarthire_stage_changes_total", to_stage="withdrawn")

    first = await client.delete(f"/applications/{application['id']}", headers=candidate["auth"])
    again = await client.delete(f"/applications/{application['id']}", headers=candidate["auth"])

    assert first.status_code == again.status_code == 204
    assert sample("smarthire_stage_changes_total", to_stage="withdrawn") == before + 1


async def test_a_refused_stage_change_is_not_counted(client: AsyncClient) -> None:
    job = await make_job(client)
    candidate = await make_candidate(client)
    application = (await apply(client, job, candidate)).json()
    before = sample("smarthire_stage_changes_total", to_stage="hired")

    response = await client.post(
        f"/applications/{application['id']}/stage", json={"stage": "hired"}
    )

    assert response.status_code in (409, 422)
    assert sample("smarthire_stage_changes_total", to_stage="hired") == before


async def test_a_stage_change_on_a_missing_application_counts_nothing(
    client: AsyncClient,
) -> None:
    """404 for an application that does not exist: no stage-change series moves."""
    before = {
        stage: sample("smarthire_stage_changes_total", to_stage=stage)
        for stage in ("screening", "withdrawn")
    }

    response = await client.post(f"/applications/{uuid.uuid4()}/stage", json={"stage": "screening"})

    assert response.status_code == 404
    for stage, value in before.items():
        assert sample("smarthire_stage_changes_total", to_stage=stage) == value


async def test_a_failed_publish_counts_as_failed(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = await make_job(client, publish=False)
    failed = sample("smarthire_jobs_published_total", outcome="failed")
    published = sample("smarthire_jobs_published_total", outcome="published")

    monkeypatch.setattr(settings, "publishing_fault_rate", 1.0)
    await client.post(f"/jobs/{job['id']}/publish")

    assert (await client.get(f"/jobs/{job['id']}")).json()["status"] == "publish_failed"
    assert sample("smarthire_jobs_published_total", outcome="failed") == failed + 1
    assert sample("smarthire_jobs_published_total", outcome="published") == published


async def _run_as_attempt(attempt: int, fn, *args):
    """Runs an activity as Temporal would on its `attempt`-th try."""
    import dataclasses

    from temporalio.testing import ActivityEnvironment

    environment = ActivityEnvironment()
    environment.info = dataclasses.replace(environment.info, attempt=attempt)
    return await environment.run(fn, *args)


async def test_a_retried_publish_is_not_counted_again_as_a_refresh(
    client: AsyncClient, engine
) -> None:
    """The first attempt published the job and was counted, but its completion was lost;
    Temporal retries. The retry finds the job PUBLISHED — that is not a refresh."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.publishing.activities import PublishingActivities

    job = await make_job(client)  # published, and counted as such
    activities = PublishingActivities(async_sessionmaker(engine, expire_on_commit=False))
    refreshed = sample("smarthire_jobs_published_total", outcome="refreshed")

    assert await _run_as_attempt(2, activities.mark_job_published, job["id"]) is False
    assert sample("smarthire_jobs_published_total", outcome="refreshed") == refreshed

    # A first attempt that finds the job live is a real refresh.
    assert await _run_as_attempt(1, activities.mark_job_published, job["id"]) is False
    assert sample("smarthire_jobs_published_total", outcome="refreshed") == refreshed + 1


async def test_a_retried_failed_refresh_counts_once(client: AsyncClient, engine) -> None:
    """The refresh path's update matches on every attempt; only the first counts."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.publishing.activities import MarkFailedInput, PublishingActivities

    job = await make_job(client)
    activities = PublishingActivities(async_sessionmaker(engine, expire_on_commit=False))
    failed = sample("smarthire_jobs_published_total", outcome="failed")
    data = MarkFailedInput(job_id=job["id"], reason="ValueError: bad", refresh=True)

    assert await _run_as_attempt(1, activities.mark_job_publish_failed, data) is True
    assert await _run_as_attempt(2, activities.mark_job_publish_failed, data) is True

    assert sample("smarthire_jobs_published_total", outcome="failed") == failed + 1


async def test_a_retry_whose_first_attempt_never_committed_still_counts(
    client: AsyncClient, engine
) -> None:
    """Attempt 1 failed before its commit (a database blip, the worker killed), so the
    retry does the work. When the row shows that no earlier attempt committed, the retry
    counts: the metric must not go quiet exactly when the system is unhealthy."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.publishing.activities import MarkFailedInput, PublishingActivities

    job = await make_job(client)
    activities = PublishingActivities(async_sessionmaker(engine, expire_on_commit=False))
    failed = sample("smarthire_jobs_published_total", outcome="failed")
    refreshed = sample("smarthire_jobs_published_total", outcome="refreshed")
    data = MarkFailedInput(job_id=job["id"], reason="ValueError: bad", refresh=True)

    # The failed refresh: attempt 1 never committed; attempt 2 records the reason and
    # counts, attempt 3 finds that reason already there and does not.
    assert await _run_as_attempt(2, activities.mark_job_publish_failed, data) is True
    assert sample("smarthire_jobs_published_total", outcome="failed") == failed + 1
    assert await _run_as_attempt(3, activities.mark_job_publish_failed, data) is True
    assert sample("smarthire_jobs_published_total", outcome="failed") == failed + 1

    # The next refresh succeeds on a retry: it clears that reason, which a committed
    # earlier attempt would have cleared already, so it counts; the one after does not.
    assert await _run_as_attempt(2, activities.mark_job_published, job["id"]) is False
    assert sample("smarthire_jobs_published_total", outcome="refreshed") == refreshed + 1
    assert await _run_as_attempt(3, activities.mark_job_published, job["id"]) is False
    assert sample("smarthire_jobs_published_total", outcome="refreshed") == refreshed + 1
    assert (await client.get(f"/jobs/{job['id']}")).json()["publish_error"] is None


async def test_a_reused_refresh_token_counts_as_refresh_reuse(
    client: AsyncClient, anonymous: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    candidate = await make_candidate(client)
    pair = (
        await anonymous.post(
            "/auth/login", json={"email": candidate["email"], "password": TEST_PASSWORD}
        )
    ).json()
    assert (
        await anonymous.post("/auth/refresh", json={"refresh_token": pair["refresh_token"]})
    ).status_code == 200
    reuse = sample("smarthire_auth_events_total", event="refresh_reuse")
    refreshed = sample("smarthire_auth_events_total", event="refresh_ok")

    # Outside the grace period, presenting the rotated token again is theft.
    monkeypatch.setattr(settings, "refresh_reuse_grace_seconds", 0)
    await asyncio.sleep(0.01)
    replay = await anonymous.post("/auth/refresh", json={"refresh_token": pair["refresh_token"]})

    assert replay.status_code == 401
    assert sample("smarthire_auth_events_total", event="refresh_reuse") == reuse + 1
    assert sample("smarthire_auth_events_total", event="refresh_ok") == refreshed


async def test_a_rotated_token_inside_the_grace_period_is_not_reuse(
    client: AsyncClient, anonymous: AsyncClient
) -> None:
    candidate = await make_candidate(client)
    pair = (
        await anonymous.post(
            "/auth/login", json={"email": candidate["email"], "password": TEST_PASSWORD}
        )
    ).json()
    await anonymous.post("/auth/refresh", json={"refresh_token": pair["refresh_token"]})
    reuse = sample("smarthire_auth_events_total", event="refresh_reuse")

    replay = await anonymous.post("/auth/refresh", json={"refresh_token": pair["refresh_token"]})

    assert replay.status_code == 401
    assert sample("smarthire_auth_events_total", event="refresh_reuse") == reuse


async def test_a_password_change_is_counted_and_a_wrong_current_password_is_not(
    client: AsyncClient,
) -> None:
    candidate = await make_candidate(client)
    before = sample("smarthire_auth_events_total", event="password_changed")

    wrong = await client.post(
        "/auth/change-password",
        headers=candidate["auth"],
        json={"current_password": "not-the-password", "new_password": "a-brand-new-passphrase"},
    )
    right = await client.post(
        "/auth/change-password",
        headers=candidate["auth"],
        json={"current_password": TEST_PASSWORD, "new_password": "a-brand-new-passphrase"},
    )

    assert wrong.status_code == 403
    assert right.status_code == 200
    assert sample("smarthire_auth_events_total", event="password_changed") == before + 1


async def test_a_deactivated_sign_in_counts_as_login_failed(
    client: AsyncClient, anonymous: AsyncClient, recruiter: User, admin: User
) -> None:
    deactivated = await client.post(
        f"/recruiters/{recruiter.id}/deactivate", headers=bearer(admin.id)
    )
    assert deactivated.status_code == 200
    failed = sample("smarthire_auth_events_total", event="login_failed")
    ok = sample("smarthire_auth_events_total", event="login_ok")

    response = await anonymous.post(
        "/auth/login", json={"email": "recruiter@example.com", "password": TEST_PASSWORD}
    )

    assert response.status_code == 403
    assert sample("smarthire_auth_events_total", event="login_failed") == failed + 1
    assert sample("smarthire_auth_events_total", event="login_ok") == ok


async def test_an_unknown_account_counts_as_login_failed(anonymous: AsyncClient) -> None:
    failed = sample("smarthire_auth_events_total", event="login_failed")

    response = await anonymous.post(
        "/auth/login", json={"email": f"nobody-{uuid.uuid4().hex[:6]}@example.com", "password": "x"}
    )

    assert response.status_code == 401
    assert sample("smarthire_auth_events_total", event="login_failed") == failed + 1
