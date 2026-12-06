"""Distributed tracing: one trace per request, from the HTTP call through the database
and into the Temporal worker.

A *trace* is the whole story of one request; each step in it — the HTTP handler, every
SQL statement, a Redis command, the StartWorkflow call, each activity the worker runs —
is a *span* with a start, an end and a parent. Spans are sent to Jaeger, which draws the
tree, so "why was applying slow at 3pm" becomes one picture instead of a grep across
two processes' logs. The trace id is also stamped on every log line (core.logging) and
every error body (core.errors), so a user's error report leads straight to its trace.

Three rules shape this module:

- **Tracing must never break the product (FR-10.11).** Spans are batched in memory
  (a bounded queue) and exported from a background thread with a 5 s timeout. If Jaeger
  is down the batch is dropped and one warning a minute is logged (RateLimitedFilter),
  and requests carry on at full speed.
- **No personal data leaves in a span.** Exception messages carry the values that
  failed (an email in a unique violation); query strings carry search terms. Every span
  is rewritten by RedactingSpanExporter before export — the tests wrap their in-memory
  exporter the same way, so they see exactly what Jaeger would.
- **Off unless asked for.** With OTEL_ENABLED=false nothing here touches the global
  tracer provider, every span is a no-op, and trace ids are absent (None).

Logs stay on stdout: no OpenTelemetry LoggerProvider is ever configured. Nothing here
imports app.core.logging at module level — logging imports this module.
"""

import functools
import logging
import threading
import time
from collections.abc import Callable, Mapping, Sequence

from opentelemetry import propagate, trace
from opentelemetry.baggage.propagation import W3CBaggagePropagator
from opentelemetry.context import Context
from opentelemetry.propagators.composite import CompositePropagator
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SpanExporter,
    SpanExportResult,
)
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
from opentelemetry.trace import Status
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import settings
from app.core.redact import mask_emails_in, redact

logger = logging.getLogger(__name__)

_configured = False


def configure_telemetry(service_name: str) -> None:
    """Install the process-wide tracer provider and exporter. Call once per process, at
    start; later calls do nothing.

    Disabled (OTEL_ENABLED=false), it returns without touching the global provider: the
    test suite installs its own, and the OpenTelemetry API allows setting it only once.
    """
    global _configured
    if _configured or not settings.otel_enabled:
        return
    _configured = True

    # Imported here: the exporter and instrumentation packages are only needed when
    # tracing is on, and importing them costs startup time otherwise.
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.instrumentation.redis import RedisInstrumentor

    resource = Resource(
        {
            "service.name": service_name,
            "service.namespace": "smarthire",
            "deployment.environment": settings.environment,
        }
    )
    ratio = settings.otel_traces_sampler_arg
    # ParentBased: a request that arrives with a sampling decision keeps it, so the
    # worker records exactly the traces the API recorded — never half a trace.
    provider = TracerProvider(resource=resource, sampler=ParentBased(TraceIdRatioBased(ratio)))
    endpoint = f"{settings.otel_exporter_otlp_endpoint}/v1/traces"
    provider.add_span_processor(
        # Bounded on purpose (NFR-31): with Jaeger down, at most 2048 spans wait in
        # memory and the rest are dropped, instead of the process growing until it dies.
        BatchSpanProcessor(
            RedactingSpanExporter(OTLPSpanExporter(endpoint=endpoint, timeout=5)),
            max_queue_size=2048,
            max_export_batch_size=512,
            schedule_delay_millis=2000,
        )
    )
    trace.set_tracer_provider(provider)
    # W3C traceparent (and baggage) is what Temporal headers and, later, Kafka and
    # Celery headers carry between processes. Incoming context is honoured, so the
    # public edge (nginx) strips traceparent/tracestate/baggage from client requests;
    # the API's own port is for development only.
    propagate.set_global_textmap(
        CompositePropagator([TraceContextTextMapPropagator(), W3CBaggagePropagator()])
    )
    RedisInstrumentor().instrument()
    # F3: CeleryInstrumentor().instrument() goes here, in every process — the publishing
    # side injects traceparent into task headers, so instrumenting only the Celery worker
    # would start a new trace.

    logger.info(
        "telemetry_configured service=%s endpoint=%s sampler=%s", service_name, endpoint, ratio
    )
    if settings.environment == "production" and ratio >= 1.0:
        logger.warning(
            "otel_full_sampling_in_production sampler=%s — every request is traced; "
            "0.05-0.1 is usual at production volume",
            ratio,
        )


