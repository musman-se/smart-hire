"""Application entry point.

Uvicorn is pointed at the `app` object below: `uvicorn app.main:app`.
FastAPI builds the ASGI application; Uvicorn is the ASGI server that runs it.
"""

import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

from app import health
from app.applications import router as applications
from app.auth import router as auth
from app.auth.dependencies import get_current_user
from app.candidates import router as candidates
from app.core.config import settings
from app.core.db import engine
from app.core.errors import register_exception_handlers
from app.core.limits import BodySizeLimitMiddleware
from app.core.logging import RequestContextMiddleware, configure_logging
from app.core.metrics import HttpMetricsMiddleware, register_pool_gauges, start_metrics_server
from app.core.redis import close_redis
from app.core.schemas import ErrorResponse
from app.core.telemetry import configure_telemetry, instrument_engine
from app.core.temporal import close_temporal_client
from app.jobs import router as jobs
from app.publishing import router as publishing
from app.recruiters import router as recruiters
from app.skills import router as skills

configure_logging(settings.log_level, service="smarthire-api")
# At import, before anything opens a connection, so the first statement is traced. Any
# other engine is traced by its own instrument_engine() call.
configure_telemetry("smarthire-api")
instrument_engine(engine)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    # Startup happens before yield, shutdown after. Disposing the engine closes every
    # pooled connection — without it, reloads leak Postgres connections until it refuses
    # new ones.
    logger.info(
        "api_started environment=%s log_level=%s db_pool size=%d overflow=%d",
        settings.environment,
        settings.log_level,
        settings.db_pool_size,
        settings.db_max_overflow,
    )
    # Here, not at import: uvicorn --reload imports the app in its supervisor too, and
    # only the serving process should hold the metrics port.
    start_metrics_server(settings.metrics_port)
    register_pool_gauges(engine)
    yield
    await engine.dispose()
    await close_temporal_client()
    await close_redis()


app = FastAPI(
    title=settings.app_name,
    version="0.1.0",
    summary="Core recruitment platform — Module 2: application workflow + publishing pipeline",
    description=(
        "Sign in with POST /auth/login, then send the access token as "
        "`Authorization: Bearer <token>` — the Authorize button below does that here."
    ),
    lifespan=lifespan,
    # FastAPI 0.162 ships its own OpenTelemetry layer, switched on as soon as a tracer
    # provider exists. Off, explicitly: the contrib instrumentation below gives exactly
    # one SERVER span per request, honours excluded_urls (the health probes), and never
    # logs validation failures with the submitted values in them — which the native
    # layer's "logs" does.
    telemetry={
        "tracing": False,
        "metrics": False,
        "logs": False,
        "operation_spans": False,
        "auto_configure": False,
    },
    # Documents the single error shape used by every failure response.
    responses={
        400: {"model": ErrorResponse},
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
        500: {"model": ErrorResponse},
        503: {"model": ErrorResponse},
    },
)

# Each add_middleware wraps what came before, so the last added runs first.
# Added first, so it runs inside RequestContextMiddleware: a refused body still gets
# a request id.
app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_request_bytes)
app.add_middleware(RequestContextMiddleware)
# Outside both, so a refused body is timed and counted too.
app.add_middleware(HttpMetricsMiddleware)
register_exception_handlers(app)
# Last, so the SERVER span exists before any of the above runs and every log line of the
# request carries its trace id. (The instrumentation in fact always wraps the whole
# stack, Starlette's ServerErrorMiddleware included — which is why a 500's error body
# still gets the trace id, and why HttpMetricsMiddleware records 5xx for an exception
# it sees pass.) No span for the health probes, which Compose calls every 10 s; no
# per-message receive/send spans, which add nothing to a trace but its size.
# Without a tracer provider (OTEL_ENABLED=false) every span is a no-op.
# The patterns are regular expressions searched in the URL without its query string;
# anchored, so only the two probes are skipped, not every path containing "health".
FastAPIInstrumentor.instrument_app(
    app, excluded_urls="/health$,/health/ready$", exclude_spans=["receive", "send"]
)

# Routers are mounted here so main.py stays a table of contents for the API.
#
# Public: the health probes, and the auth endpoints that hand out tokens.
app.include_router(health.router)
app.include_router(auth.router, prefix="/auth", tags=["auth"])

# Everything else requires a signed-in user, declared once, here, rather than route by
# route — an endpoint added later is protected without anyone remembering to protect it.
# Routes then narrow it by role (RecruiterDep, CandidateDep).
signed_in = [Depends(get_current_user)]
app.include_router(jobs.router, prefix="/jobs", tags=["jobs"], dependencies=signed_in)
app.include_router(publishing.router, prefix="/jobs", tags=["publishing"], dependencies=signed_in)
app.include_router(
    applications.job_applications_router,
    prefix="/jobs",
    tags=["applications"],
    dependencies=signed_in,
)
app.include_router(
    candidates.router, prefix="/candidates", tags=["candidates"], dependencies=signed_in
)
app.include_router(
    applications.router, prefix="/applications", tags=["applications"], dependencies=signed_in
)
app.include_router(
    recruiters.router, prefix="/recruiters", tags=["recruiters"], dependencies=signed_in
)
app.include_router(skills.router, prefix="/skills", tags=["skills"], dependencies=signed_in)
