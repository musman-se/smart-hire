"""The Temporal worker — the process that runs workflow and activity code.

    python -m app.worker

The API never executes a workflow. It asks the Temporal server to start one, and the
server puts tasks on a named task queue. This process long-polls that queue, runs what
it receives — workflow code to decide the next step, activity code to do it — and
reports each result back to the server, which records it in the workflow's history.

Because the server holds that history, a worker holds nothing that matters: kill it
mid-workflow and another (or the same one, restarted) carries on from the last recorded
step. Run several and Temporal spreads the tasks across them.

Observability: the worker's activity and workflow spans join the trace of the request
that started the workflow (TracingInterceptor reads the trace context from the workflow
headers), its log lines carry that trace id, and it serves two metrics ports — ours on
METRICS_PORT and the Temporal SDK's own on TEMPORAL_METRICS_PORT.
"""

import asyncio
import contextlib
import logging
import signal
from collections.abc import Sequence
from datetime import timedelta

from temporalio.client import Client
from temporalio.contrib.opentelemetry import TracingInterceptor
from temporalio.runtime import PrometheusConfig, Runtime, TelemetryConfig
from temporalio.worker import Interceptor, Worker

import app.models  # noqa: F401 — registers every model, so relationships resolve
from app.applications.activities import ApplicationActivities
from app.applications.workflow import ProcessApplicationWorkflow
from app.core.config import settings
from app.core.db import SessionLocal, engine
from app.core.process import start_observability
from app.core.redact import redact
from app.publishing.activities import PublishingActivities
from app.publishing.workflow import PublishJobWorkflow

logger = logging.getLogger("app.worker")


def build_worker(
    client: Client,
    task_queue: str,
    session_factory=SessionLocal,
    *,
    interceptors: Sequence[Interceptor] = (),
) -> Worker:
    """Every workflow and activity this service runs, on one task queue.

    Separate from main() so the integration tests build the identical worker against
    the test database and a private task queue.

    Traced: every workflow and activity becomes a span in the trace of the request that
    started it. The Worker already prepends each client interceptor that is also a worker
    interceptor, so a client connected with a TracingInterceptor (connect() below, and
    the API's client) brings its own; adding a second would record every span twice.
    One is added here only when the client has none — a plain test client still traces.
    """
    publishing = PublishingActivities(session_factory)
    applications = ApplicationActivities(session_factory)
    client_traces = any(
        isinstance(interceptor, TracingInterceptor)
        for interceptor in client.config()["interceptors"]
    )
    tracing: list[Interceptor] = [] if client_traces else [TracingInterceptor()]
    return Worker(
        client,
        task_queue=task_queue,
        workflows=[PublishJobWorkflow, ProcessApplicationWorkflow],
        activities=publishing.all() + applications.all(),
        interceptors=[*tracing, *interceptors],
        # The SDK's default is zero: on shutdown, running activities are cancelled at
        # once. A grace period lets a half-done store_job_content commit instead of
        # being cancelled and waiting out its start-to-close timeout before a retry.
        graceful_shutdown_timeout=timedelta(seconds=settings.worker_shutdown_grace_seconds),
        # Every activity holds a database connection while it runs. The SDK default of
        # 100 at once, on a pool of DB_POOL_SIZE + DB_MAX_OVERFLOW (15), left 85 waiting
        # for a connection — and a wait near the pool timeout outlasts the activity's
        # own 30 s timeout, so a burst turned into timeouts and retries that added load.
        # One activity per connection: the rest stay queued in Temporal, not here.
        max_concurrent_activities=settings.db_pool_size + settings.db_max_overflow,
    )


def _metrics_runtime() -> Runtime | None:
    """A Temporal runtime that serves the SDK's own metrics (workflow completions and
    failures, activity latencies — counters without `_total`, durations in milliseconds)
    on TEMPORAL_METRICS_PORT, or None when that is 0.

    Created once, before connecting: the runtime binds the port, and a second one would
    fail to. A port already taken costs the metrics, not the worker (FR-10.11).
    """
    port = settings.temporal_metrics_port
    if port <= 0:
        return None
    try:
        return Runtime(
            telemetry=TelemetryConfig(metrics=PrometheusConfig(bind_address=f"0.0.0.0:{port}"))
        )
    except Exception as exc:  # noqa: BLE001 - the SDK's bind error has no public type
        logger.warning("temporal_metrics_unavailable port=%d error=%s", port, redact(exc))
        return None


async def connect(attempts: int = 10) -> Client:
    """Connect, retrying while the Temporal server finishes starting."""
    runtime = _metrics_runtime()
    options = {"runtime": runtime} if runtime is not None else {}
    for attempt in range(1, attempts + 1):
        try:
            return await Client.connect(
                settings.temporal_address,
                namespace=settings.temporal_namespace,
                # Client calls traced, and inherited by the worker (see build_worker).
                interceptors=[TracingInterceptor()],
                **options,
            )
        except RuntimeError as exc:
            if attempt == attempts:
                raise
            logger.warning("temporal_connect_retry attempt=%d error=%s", attempt, redact(exc))
            await asyncio.sleep(min(2 * attempt, 10))
    raise AssertionError("unreachable")


async def main() -> None:
    start_observability("smarthire-worker")
    client = await connect()
    worker = build_worker(client, settings.temporal_task_queue)

    # docker stop sends SIGTERM. Leaving `async with worker` stops polling for new tasks
    # and gives running activities WORKER_SHUTDOWN_GRACE_SECONDS to finish; anything
    # still running then is cancelled and retried by Temporal. Dying mid-activity would
    # also be safe — activities are idempotent — only slower to recover.
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):  # Windows has no signal handlers
            loop.add_signal_handler(sig, stop.set)

    logger.info(
        "worker_started environment=%s task_queue=%s temporal=%s db_pool size=%d overflow=%d",
        settings.environment,
        settings.temporal_task_queue,
        settings.temporal_address,
        settings.db_pool_size,
        settings.db_max_overflow,
    )
    async with worker:
        await stop.wait()
    logger.info("worker_stopped")
    await engine.dispose()


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main())
