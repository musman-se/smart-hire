"""Structured logging: a request id, a trace id and a service name on every line.

The point is correlation. When a recruiter reports "applying failed at 3pm", you need
every log line for that one request — across routers, services, the database and the
worker that scored the application — not a timestamp range. Each request gets an id,
attached to every log record it produces and returned in the X-Request-ID response
header. With tracing on (core.telemetry), each line also carries the OpenTelemetry trace
and span ids, and the trace id follows the request into the Temporal worker, so one id
finds the API's lines, the worker's lines and the Jaeger trace together.

Two formats, one set of fields (LOG_FORMAT): `text` for a terminal,

    2026-12-06T10:00:00 INFO     smarthire-api [req-id trace-id] app.jobs: job_created …

and `json`, one object per line, for a log collector:

    {"timestamp": "2026-12-06T10:00:00.123Z", "level": "INFO", "service": "smarthire-api",
     "request_id": "…", "trace_id": "…", "span_id": "…", "logger": "app.jobs", "message": "…"}

Both run the message and the stack trace through redact(): every email address masked,
Postgres DETAIL (every line), SQLAlchemy's `[parameters: …]` and constraint values removed. A
safety net under the rules that addresses are logged only through mask_email() and
exception messages only through redact() — a stack trace repeats the exception's
message, and nobody redacts a traceback by hand. Access-log lines lose their query
string (a candidate search would otherwise log the name searched for).
"""

import json
import logging
import re
import sys
import uuid
from contextvars import ContextVar
from datetime import UTC, datetime

from opentelemetry import trace
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import settings
from app.core.redact import mask_email, redact
from app.core.telemetry import RateLimitedFilter, current_span_id, current_trace_id

# Re-exported: the rule "addresses are logged only through mask_email()" reads naturally
# as a logging helper, and callers should not need to know it lives in core.redact.
__all__ = ["mask_email"]

TRACE_ID_HEADER = "X-Trace-ID"

REQUEST_ID_HEADER = "X-Request-ID"

# A ContextVar is the async equivalent of thread-local storage: each request's coroutine
# sees its own value, even though they interleave on one event loop.
_request_id: ContextVar[str | None] = ContextVar("request_id", default=None)


def get_request_id() -> str | None:
    return _request_id.get()


class TraceContextFilter(logging.Filter):
    """Stamps every record with the fields both formatters print: the request id, the
    trace and span ids of the current span, and the process's service name. "-" when a
    value is absent (outside a request, or tracing off); the JSON formatter turns that
    into null."""

    def __init__(self, service: str) -> None:
        super().__init__()
        self.service = service

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = _request_id.get() or "-"
        record.trace_id = current_trace_id() or "-"
        record.span_id = current_span_id() or "-"
        record.service = self.service
        return True


# An incoming id is echoed into a response header and every log line, so only a safe,
# bounded shape is accepted; anything else gets a fresh id.
_VALID_INCOMING_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")


