"""The start and stop of every long-running background process.

The API (uvicorn) and the Temporal worker have entry points of their own (the worker still
calls start_observability below for steps 1-3). Every other long-running process — the
outbox relay, the event consumers (Module 3, F2 onwards) — starts here, so each gets the
same five things without anyone remembering them:

1. logging with its service name on every line, in LOG_FORMAT;
2. tracing (configure_telemetry, and SQL spans for the shared engine);
3. a Prometheus metrics server on METRICS_PORT, with the pool gauges;
4. a `stop` event set on SIGTERM/SIGINT, so `docker stop` lets it finish the batch in
   hand, commit, and close its clients;
5. the engine disposed at the end, so no pooled connection outlives the process.

Command-line tools never come through here (nor call start_metrics_server): they run
with `docker compose exec` inside a container whose METRICS_PORT the long-running
process already holds. tests/test_process.py checks that no `cli.py` imports either.
"""

import asyncio
import contextlib
import logging
import signal
from collections.abc import Awaitable, Callable

from app.core.config import settings
from app.core.db import engine
from app.core.logging import configure_logging
from app.core.metrics import register_pool_gauges, start_metrics_server
from app.core.telemetry import configure_telemetry, instrument_engine

logger = logging.getLogger(__name__)


async def _supervise(main: Callable[[asyncio.Event], Awaitable[None]], service: str) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):  # Windows has no signal handlers
            loop.add_signal_handler(sig, stop.set)
    logger.info(
        "process_started service=%s environment=%s db_pool size=%d overflow=%d",
        service,
        settings.environment,
        settings.db_pool_size,
        settings.db_max_overflow,
    )
    try:
        await main(stop)
    finally:
        await engine.dispose()
        logger.info("process_stopped service=%s", service)


def start_observability(service: str) -> None:
    """Steps 1-3 above, for a process that has its own entry point (the Temporal worker)
    as much as for run_process: logs with the service name, tracing with SQL spans for
    the shared engine, and the metrics server with the pool gauges. Lose one and the
    process goes silent in Jaeger or DOWN in Prometheus with every test green, so
    tests/test_process.py checks each caller makes this call. (The API splits the same
    steps between import time and its lifespan; see app/main.py.)"""
    configure_logging(settings.log_level, service=service)
    configure_telemetry(service)
    instrument_engine(engine)
    start_metrics_server(settings.metrics_port)
    register_pool_gauges(engine)


def run_process(main: Callable[[asyncio.Event], Awaitable[None]], *, service: str) -> None:
    """Run `main(stop)` as the process `service` (e.g. "smarthire-relay") until it
    returns. `main` should watch `stop` and return soon after it is set."""
    start_observability(service)
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_supervise(main, service))
