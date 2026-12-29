"""Which database errors a workflow retries, and which end it on the first attempt.

Every error here comes from Postgres, not from a hand-built exception: the class and the
SQLSTATE each one arrives with are exactly what the code under test depends on. The
workflow tests skip when Temporal is unreachable (the `temporal` fixture, conftest.py).
"""

import uuid
from collections import Counter
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import pytest
from httpx import AsyncClient
from sqlalchemy import text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from temporalio import activity
from temporalio.client import Client, WorkflowFailureError
from temporalio.exceptions import ApplicationError

from app.applications.workflow import ProcessApplicationInput, ProcessApplicationWorkflow
from app.core.temporal import fail_fast_on_bad_data
from app.jobs.enums import JobStatus
from app.jobs.models import Job
from app.publishing.workflow import PublishJobInput, PublishJobWorkflow
from app.worker import build_worker
from tests.factories import apply, make_candidate, make_job

BAD_DATA = "SELECT 1 / 0"
DROPPED_CONNECTION = "SELECT pg_terminate_backend(pg_backend_pid())"
ALWAYS = 1000


class FailingSessions:
    """A session factory whose sessions hit a real Postgres error, in chosen activities.

    `faults` maps an activity's name to the SQL to run first and on how many attempts.
    `attempts` counts every attempt of each activity, failed or not.
    """

    def __init__(self, engine: AsyncEngine, faults: dict[str, tuple[str, int]]) -> None:
        self._sessions = async_sessionmaker(engine, expire_on_commit=False)
        self._faults = faults
        self.attempts: Counter[str] = Counter()

    @asynccontextmanager
    async def __call__(self) -> AsyncGenerator[AsyncSession]:
        name = activity.info().activity_type
        self.attempts[name] += 1
        sql, times = self._faults.get(name, ("", 0))
        async with self._sessions() as session:
            if self.attempts[name] <= times:
                await session.execute(text(sql))
            yield session


async def _run(temporal: Client, sessions: FailingSessions, workflow_run, data):
    task_queue = f"test-db-errors-{uuid.uuid4()}"
    async with build_worker(temporal, task_queue, sessions):
        return await temporal.execute_workflow(
            workflow_run, data, id=f"test-db-errors-{uuid.uuid4()}", task_queue=task_queue
        )


async def _processing_job(client: AsyncClient, engine: AsyncEngine) -> str:
    """A draft job moved to PROCESSING, as POST /publish would leave it."""
    job = await make_job(client, publish=False)
    async with engine.begin() as conn:
        await conn.execute(
            update(Job).where(Job.id == uuid.UUID(job["id"])).values(status=JobStatus.PROCESSING)
        )
    return job["id"]


# --- The decorator -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sql", "params", "sqlstate"),
    [
        (BAD_DATA, {}, "22012"),  # refused by Postgres
        ("SELECT CAST(:n AS integer)", {"n": 2**40}, "22000"),  # refused by asyncpg, unsent
    ],
)
async def test_bad_data_is_not_retryable(
    session: AsyncSession, sql: str, params: dict, sqlstate: str
) -> None:
    @fail_fast_on_bad_data
    async def step() -> None:
        await session.execute(text(sql), params)

    with pytest.raises(ApplicationError) as failed:
        await step()

    assert failed.value.non_retryable
    assert failed.value.type == "DBAPIError"  # what failure_reason recognises
    assert sqlstate in failed.value.message
    assert isinstance(failed.value.__cause__, DBAPIError)  # the details are not lost


@pytest.mark.parametrize(
    "sqlstate",
    [
        "40P01",  # deadlock
        "57P01",  # Postgres is shutting down
        "55P03",  # a lock not available in time
        "0A000",  # a cached statement made stale by a migration
        "23505",  # IntegrityError: each workflow has its own rule for it
    ],
)
async def test_other_database_errors_are_left_to_the_workflow(
    session: AsyncSession, sqlstate: str
) -> None:
    @fail_fast_on_bad_data
    async def step() -> None:
        await session.execute(
            text(f"DO $$ BEGIN RAISE EXCEPTION 'x' USING ERRCODE = '{sqlstate}'; END $$")
        )

    with pytest.raises(DBAPIError) as failed:
        await step()

    assert failed.value.orig.sqlstate == sqlstate


# --- The workflows -----------------------------------------------------------------------


async def test_processing_stops_on_the_first_bad_data_error(
    client: AsyncClient, engine: AsyncEngine, temporal: Client
) -> None:
    application = (await apply(client, await make_job(client), await make_candidate(client))).json()
    sessions = FailingSessions(engine, {"score_application": (BAD_DATA, ALWAYS)})

    with pytest.raises(WorkflowFailureError):
        await _run(
            temporal,
            sessions,
            ProcessApplicationWorkflow.run,
            ProcessApplicationInput(application_id=application["id"], max_attempts=3),
        )

    # The other step is independent, and still completes.
    assert sessions.attempts == {"score_application": 1, "send_application_received": 1}


async def test_processing_retries_a_dropped_connection(
    client: AsyncClient, engine: AsyncEngine, temporal: Client
) -> None:
    application = (await apply(client, await make_job(client), await make_candidate(client))).json()
    sessions = FailingSessions(engine, {"score_application": (DROPPED_CONNECTION, 2)})

    result = await _run(
        temporal,
        sessions,
        ProcessApplicationWorkflow.run,
        ProcessApplicationInput(application_id=application["id"]),
    )

    assert result.match_score is not None
    assert sessions.attempts["score_application"] == 3


async def test_publishing_stops_on_bad_data_but_its_compensation_does_not(
    client: AsyncClient, engine: AsyncEngine, temporal: Client
) -> None:
    """If recording the failure could give up too, the job would stay PROCESSING."""
    job_id = await _processing_job(client, engine)
    sessions = FailingSessions(
        engine,
        {"store_job_content": (BAD_DATA, ALWAYS), "mark_job_publish_failed": (BAD_DATA, 1)},
    )

    with pytest.raises(WorkflowFailureError):
        await _run(temporal, sessions, PublishJobWorkflow.run, PublishJobInput(job_id=job_id))

    assert sessions.attempts["store_job_content"] == 1
    assert sessions.attempts["mark_job_publish_failed"] == 2
    job = (await client.get(f"/jobs/{job_id}")).json()
    assert job["status"] == "publish_failed"
    assert job["publish_error"].startswith("The database refused the extracted content.")


async def test_publishing_retries_a_dropped_connection(
    client: AsyncClient, engine: AsyncEngine, temporal: Client
) -> None:
    job_id = await _processing_job(client, engine)
    sessions = FailingSessions(engine, {"store_job_content": (DROPPED_CONNECTION, 1)})

    result = await _run(temporal, sessions, PublishJobWorkflow.run, PublishJobInput(job_id=job_id))

    assert result.published
    assert sessions.attempts["store_job_content"] == 2
