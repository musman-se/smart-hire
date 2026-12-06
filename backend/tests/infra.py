"""Test infrastructure shared by the whole suite: the --require-infra switch, the
infra-skip summary, and the tracing fixtures. Loaded by conftest.py (pytest_plugins).

**Skips that cannot hide.** A test that needs Postgres, Temporal or Redis (or Docker,
for promtool: "prometheus") skips when the service is down, so the fast unit tests still
run on a bare laptop. But a run where a broker silently stopped would also come out
green, minus a few hundred tests nobody counted. So:

- `pytest --require-infra` turns every such skip into a setup *error* — every feature
  gate runs with it;
- every run ends with one line,
  `infra skips: postgres: 0, temporal: 0, redis: 0, prometheus: 0`, printed even when
  every count is zero.

Later features register their own services (kafka, mongo, …) in INFRA_SERVICES.
"""

import asyncio
from collections.abc import AsyncGenerator, Sequence

import pytest
import pytest_asyncio
from opentelemetry import trace
from opentelemetry.instrumentation.redis import RedisInstrumentor
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from temporalio.client import Client

from app.core.telemetry import RedactingSpanExporter, instrument_engine, uninstrument_engine

# Every service a fixture can skip for, in the order the summary prints them.
INFRA_SERVICES = ("postgres", "temporal", "redis", "prometheus")

_TAG = "[infra-skip:{}]"


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--require-infra",
        action="store_true",
        default=False,
        help="Fail (instead of skip) tests whose infrastructure (Postgres, Temporal, "
        "Redis, ...) is unreachable. Every feature gate runs with it.",
    )


def infra_unavailable(config: pytest.Config, service: str, message: str) -> None:
    """Skip the current test because `service` is unreachable — or, under
    --require-infra, fail its setup. Never returns."""
    if service not in INFRA_SERVICES:
        raise ValueError(f"Unknown infrastructure service {service!r}; add it to INFRA_SERVICES")
    if config.getoption("--require-infra"):
        pytest.fail(f"{service} is required (--require-infra): {message}", pytrace=False)
    pytest.skip(f"{_TAG.format(service)} {message}")


# Infra skips per service in this run (one pytest process, so module state is enough).
_counts: dict[str, int] = dict.fromkeys(INFRA_SERVICES, 0)


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    # Counted from the reports, not in the fixtures: a session fixture that skips runs
    # once, and pytest replays its skip for every later test that needs it.
    if not report.skipped:
        return
    text = str(report.longrepr)
    for service in INFRA_SERVICES:
        if _TAG.format(service) in text:
            _counts[service] += 1


def pytest_terminal_summary(terminalreporter, exitstatus: int, config: pytest.Config) -> None:
    summary = ", ".join(f"{service}: {_counts[service]}" for service in INFRA_SERVICES)
    terminalreporter.write_line(f"infra skips: {summary}")


# --- Tracing --------------------------------------------------------------------------------


class _CaptureExporter(SpanExporter):
    """Passes spans on only while a test is capturing. The provider is global and stays
    installed for the rest of the process, so every later request still makes spans;
    without this gate they would pile up in memory for the whole run."""

    def __init__(self, inner: SpanExporter) -> None:
        self._inner = inner
        self.capturing = False

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        if not self.capturing:
            return SpanExportResult.SUCCESS
        return self._inner.export(spans)

    def shutdown(self) -> None:
        self._inner.shutdown()


_memory: InMemorySpanExporter | None = None
_capture: _CaptureExporter | None = None


def _install_provider() -> tuple[InMemorySpanExporter, _CaptureExporter]:
    """The global tracer provider, once per process: the OpenTelemetry API lets it be
    set only once. The exporter chain is the production one with Jaeger swapped for
    memory — RedactingSpanExporter included — so tests see exactly what Jaeger would."""
    global _memory, _capture
    if _memory is None or _capture is None:
        _memory = InMemorySpanExporter()
        _capture = _CaptureExporter(RedactingSpanExporter(_memory))
        provider = TracerProvider()
        # Simple, not batched: each span is exported as it ends, so a test can assert
        # on it straight after the request.
        provider.add_span_processor(SimpleSpanProcessor(_capture))
        trace.set_tracer_provider(provider)
    return _memory, _capture


@pytest_asyncio.fixture
async def spans(engine) -> AsyncGenerator[InMemorySpanExporter]:
    """Every span finished during the test, after redaction. SQL and Redis spans
    included, as in production: the test engine and the Redis client library are
    instrumented for the test and uninstrumented afterwards."""
    memory, capture = _install_provider()
    memory.clear()
    instrument_engine(engine, force=True)
    redis = RedisInstrumentor()
    instrumented_redis = not redis.is_instrumented_by_opentelemetry
    if instrumented_redis:
        redis.instrument()
    capture.capturing = True
    try:
        yield memory
    finally:
        capture.capturing = False
        if instrumented_redis:
            redis.uninstrument()
        uninstrument_engine(engine)
        memory.clear()


@pytest_asyncio.fixture
async def traced_temporal(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Client:
    """The API's own Temporal client — built by app.core.temporal.get_temporal_client(),
    tracing interceptor and all — so the tracing tests exercise the production wiring,
    not a copy of it. A fresh one per test (the cached client belongs to another event
    loop); the cache is restored afterwards. It is lazy, like the API's, so it can start
    workflows but not run a worker. Like `temporal`, it skips (or fails, with
    --require-infra) when the server is down."""
    from app.core import temporal

    monkeypatch.setattr(temporal, "_client", None)
    try:
        client = await asyncio.wait_for(temporal.get_temporal_client(), timeout=5)
        await asyncio.wait_for(client.service_client.check_health(), timeout=5)
    except Exception as exc:  # noqa: BLE001 - any failure means "no server to test against"
        infra_unavailable(
            request.config,
            "temporal",
            f"Temporal unreachable ({type(exc).__name__}). Run: docker compose up -d temporal",
        )
    return client