class RequestContextMiddleware:
    """Gives every request an id: on each log line it produces, in the X-Request-ID
    response header, and in every error body. With tracing on, it also tags the HTTP
    server span with that id and adds the trace id as X-Trace-ID to every response.

    A plain ASGI middleware, deliberately not Starlette's BaseHTTPMiddleware. The id has
    to stay set until the response is *sent*: uvicorn writes its access-log line then,
    and an unhandled exception becomes its 500 response in Starlette's outermost
    ServerErrorMiddleware — after this middleware has returned. The first version reset
    the id the moment the handler returned, so access logs and every 500 lost it.

    Nothing is reset afterwards, and nothing needs to be: the server runs each request
    in its own task, with its own copy of the context, so one request's id cannot leak
    into another's.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # Honour an incoming id, so one id can follow a request across services.
        incoming = dict(scope.get("headers") or []).get(REQUEST_ID_HEADER.lower().encode())
        decoded = incoming.decode("latin-1") if incoming else ""
        request_id = decoded if _VALID_INCOMING_ID.fullmatch(decoded) else uuid.uuid4().hex
        _request_id.set(request_id)
        # On the HTTP server span, so Jaeger finds a trace by the id a user reports
        # (tag smarthire.request_id). A no-op when the span is not recording.
        trace.get_current_span().set_attribute("smarthire.request_id", request_id)

        header = REQUEST_ID_HEADER.lower().encode()
        trace_header = TRACE_ID_HEADER.lower().encode()

        async def send_with_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                names = {name.lower() for name, _ in headers}
                # Error responses already carry both (core.errors); once is enough.
                if header not in names:
                    headers.append((REQUEST_ID_HEADER.encode(), request_id.encode()))
                trace_id = current_trace_id()
                if trace_id and trace_header not in names:
                    headers.append((TRACE_ID_HEADER.encode(), trace_id.encode()))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_id)


TEXT_FORMAT = (
    "%(asctime)s %(levelname)-8s %(service)s [%(request_id)s %(trace_id)s] %(name)s: %(message)s"
)


def _safe(text: str) -> str:
    """Log text made safe: redact() without its length cap — a stack trace is long on
    purpose, and the cap is for stored error columns."""
    return redact(text, max_length=None)


class TextFormatter(logging.Formatter):
    """The SPEC's text line, message and stack trace redacted.

    The whole formatted line goes through redact(), not just the exception part: the
    stack trace may come from `record.exc_text`, which another handler's formatter can
    have cached on the record unredacted.
    """

    def __init__(self) -> None:
        super().__init__(TEXT_FORMAT, datefmt="%Y-%m-%dT%H:%M:%S")

    def format(self, record: logging.LogRecord) -> str:
        return _safe(super().format(record))


def _or_none(value: object) -> object:
    return None if value in (None, "-") else value


class JsonFormatter(logging.Formatter):
    """One JSON object per line: exactly the eight keys below, plus `exc_info` (the
    formatted stack trace) when the record has one. Standard library only."""

    def format(self, record: logging.LogRecord) -> str:
        timestamp = datetime.fromtimestamp(record.created, UTC)
        entry: dict[str, object] = {
            "timestamp": timestamp.strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(record.msecs):03d}Z",
            "level": record.levelname,
            "service": getattr(record, "service", None),
            "request_id": _or_none(getattr(record, "request_id", None)),
            "trace_id": _or_none(getattr(record, "trace_id", None)),
            "span_id": _or_none(getattr(record, "span_id", None)),
            "logger": record.name,
            "message": _safe(record.getMessage()),
        }
        # A stack trace ends with the exception's message: for a database error that is
        # SQLAlchemy's `[parameters: (…)]` and Postgres' `DETAIL: Key (…)=(…)` — names,
        # cover letters, phone numbers. Same redaction as the span exporter applies.
        if record.exc_info:
            entry["exc_info"] = _safe(self.formatException(record.exc_info))
        elif record.exc_text:
            entry["exc_info"] = _safe(record.exc_text)
        # ensure_ascii=False keeps names readable; json escapes newlines, so a stack
        # trace stays on one line.
        return json.dumps(entry, ensure_ascii=False, default=str)


class AccessLogQueryFilter(logging.Filter):
    """Cuts the query string from uvicorn's access-log lines.

    Uvicorn logs `"GET /candidates?search=Ayesha HTTP/1.1" 200`: a recruiter's search for
    a candidate by name would sit in every log store for as long as logs are kept. The
    spans drop the same query string for the same reason (core.telemetry). The path is
    the third argument of uvicorn's access record (client, method, path, version, status).
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name == "uvicorn.access" and isinstance(record.args, tuple):
            args = record.args
            if len(args) >= 3 and isinstance(args[2], str) and "?" in args[2]:
                record.args = (*args[:2], args[2].split("?", 1)[0], *args[3:])
        return True


def configure_logging(
    level: str | None = None, *, service: str = "smarthire-api", fmt: str | None = None
) -> None:
    """Route every log record of this process to one stdout handler.

    `service` names the process on every line (smarthire-api, smarthire-worker, …);
    `fmt` is "text" or "json", LOG_FORMAT by default. The handler also rate-limits the
    OpenTelemetry exporter's own warnings (RateLimitedFilter), so a stopped Jaeger costs
    one line a minute, not one every two seconds, and strips query strings from access
    lines (AccessLogQueryFilter).
    """
    handler = logging.StreamHandler(sys.stdout)
    handler.addFilter(TraceContextFilter(service))
    handler.addFilter(RateLimitedFilter())
    handler.addFilter(AccessLogQueryFilter())
    chosen = fmt or settings.log_format
    handler.setFormatter(JsonFormatter() if chosen == "json" else TextFormatter())

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel((level or settings.log_level).upper())

    # Uvicorn installs its own handlers; let them fall through to ours instead.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True