# --- Redaction -------------------------------------------------------------------------

# Attributes that may hold a full URL or a path with its query string. The query is cut:
# `GET /candidates?search=<name>` must not put a name into Jaeger.
_URL_ATTRIBUTES = frozenset({"http.target", "http.url", "url.full"})
_DROPPED_ATTRIBUTES = frozenset({"url.query"})


def _mask_value(value: object) -> object:
    if isinstance(value, str):
        return mask_emails_in(value)
    if isinstance(value, tuple | list):
        return tuple(mask_emails_in(v) if isinstance(v, str) else v for v in value)
    return value


def _redact_attributes(attributes: Mapping[str, object] | None) -> dict[str, object]:
    cleaned: dict[str, object] = {}
    for key, value in (attributes or {}).items():
        if key in _DROPPED_ATTRIBUTES:
            continue
        if key in _URL_ATTRIBUTES and isinstance(value, str):
            value = value.split("?", 1)[0]
        cleaned[key] = _mask_value(value)
    return cleaned


def _redact_event(event: Event) -> Event:
    attributes: dict[str, object] = {}
    for key, value in (event.attributes or {}).items():
        if key == "exception.message":
            attributes[key] = redact(value)
        elif key == "exception.stacktrace":
            # A stack trace repeats the message (and Postgres' DETAIL) at its end.
            attributes[key] = redact(value, max_length=None)
        else:
            attributes[key] = _mask_value(value)
    return Event(event.name, attributes, event.timestamp)


def _copy_span(
    span: ReadableSpan,
    *,
    attributes: Mapping[str, object],
    events: Sequence[Event],
    status: Status,
) -> ReadableSpan:
    return ReadableSpan(
        name=span.name,
        context=span.context,
        parent=span.parent,
        resource=span.resource,
        attributes=attributes,
        events=events,
        links=span.links,
        kind=span.kind,
        status=status,
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=span.instrumentation_scope,
        _type=getattr(span, "_type", None),
    )


class RedactingSpanExporter(SpanExporter):
    """Rewrites every span before handing it to the real exporter.

    In the exporter, not a span processor: a span is read-only by the time a processor's
    on_end sees it. What is rewritten:

    - the status description and `exception.message` → `redact()` (DETAIL, SQL
      parameters and constraint values gone, emails masked, length capped);
    - `exception.stacktrace` → `redact()` without the cap;
    - `url.query` dropped; `http.target`, `http.url`, `url.full` cut at "?";
    - every other string attribute, on the span and on its events → emails masked.
    """

    def __init__(self, inner: SpanExporter) -> None:
        self._inner = inner
        self._failed_once = False

    def _redacted(self, span: ReadableSpan) -> ReadableSpan:
        try:
            description = span.status.description
            status = (
                Status(span.status.status_code, redact(description)) if description else span.status
            )
            return _copy_span(
                span,
                attributes=_redact_attributes(span.attributes),
                events=[_redact_event(event) for event in span.events],
                status=status,
            )
        except Exception as exc:  # noqa: BLE001 - a redaction bug must not lose the batch
            # Fail closed: the span still arrives (its timing is worth having) but carries
            # nothing that could hold personal data.
            if not self._failed_once:
                self._failed_once = True
                logger.warning("span_redaction_failed error=%s", type(exc).__name__)
            return _copy_span(
                span, attributes={}, events=[], status=Status(span.status.status_code)
            )

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        return self._inner.export([self._redacted(span) for span in spans])

    def shutdown(self) -> None:
        self._inner.shutdown()

    def force_flush(self, timeout_millis: int = 30_000) -> bool:
        return self._inner.force_flush(timeout_millis)


# --- SQL spans ---------------------------------------------------------------------------


