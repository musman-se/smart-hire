"""Prometheus metrics — every metric object of the backend lives here.

Prometheus *pulls*: every long-running process serves its current numbers on a port of
its own (METRICS_PORT, 9464 in Compose), and the Prometheus server scrapes each one every
15 s. That port is internal to the Compose network — never published, and never a route
of the API, so the public `/metrics` path answers 404.

Three rules, each tested by scanning the registry (tests/test_metrics.py):

- **Every metric is defined in this module**, so one test sees them all and a later
  feature only appends here.
- **Label values are enums and route templates only (FR-10.7)** — never an id, an email,
  a raw path or free text. Each distinct label value is a separate time series kept in
  memory and on disk; one user id per series would grow without bound.
- **One owning process per business counter.** `applications_submitted` is counted by
  the API after the commit that creates the application, `jobs_published` by the worker
  after its conditional update; nothing else increments them (the analytics consumer
  replays events and would double-count).
"""

import logging
import time

from prometheus_client import Counter, Gauge, Histogram, start_http_server
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger(__name__)

# --- HTTP (api) ---------------------------------------------------------------------------

HTTP_REQUEST_DURATION = Histogram(
    "smarthire_http_request_duration_seconds",
    "Time to answer an HTTP request, by method, route template and status class.",
    ["method", "route", "status_class"],
    # 5 ms to 10 s: fine resolution where the API's requests are, and a top bucket that
    # still separates "slow" from "timed out".
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)
HTTP_IN_FLIGHT = Gauge(
    "smarthire_http_requests_in_flight",
    "HTTP requests being served right now.",
)

# --- Database pool (every process that has an engine) ----------------------------------

DB_POOL_CHECKED_OUT = Gauge(
    "smarthire_db_pool_checked_out",
    "Connections of this process's pool lent out right now.",
)
DB_POOL_OVERFLOW = Gauge(
    "smarthire_db_pool_overflow",
    "Connections open beyond DB_POOL_SIZE right now (0 until the pool is full).",
)

# --- Auth (api) ---------------------------------------------------------------------------

AUTH_EVENTS = Counter(
    "smarthire_auth_events_total",
    "Sign-in, refresh, sign-out and password events, by event.",
    ["event"],
)
# Created at zero, so rate() and increase() have a series to work on before the first
# event — and a dashboard shows 0 instead of "No data".
AUTH_EVENT_NAMES = (
    "login_ok",
    "login_failed",
    "refresh_ok",
    "refresh_reuse",
    "logout",
    "password_changed",
)
for _event in AUTH_EVENT_NAMES:
    AUTH_EVENTS.labels(_event)

# --- Business counters (Appendix D.1) -----------------------------------------------------

APPLICATIONS_SUBMITTED = Counter(
    "smarthire_applications_submitted_total",
    "Applications created (api, after the commit).",
)
STAGE_CHANGES = Counter(
    "smarthire_stage_changes_total",
    "Application stage changes, by the stage moved to (api, after the commit).",
    ["to_stage"],
)
JOBS_PUBLISHED = Counter(
    "smarthire_jobs_published_total",
    "Publishing runs that changed a job, by outcome: published, refreshed, failed (worker).",
    ["outcome"],
)
for _outcome in ("published", "refreshed", "failed"):
    JOBS_PUBLISHED.labels(_outcome)


# --- Exposition ---------------------------------------------------------------------------


def start_metrics_server(port: int) -> None:
    """Serve every metric on http://0.0.0.0:<port>/metrics from a background thread.

    0 = off (tests, CLIs). A port already taken — a second process on one host, a reload
    racing its predecessor — is logged once and otherwise ignored: the product works
    without metrics, it must not fail to start because of them (FR-10.11).
    """
    if port <= 0:
        return
    try:
        start_http_server(port, addr="0.0.0.0")
    except OSError as exc:
        logger.warning("metrics_server_unavailable port=%d error=%s", port, exc)
        return
    logger.info("metrics_server_started port=%d", port)


def register_pool_gauges(engine: AsyncEngine) -> None:
    """Point the pool gauges at this engine's pool, read at every scrape. Calling it again
    (another engine, a test) simply re-points them.

    QueuePool.overflow() is negative until the pool is full (created − pool_size), so it
    is floored at 0. A pool without these methods (NullPool) reads as 0.
    """
    pool = engine.pool

    def checked_out() -> float:
        method = getattr(pool, "checkedout", None)
        return float(method()) if method else 0.0

    def overflow() -> float:
        method = getattr(pool, "overflow", None)
        return float(max(0, method())) if method else 0.0

    DB_POOL_CHECKED_OUT.set_function(checked_out)
    DB_POOL_OVERFLOW.set_function(overflow)


# --- HTTP middleware ----------------------------------------------------------------------

# The method comes from the client: anything outside the standard set is one label value,
# not as many as a scanner cares to invent.
_KNOWN_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})


def route_template(scope: Scope) -> str:
    """The full template of the route that matched — `/jobs/{job_id}` — or "unmatched".

    FastAPI 0.137+ no longer flattens included routers: `scope["route"]` is the route as
    its router declared it (`/{job_id}`, the `/jobs` prefix missing). The full template
    is on the effective route context FastAPI records in the scope. That key is private,
    so tests/test_metrics.py pins the result; the declared path is the fallback.
    """
    context = scope.get("fastapi", {}).get("effective_route_context")
    template = getattr(context, "path_format", None)
    if not template:
        route = scope.get("route")
        template = getattr(route, "path_format", None) or getattr(route, "path", None)
    return template or "unmatched"


def _status_class(status: int | None) -> str:
    # No response started means the request died in our code: count it as a server error.
    if status is None:
        return "5xx"
    return f"{status // 100}xx"


class HttpMetricsMiddleware:
    """Times every HTTP request and counts those in flight.

    Pure ASGI, like RequestContextMiddleware. The route label is the *template* FastAPI
    matched (`/jobs/{job_id}`), read from the scope after the app ran — never the raw
    path, which holds ids (see route_template). A request no route matched is
    "unmatched".

    The health probes are measured too (cheap); they are only excluded from tracing.

    An unhandled exception passes through here before Starlette's outermost
    ServerErrorMiddleware turns it into the 500 — the OpenTelemetry instrumentation sits
    outside that — so it is recorded as 5xx here and re-raised.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "")
        method = method if method in _KNOWN_METHODS else "OTHER"
        status: int | None = None

        async def send_with_status(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        HTTP_IN_FLIGHT.inc()
        started = time.perf_counter()
        try:
            await self.app(scope, receive, send_with_status)
        except BaseException:
            if status is None:
                status = 500
            raise
        finally:
            HTTP_IN_FLIGHT.dec()
            HTTP_REQUEST_DURATION.labels(
                method, route_template(scope), _status_class(status)
            ).observe(time.perf_counter() - started)
