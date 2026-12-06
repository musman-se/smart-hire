"""Log lines: the fields both formats carry, email masking, and the rate limit on the
OpenTelemetry exporter's own warnings (FR-10.8, FR-10.11)."""

import json
import logging
import sys

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider

from app.core.logging import (
    JsonFormatter,
    TextFormatter,
    TraceContextFilter,
    _request_id,
    mask_email,
)
from app.core.redact import mask_emails_in
from app.core.telemetry import RateLimitedFilter

JSON_KEYS = {
    "timestamp",
    "level",
    "service",
    "request_id",
    "trace_id",
    "span_id",
    "logger",
    "message",
}

# Its own provider, not the global one: these tests need a recording span, and must not
# depend on whether the `spans` fixture has already installed the global provider.
_tracer = TracerProvider().get_tracer("tests.logging")


def _record(message: str = "job_created id=%s", *args, exc_info=None) -> logging.LogRecord:
    if not args and "%s" in message:
        args = ("j1",)
    record = logging.LogRecord("app.jobs", logging.INFO, __file__, 1, message, args, exc_info)
    TraceContextFilter("smarthire-test").filter(record)
    return record


# --- JSON ------------------------------------------------------------------------------------


def test_json_lines_carry_exactly_the_eight_keys_on_one_line() -> None:
    line = JsonFormatter().format(_record())

    assert "\n" not in line
    entry = json.loads(line)
    assert set(entry) == JSON_KEYS
    assert entry["message"] == "job_created id=j1"
    assert entry["service"] == "smarthire-test"
    assert entry["logger"] == "app.jobs"
    assert entry["level"] == "INFO"
    # ISO-8601, UTC, milliseconds: 2026-12-06T10:00:00.123Z
    assert entry["timestamp"].endswith("Z") and len(entry["timestamp"]) == 24


def test_json_has_null_ids_outside_a_request_and_a_span() -> None:
    entry = json.loads(JsonFormatter().format(_record()))

    assert entry["request_id"] is None
    assert entry["trace_id"] is None
    assert entry["span_id"] is None


def test_json_adds_exc_info_only_with_an_exception() -> None:
    try:
        raise ValueError("broken for jane@example.com")
    except ValueError:
        record = _record("unhandled_error", exc_info=sys.exc_info())

    entry = json.loads(JsonFormatter().format(record))

    assert set(entry) == JSON_KEYS | {"exc_info"}
    assert "ValueError" in entry["exc_info"]
    assert "jane@example.com" not in entry["exc_info"]
    assert "j***@example.com" in entry["exc_info"]


def test_json_carries_the_ids_of_the_current_request_and_span() -> None:
    token = _request_id.set("req-abc")
    try:
        with _tracer.start_as_current_span("request") as span:
            record = _record()
            context = span.get_span_context()
    finally:
        _request_id.reset(token)

    entry = json.loads(JsonFormatter().format(record))

    assert entry["request_id"] == "req-abc"
    assert entry["trace_id"] == format(context.trace_id, "032x")
    assert entry["span_id"] == format(context.span_id, "016x")


# --- text ------------------------------------------------------------------------------------


def test_a_text_line_carries_the_trace_id_inside_a_span() -> None:
    with _tracer.start_as_current_span("request") as span:
        record = _record()
        trace_id = format(span.get_span_context().trace_id, "032x")

    line = TextFormatter().format(record)

    assert f" {trace_id}]" in line
    assert "smarthire-test" in line
    assert line.endswith("app.jobs: job_created id=j1")


def test_a_text_line_has_dashes_outside_a_span() -> None:
    assert trace.get_current_span().get_span_context().is_valid is False

    line = TextFormatter().format(_record())

    assert "[- -]" in line


# --- masking ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("address", "masked"),
    [
        ("jane@example.com", "j***@example.com"),
        ("j@example.com", "j***@example.com"),
        ("first.last+tag@mail.example.org", "f***@mail.example.org"),
        ("not-an-address", "***"),
        ("@example.com", "***"),
        ("jane@", "***"),
        ("", "***"),
    ],
)
def test_mask_email(address: str, masked: str) -> None:
    assert mask_email(address) == masked


def test_every_address_in_a_text_is_masked() -> None:
    text = "to jane@example.com, cc bob.smith@corp.example.org; not @ alone"
    assert mask_emails_in(text) == "to j***@example.com, cc b***@corp.example.org; not @ alone"


@pytest.mark.parametrize("formatter", [TextFormatter(), JsonFormatter()])
def test_both_formatters_mask_an_address_in_a_message(formatter: logging.Formatter) -> None:
    line = formatter.format(_record("invite_sent to=%s", "jane@example.com"))

    assert "jane@example.com" not in line
    assert "j***@example.com" in line


# --- exporter warnings: at most one a minute ---------------------------------------------------


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _exporter_record(name: str = "opentelemetry.exporter.otlp.proto.http.trace_exporter"):
    return logging.LogRecord(name, logging.WARNING, __file__, 1, "export failed: %s", ("x",), None)


def test_one_exporter_warning_per_minute_passes() -> None:
    clock = FakeClock()
    limiter = RateLimitedFilter(per_seconds=60, clock=clock)

    assert limiter.filter(_exporter_record()) is True
    clock.now += 59
    assert limiter.filter(_exporter_record()) is False

    clock.now += 2  # 61 s after the first
    record = _exporter_record()
    assert limiter.filter(record) is True
    assert record.getMessage() == "export failed: x (suppressed 1 similar)"


