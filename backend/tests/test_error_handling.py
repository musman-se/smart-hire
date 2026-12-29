"""What happens when something outside our control fails: the database, a shutdown step,
the worker's connection.

The failures are real where they can be (a refused connection, a query Postgres cancels),
because which exception class each one arrives as is the part that is easy to get wrong.
"""

import logging
from collections.abc import Iterator
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from app import main, worker
from app.applications import service as application_service
from app.applications.errors import DuplicateApplicationError
from app.applications.schemas import ApplicationCreate
from app.auth import cli
from app.core import db
from app.core.db import get_session, is_database_unavailable
from app.jobs import service as job_service
from app.main import app
from tests.conftest import TEST_DATABASE_URL
from tests.factories import apply, make_candidate, make_job

# Nothing listens on port 1, so connecting is refused at once.
NO_DATABASE_URL = "postgresql+asyncpg://nobody:nothing@127.0.0.1:1/none"


@pytest.fixture
def real_get_session(client: AsyncClient, engine: AsyncEngine, monkeypatch) -> Iterator[None]:
    """The app's own get_session, which `client` replaces, on the test database."""
    del app.dependency_overrides[get_session]
    monkeypatch.setattr(db, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    yield


# --- The database, seen from a request -----------------------------------------------------


@pytest.mark.usefixtures("real_get_session")
async def test_a_request_with_the_database_down_is_503(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(
        db, "SessionLocal", async_sessionmaker(create_async_engine(NO_DATABASE_URL))
    )

    with caplog.at_level(logging.ERROR, logger="app.core.db"):
        response = await client.get("/jobs")

    assert response.status_code == 503
    error = response.json()["error"]
    assert error["code"] == "database_unavailable"
    assert error["request_id"]
    assert "127.0.0.1" not in error["message"]  # no internals in the answer
    assert "database_unavailable" in caplog.text


@pytest.mark.usefixtures("real_get_session")
async def test_a_query_postgres_cancels_is_503(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The outage begins inside the route, after the session was handed out."""

    async def slow_query(session, *args, **kwargs):
        await session.execute(text("SET LOCAL statement_timeout = 50"))
        await session.execute(text("SELECT pg_sleep(5), :name"), {"name": "a private name"})

    monkeypatch.setattr(job_service, "list_jobs", slow_query)

    with caplog.at_level(logging.ERROR, logger="app.core.db"):
        response = await client.get("/jobs")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "database_unavailable"
    assert "sqlstate=57014" in caplog.text
    assert "a private name" not in caplog.text


@pytest.mark.usefixtures("real_get_session")
async def test_a_broken_query_is_still_a_500(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bug must not be disguised as an outage: "try again" would never work."""

    async def broken_query(session, *args, **kwargs):
        await session.execute(text("SELECT no_such_column"))

    monkeypatch.setattr(job_service, "list_jobs", broken_query)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(
        transport=transport, base_url="http://test", headers=client.headers
    ) as raw:
        response = await raw.get("/jobs")

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"


@pytest.mark.usefixtures("real_get_session")
async def test_business_errors_pass_through_unchanged(client: AsyncClient) -> None:
    response = await client.post(
        "/auth/login", json={"email": "a@example.com", "password": "x" * 12}
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_credentials"


# --- Which database errors mean "not now" ----------------------------------------------------


async def test_a_full_pool_and_a_killed_connection_are_outages(engine: AsyncEngine) -> None:
    small = create_async_engine(TEST_DATABASE_URL, pool_size=1, max_overflow=0, pool_timeout=0.1)
    try:
        async with small.connect() as held:
            with pytest.raises(Exception) as full:
                async with small.connect():
                    pass
            pid = await held.scalar(text("SELECT pg_backend_pid()"))
            async with engine.connect() as other:
                await other.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
            with pytest.raises(DBAPIError) as killed:
                await held.execute(text("SELECT 1"))
    finally:
        await small.dispose()

    assert is_database_unavailable(full.value)
    assert is_database_unavailable(killed.value)


async def test_bad_data_and_our_own_bugs_are_not_outages(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        with pytest.raises(DBAPIError) as bad_data:
            await conn.execute(text("SELECT 1 / 0"))

    assert not is_database_unavailable(bad_data.value)
    assert not is_database_unavailable(ValueError("a bug"))


# --- The duplicate-application handler ---------------------------------------------------------


async def test_only_the_duplicate_constraint_means_already_applied(
    client: AsyncClient, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = await make_job(client)
    first, second = await make_candidate(client), await make_candidate(client)
    existing = (await apply(client, job, first)).json()
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def not_seen(*args) -> None:
        return None

    # The pre-check misses the first application, as it would in a race: the unique
    # constraint refuses it instead.
    monkeypatch.setattr(application_service, "_existing_application", not_seen)
    async with sessions() as session:
        with pytest.raises(DuplicateApplicationError):
            await application_service.apply_to_job(
                session, job["id"], first["id"], ApplicationCreate()
            )

    # A different constraint (the primary key) is not "already applied".
    monkeypatch.setattr(application_service, "new_id", lambda: existing["id"])
    async with sessions() as session:
        with pytest.raises(IntegrityError):
            await application_service.apply_to_job(
                session, job["id"], second["id"], ApplicationCreate()
            )


# --- Processes: shutdown, the worker, the command line -----------------------------------------


class FakeEngine:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.disposed = False

    async def dispose(self) -> None:
        self.disposed = True
        if self.error:
            raise self.error


async def test_one_failed_shutdown_step_does_not_skip_the_rest(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    closed: list[str] = []

    async def close(name: str) -> None:
        closed.append(name)

    monkeypatch.setattr(main, "engine", FakeEngine(RuntimeError("already gone")))
    monkeypatch.setattr(main, "close_temporal_client", lambda: close("temporal"))
    monkeypatch.setattr(main, "close_redis", lambda: close("redis"))

    with caplog.at_level(logging.ERROR, logger="app.main"):
        async with main.lifespan(app):
            pass

    assert closed == ["temporal", "redis"]
    assert "shutdown_step_failed step=database" in caplog.text


async def test_a_worker_crash_is_logged_and_still_ends_the_process(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def no_temporal() -> None:
        raise RuntimeError("Temporal never came up")

    engine = FakeEngine()
    monkeypatch.setattr(worker, "engine", engine)
    monkeypatch.setattr(worker, "connect", no_temporal)
    # Both change the whole process, which here is the test run.
    monkeypatch.setattr(worker, "configure_logging", lambda *_: None)
    monkeypatch.setattr(worker, "configure_tracing", lambda *_: None)

    with (
        caplog.at_level(logging.ERROR, logger="app.worker"),
        pytest.raises(RuntimeError, match="never came up"),
    ):
        await worker.main()

    assert "worker_crashed" in caplog.text
    assert engine.disposed


def test_the_command_line_says_the_database_is_down(monkeypatch: pytest.MonkeyPatch) -> None:
    down = create_async_engine(NO_DATABASE_URL)
    monkeypatch.setattr(cli, "engine", down)
    monkeypatch.setattr(cli, "SessionLocal", async_sessionmaker(down))
    monkeypatch.setattr(cli, "sys", SimpleNamespace(stdin=SimpleNamespace(read=lambda: "x" * 16)))

    with pytest.raises(SystemExit, match="database is not answering"):
        cli.main(["create-admin", "a@example.com", "--name", "Ada", "--password-stdin"])
