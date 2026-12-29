"""Distributed tracing: one id that follows a request through every process it touches.

A **trace** is the whole journey of one request. It is made of **spans**: named, timed
steps — the HTTP request, a SQL query, a Temporal activity — each pointing at the span
that caused it. Publishing a job gives one trace that starts in the API and ends in the
worker.

**OpenTelemetry** is the open standard for tracing, and the package used here to create
spans and send them; the format it sends is called OTLP. **Jaeger** is the server that
receives them, stores them and draws each trace as a timeline (http://localhost:16686).

Spans are created at the edges; no route or service mentions tracing:

    HTTP      one span per request, by FastAPI            app/main.py
    SQL       one span per query                          trace_queries, below
    Temporal  start, workflow and activity spans, by      app/core/temporal.py,
              TracingInterceptor: a hook the SDK calls    app/worker.py
              around every workflow and activity

**Context propagation** is what makes them one trace. Inside a process the current span
lives in a contextvar, like the request id. Between processes it has to be carried: the
Temporal interceptor writes the trace id into the workflow's headers when the API starts
it, and reads it back in the worker.

With TRACING_ENABLED=false none of this is set up. OpenTelemetry's calls then do
nothing, and every trace id is None.
"""

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
from opentelemetry.trace import SpanKind, StatusCode
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import settings


def configure_tracing(service_name: str, engine: AsyncEngine) -> None:
    """Start tracing in this process. Called once by each: the API and the worker."""
    if not settings.tracing_enabled:
        return

    # Three parts: the provider creates spans, the processor queues them, and the exporter
    # sends them to Jaeger.
    provider = TracerProvider(
        # The name Jaeger lists this process under.
        resource=Resource.create({"service.name": service_name}),
        # Sampling: which traces to keep. The first process decides for the whole trace,
        # and ParentBased makes the next one follow, so a trace is never half recorded.
        sampler=ParentBased(TraceIdRatioBased(settings.tracing_sample_ratio)),
    )
    # Batch: spans are sent from a background thread, so a request never waits for
    # Jaeger. If Jaeger is down, spans are dropped and the request is unaffected.
    exporter = OTLPSpanExporter(endpoint=f"{settings.tracing_otlp_endpoint}/v1/traces")
    provider.add_span_processor(BatchSpanProcessor(exporter))
    trace.set_tracer_provider(provider)

    trace_queries(engine, provider)


def current_trace_id() -> str | None:
    """The trace this code is running in, as Jaeger shows it; None outside any trace."""
    context = trace.get_current_span().get_span_context()
    return trace.format_trace_id(context.trace_id) if context.is_valid else None


def trace_queries(engine: AsyncEngine, provider: TracerProvider) -> None:
    """A span for every SQL statement, using the events SQLAlchemy fires around each one.

    Our own few lines because OpenTelemetry's SQLAlchemy package supports versions below
    2.1 only, and on a newer one it logs an error and traces nothing.
    """
    tracer = provider.get_tracer(__name__)

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def start_span(conn, cursor, statement, parameters, context, executemany) -> None:
        # Only inside a trace. A query with no request or activity above it — the health
        # probe's SELECT 1, every 10 seconds — would otherwise be a trace of its own.
        if not trace.get_current_span().is_recording():
            return
        # The first word names the span: SELECT, INSERT. ("?": text("") has no first word.)
        verb = (statement.split(maxsplit=1) or ["?"])[0]
        # `context` is SQLAlchemy's record of this one execution, not a trace context. The
        # span is kept on it so the two functions below can end it.
        #
        # The statement has placeholders ($1) where the values go. The values are left
        # out: they are people's names and emails.
        context.query_span = tracer.start_span(
            f"SQL {verb}",
            kind=SpanKind.CLIENT,
            attributes={"db.system.name": "postgresql", "db.query.text": statement},
        )

    @event.listens_for(engine.sync_engine, "after_cursor_execute")
    def end_span(conn, cursor, statement, parameters, context, executemany) -> None:
        if span := getattr(context, "query_span", None):
            span.end()

    @event.listens_for(engine.sync_engine, "handle_error")
    def end_failed_span(error) -> None:
        if span := getattr(error.execution_context, "query_span", None):
            span.set_attribute("error.type", type(error.original_exception).__name__)
            span.set_status(StatusCode.ERROR)
            span.end()