def instrument_engine(engine: AsyncEngine, *, force: bool = False) -> None:
    """One span per SQL statement on this engine, as a child of the current span.

    A no-op when tracing is off, unless `force` (the tests' `spans` fixture). Safe to call
    for any number of engines, and twice for the same one: an engine that already has a
    tracer is left alone, so no statement is ever recorded twice.

    This is the only way an engine gets SQL spans: every engine, however it was created,
    must be passed here (F3's per-thread Celery engines call this for each engine). The
    first call installs SQLAlchemyInstrumentor (a process-wide singleton) for its
    `Engine.connect` wrapper — a "connect" span shows the wait for a pooled connection —
    and then undoes its wrapping of the engine factories. Left wrapped, an engine made
    through `sqlalchemy.ext.asyncio.create_async_engine` would get the instrumentor's
    plain tracer, and a by-name import made before that (core.db's) none at all: two
    behaviours, depending on how the factory was imported.

    The tracer attached here skips statements inside a trace that was not sampled: their
    spans would be dropped anyway, and building them (attributes, span name, a sampling
    decision, context switches) on every statement of the ~90-95 % of requests that
    production does not sample is pure overhead (NFR-30). Statements outside any span
    still start a trace of their own, as before.

    The SQLAlchemy events, not asyncpg's: the statement text is SQLAlchemy's, with bound
    parameters as placeholders, so no value reaches a span. No SQL commenter.

    Thread-safe. F3's Celery threads each make their engine on their first task, and at
    startup several tasks arrive together. The instrumentor marks itself installed only
    after wrapping, with no lock of its own, so two threads could both install it and
    wrap `Engine.connect` twice: two "connect" spans per checkout for the life of the
    process. The same lock makes "has a tracer? attach one" one step for a shared engine.
    """
    if not (settings.otel_enabled or force):
        return
    from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

    with _INSTRUMENT_LOCK:
        instrumentor = SQLAlchemyInstrumentor()
        if not instrumentor.is_instrumented_by_opentelemetry:
            instrumentor.instrument(enable_commenter=False)
            _unwrap_engine_factories()
        if _has_sql_tracer(engine):
            return
        _attach_sql_tracer(engine)


# Taken once per engine, at its creation: never on a statement's path.
_INSTRUMENT_LOCK = threading.Lock()


# Every place SQLAlchemyInstrumentor.instrument() wraps an engine factory (its
# _uninstrument() unwraps the same list; unwrapping twice is harmless).
_ENGINE_FACTORIES = (
    ("sqlalchemy", "create_engine"),
    ("sqlalchemy.engine", "create_engine"),
    ("sqlalchemy.engine.create", "create_engine"),
    ("sqlalchemy.ext.asyncio", "create_async_engine"),
)


def _unwrap_engine_factories() -> None:
    import importlib

    from opentelemetry.instrumentation.utils import unwrap

    for module, name in _ENGINE_FACTORIES:
        unwrap(importlib.import_module(module), name)


def _has_sql_tracer(engine: AsyncEngine) -> bool:
    """Whether a tracer listens on this engine already: ours from an earlier call, or the
    instrumentor's own if something called `instrument(engine=…)` directly.

    Reads EngineTracer's class-level listener registry — internal to the (pinned)
    instrumentation package; tests/test_telemetry.py's two-engine test fails if a new
    version changes it."""
    from opentelemetry.instrumentation.sqlalchemy.engine import EngineTracer

    target = engine.sync_engine
    return any(ref() is target for ref, _, _ in EngineTracer._remove_event_listener_params)


_SQL_SCOPE = "opentelemetry.instrumentation.sqlalchemy"  # the instrumentor's own scope


@functools.cache
def _sampled_only_engine_tracer() -> type:
    """EngineTracer, minus the statements of unsampled traces. Built on first use: the
    instrumentation package is only imported when tracing is on."""
    from opentelemetry.instrumentation.sqlalchemy.engine import EngineTracer

    class SampledOnlyEngineTracer(EngineTracer):
        def _before_cur_exec(self, conn, cursor, statement, params, context, executemany):
            parent = trace.get_current_span().get_span_context()
            if parent.is_valid and not parent.trace_flags.sampled:
                # No span: the after/error hooks find none on the context and return.
                return statement, params
            return super()._before_cur_exec(conn, cursor, statement, params, context, executemany)

    return SampledOnlyEngineTracer


def _attach_sql_tracer(engine: AsyncEngine) -> None:
    from opentelemetry.instrumentation.sqlalchemy.version import __version__
    from opentelemetry.metrics import get_meter
    from opentelemetry.semconv._incubating.metrics.db_metrics import (
        create_db_client_connection_count,
    )

    # Registers its listeners in EngineTracer's class-level registry, so the
    # instrumentor's uninstrument() removes them like its own.
    _sampled_only_engine_tracer()(
        trace.get_tracer(_SQL_SCOPE, __version__),
        engine.sync_engine,
        create_db_client_connection_count(get_meter(_SQL_SCOPE, __version__)),
        False,  # enable_commenter
        {},
        False,
    )