def test_other_loggers_are_never_limited() -> None:
    limiter = RateLimitedFilter(per_seconds=60, clock=FakeClock())
    for _ in range(5):
        assert limiter.filter(_exporter_record("app.jobs")) is True
        # A name that merely starts with the same letters is not the exporter's.
        assert limiter.filter(_exporter_record("opentelemetry.exporterish")) is True


def test_each_prefix_has_its_own_minute() -> None:
    limiter = RateLimitedFilter(per_seconds=60, clock=FakeClock())

    assert limiter.filter(_exporter_record("opentelemetry.exporter.otlp")) is True
    assert limiter.filter(_exporter_record("opentelemetry.sdk._shared_internal")) is True
    assert limiter.filter(_exporter_record("opentelemetry.exporter.otlp")) is False
    assert limiter.filter(_exporter_record("opentelemetry.sdk.trace")) is False


def test_configure_logging_installs_the_limit_on_the_handler() -> None:
    """On the handler, where every record passes — a filter on the parent logger would
    never see the exporter's records, which are logged on child loggers."""
    from app.core.logging import AccessLogQueryFilter, configure_logging

    root = logging.getLogger()
    saved = root.handlers[:], root.level
    try:
        configure_logging("INFO", service="smarthire-test", fmt="json")
        (handler,) = root.handlers
        assert any(isinstance(f, RateLimitedFilter) for f in handler.filters)
        assert any(isinstance(f, TraceContextFilter) for f in handler.filters)
        assert any(isinstance(f, AccessLogQueryFilter) for f in handler.filters)
        assert isinstance(handler.formatter, JsonFormatter)
    finally:
        root.handlers[:] = saved[0]
        root.setLevel(saved[1])


# --- stack traces and access lines -------------------------------------------------------------


def _database_error_record() -> logging.LogRecord:
    """A record carrying a chained IntegrityError, as `logger.exception` in core.errors
    or uvicorn's "Exception in ASGI application" would log it. The values are built
    from variables: a traceback quotes the source line of each `raise`."""
    from sqlalchemy.exc import IntegrityError

    name = "Jane " + "Doe"
    params = (f"Dear team, I am {name}, +92 300 1234567", name)
    detail = "DETAIL:  Key (email)=(" + "jane" + "@example.com) already exists."
    try:
        try:
            raise Exception(f'duplicate key value violates unique constraint "uq"\n{detail}')
        except Exception as orig:
            statement = "INSERT INTO applications (cover_letter, name) VALUES ($1, $2)"
            raise IntegrityError(statement, params, orig) from orig
    except IntegrityError:
        return _record("unhandled_error", exc_info=sys.exc_info())


@pytest.mark.parametrize("formatter", [TextFormatter(), JsonFormatter()])
def test_a_logged_database_error_loses_its_values(formatter: logging.Formatter) -> None:
    """SPEC §1.7: exception text only through redact(). A stack trace repeats the
    exception's message, so the parameters and the DETAIL line must go here too."""
    line = formatter.format(_database_error_record())

    assert "IntegrityError" in line and "INSERT INTO applications" in line
    for leaked in ("Jane Doe", "+92 300", "[parameters:", "DETAIL:", "jane@example.com"):
        assert leaked not in line


def test_a_stack_trace_cached_unredacted_on_the_record_is_still_redacted() -> None:
    """Another handler's formatter (pytest's caplog, say) may have cached the plain
    traceback in record.exc_text before ours runs."""
    record = _database_error_record()
    record.exc_text = logging.Formatter().formatException(record.exc_info)
    assert "Jane Doe" in record.exc_text

    text_line = TextFormatter().format(record)
    record.exc_info = None
    json_line = JsonFormatter().format(record)

    assert "Jane Doe" not in text_line
    assert "Jane Doe" not in json_line
    assert "IntegrityError" in json.loads(json_line)["exc_info"]


def _access_record(path: str) -> logging.LogRecord:
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("172.18.0.5:41234", "GET", path, "1.1", 200),
        None,
    )
    TraceContextFilter("smarthire-test").filter(record)
    return record


def test_an_access_line_loses_its_query_string() -> None:
    """A recruiter's search for a candidate by name must not land in the logs (the spans
    drop the same query for the same reason)."""
    from app.core.logging import AccessLogQueryFilter

    record = _access_record("/candidates?search=Ayesha&limit=20")
    assert AccessLogQueryFilter().filter(record) is True

    line = JsonFormatter().format(record)

    assert "Ayesha" not in line and "?" not in line
    assert json.loads(line)["message"] == '172.18.0.5:41234 - "GET /candidates HTTP/1.1" 200'


def test_other_records_keep_their_arguments() -> None:
    from app.core.logging import AccessLogQueryFilter

    access = _access_record("/jobs/abc")
    other = _record("redirect to=%s", "/jobs?page=2")
    AccessLogQueryFilter().filter(access)
    AccessLogQueryFilter().filter(other)

    assert access.getMessage().endswith('"GET /jobs/abc HTTP/1.1" 200')
    assert other.getMessage() == "redirect to=/jobs?page=2"
