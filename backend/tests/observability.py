"""Helpers the observability tests share: reading metric samples and finished spans, and
a request that fails with an unhandled error.

One copy, so a change in how spans, samples or the id headers are read is made once.
The header names come from app.core.logging, the code that sets them.
"""

from collections.abc import Iterable

import pytest
from httpx import ASGITransport, AsyncClient, Response
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind
from prometheus_client import REGISTRY

from app.core.logging import REQUEST_ID_HEADER, TRACE_ID_HEADER

__all__ = [
    "REQUEST_ID_HEADER",
    "TRACE_ID_HEADER",
    "get_jobs_failing_with",
    "hex_trace_id",
    "in_trace",
    "sample",
    "server_span",
    "server_spans",
    "sql_spans",
    "statement_of",
]


def sample(name: str, **labels: str) -> float:
    """A metric's current value in the process-wide registry; 0 for a series not yet
    created. Tests assert on the change a request makes, never on absolute values."""
    return REGISTRY.get_sample_value(name, labels) or 0.0


def server_spans(spans: InMemorySpanExporter) -> list[ReadableSpan]:
    return [s for s in spans.get_finished_spans() if s.kind is SpanKind.SERVER]


def server_span(spans: InMemorySpanExporter, route: str) -> ReadableSpan:
    """The one SERVER span of the request to `route` (a template: /jobs/{job_id})."""
    (span,) = [s for s in server_spans(spans) if s.attributes.get("http.route") == route]
    return span


def in_trace(spans: Iterable[ReadableSpan], trace_id: int) -> list[ReadableSpan]:
    return [s for s in spans if s.context.trace_id == trace_id]


# The statement attribute under the old and the new semantic conventions: the
# instrumentation writes db.query.text instead when OTEL_SEMCONV_STABILITY_OPT_IN=database
# (a developer's shell, or a future default).
_STATEMENT_ATTRIBUTES = ("db.statement", "db.query.text")


def statement_of(span: ReadableSpan) -> str | None:
    """A SQL span's statement text, under either convention; None for any other span."""
    for key in _STATEMENT_ATTRIBUTES:
        if span.attributes and key in span.attributes:
            return str(span.attributes[key])
    return None


def sql_spans(spans: InMemorySpanExporter | Iterable[ReadableSpan]) -> list[ReadableSpan]:
    """The SQL spans among `spans` (an exporter's finished spans, or any list)."""
    if isinstance(spans, InMemorySpanExporter):
        spans = spans.get_finished_spans()
    return [s for s in spans if statement_of(s) is not None]


def hex_trace_id(span: ReadableSpan) -> str:
    """A span's trace id as Jaeger, the logs and the X-Trace-ID header write it."""
    return format(span.context.trace_id, "032x")


async def get_jobs_failing_with(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> Response:
    """GET /jobs as `client`'s user, with the service raising `error` — an unhandled
    exception. Sent through a transport that turns it into the 500 a real server sends
    (the test client's default transport re-raises it instead)."""
    from app.jobs import service
    from app.main import app

    async def explode(*args, **kwargs):
        raise error

    monkeypatch.setattr(service, "list_jobs", explode)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(
        transport=transport, base_url="http://test", headers=client.headers
    ) as raw:
        return await raw.get("/jobs")