def uninstrument_engine(engine: AsyncEngine) -> None:
    """Undo instrument_engine (tests): removes every SQLAlchemy listener and wrapper.
    `engine` is accepted for symmetry; the instrumentor cannot undo one engine alone."""
    from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

    instrumentor = SQLAlchemyInstrumentor()
    if instrumentor.is_instrumented_by_opentelemetry:
        instrumentor.uninstrument()


# --- Trace ids and propagation ---------------------------------------------------------


def current_trace_id() -> str | None:
    """The current trace id as 32 lower-case hex digits (what Jaeger searches by), or
    None when there is no valid span — tracing off, or outside any request."""
    context = trace.get_current_span().get_span_context()
    return format(context.trace_id, "032x") if context.is_valid else None


def current_span_id() -> str | None:
    """The current span id as 16 lower-case hex digits, or None."""
    context = trace.get_current_span().get_span_context()
    return format(context.span_id, "016x") if context.is_valid else None


# W3C traceparent/tracestate alone, for carriers (see inject_context).
_TRACE_CONTEXT = TraceContextTextMapPropagator()


def inject_context() -> dict[str, str]:
    """The current trace context as a plain carrier — `traceparent` (and `tracestate`)
    plus the request id — for a message that another process will pick up later (the
    F2 outbox stores it with each event). Empty keys are left out.

    Trace context only, never baggage: the global propagator also writes `baggage`, which
    is whatever a caller sent (up to 8 KB of it), and a carrier is stored with the event
    and copied into Kafka headers."""
    from app.core.logging import get_request_id  # logging imports this module

    carrier: dict[str, str] = {}
    _TRACE_CONTEXT.inject(carrier)
    request_id = get_request_id()
    if request_id:
        carrier["request_id"] = request_id
    return carrier


def extract_context(carrier: Mapping[str, str]) -> Context:
    """The trace context a carrier from inject_context() holds, to start child spans in.
    A carrier with no (or a malformed) traceparent yields an empty context: a new trace."""
    return _TRACE_CONTEXT.extract(dict(carrier))


# --- Exporter warnings, at most one a minute ---------------------------------------------


class RateLimitedFilter(logging.Filter):
    """Lets at most one record per prefix through every `per_seconds` (FR-10.11).

    With Jaeger down, the OTLP exporter logs a warning for every failed batch — every
    two seconds, from every process — burying the logs that matter. Attached to the
    stdout *handler* (core.logging), not to the exporter's loggers: a logger's filter
    runs only for records created on that exact logger, and the exporter logs on child
    loggers (`opentelemetry.exporter.otlp.proto.http.trace_exporter`, …).

    Each prefix is its own bucket. The first record after a quiet period passes, carrying
    " (suppressed N similar)" when records were dropped since the last one. Records from
    any other logger pass untouched. Thread-safe: the exporter logs from its own thread.
    """

    def __init__(
        self,
        per_seconds: float = 60,
        prefixes: Sequence[str] = ("opentelemetry.exporter", "opentelemetry.sdk"),
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__()
        self.per_seconds = per_seconds
        self.prefixes = tuple(prefixes)
        self._clock = clock
        self._lock = threading.Lock()
        self._last_passed: dict[str, float] = {}
        self._suppressed: dict[str, int] = {}

    def _bucket(self, name: str) -> str | None:
        for prefix in self.prefixes:
            if name == prefix or name.startswith(prefix + "."):
                return prefix
        return None

    def filter(self, record: logging.LogRecord) -> bool:
        bucket = self._bucket(record.name)
        if bucket is None:
            return True
        now = self._clock()
        with self._lock:
            last = self._last_passed.get(bucket)
            if last is not None and now - last < self.per_seconds:
                self._suppressed[bucket] = self._suppressed.get(bucket, 0) + 1
                return False
            self._last_passed[bucket] = now
            suppressed = self._suppressed.pop(bucket, 0)
        if suppressed:
            record.msg = f"{record.getMessage()} (suppressed {suppressed} similar)"
            record.args = None
        return True
