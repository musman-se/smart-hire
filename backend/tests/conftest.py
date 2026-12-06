"""Test fixtures.

These tests run against a real PostgreSQL instance, in a database of their own that is
created fresh for each run and dropped at the end: `smarthire_test_<process id>`. One
per run, because the checkout is often shared — two runs in one database truncated and
dropped each other's tables mid-run. Fresh, because create_all only adds what is
missing: a table or enum left behind by another branch would otherwise linger.

Using the real database rather than SQLite is deliberate. The rules this suite exists to
prove — the unique constraint on (job_id, candidate_id), array containment, native enum
types — either behave differently on SQLite or do not exist there. A test suite that
passes on a database you do not deploy proves very little.

If Postgres is not reachable, every database test skips with a clear message rather than
failing noisily — or, with `pytest --require-infra`, fails (see tests/infra.py).
"""

import os

# Before anything imports `app`, whose settings are read once at import. Forced, not
# defaulted: a developer shell with OTEL_ENABLED=true or METRICS_PORT=9464 must not make
# the suite export spans to a real Jaeger or try to bind a port. Tests that need tracing
# use the `spans` fixture, which installs an in-memory provider instead.
os.environ["OTEL_ENABLED"] = "false"
os.environ["METRICS_PORT"] = "0"
os.environ["TEMPORAL_METRICS_PORT"] = "0"

import asyncio  # noqa: E402
import uuid  # noqa: E402
from collections.abc import AsyncGenerator, Iterator  # noqa: E402

import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from pwdlib import PasswordHash  # noqa: E402
from pwdlib.hashers.argon2 import Argon2Hasher  # noqa: E402
from redis.asyncio import Redis  # noqa: E402
from redis.exceptions import RedisError  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine  # noqa: E402
from temporalio.client import Client  # noqa: E402

from app.applications.processor import get_application_processor  # noqa: E402
from app.auth import security  # noqa: E402
from app.auth import service as auth_service  # noqa: E402
from app.auth.enums import Role  # noqa: E402
from app.auth.models import User  # noqa: E402
from app.auth.security import create_access_token  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.core.db import get_session  # noqa: E402
from app.core.idempotency import IdempotencyStore, get_idempotency_store  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Base  # noqa: E402
from app.publishing.publisher import get_job_publisher  # noqa: E402
from tests.factories import TEST_PASSWORD  # noqa: E402
from tests.fakes import InlineApplicationProcessor, InlineJobPublisher  # noqa: E402

# Imported here as well as loaded as a plugin below; registered first, so pytest can
# still rewrite its asserts.
pytest.register_assert_rewrite("tests.infra")
from tests.infra import infra_unavailable  # noqa: E402

# --require-infra, the infra-skip summary, and the `spans` / `traced_temporal` fixtures.
pytest_plugins = ["tests.infra"]


def _swap_database(url: str, name: str) -> str:
    """Replace the database name in a SQLAlchemy URL, keeping credentials and host."""
    base, _, _ = url.rpartition("/")
    return f"{base}/{name}"


def _database_of(url: str) -> str:
    return url.rpartition("/")[2].split("?")[0]


# Every test truncates tables, and the session ends by dropping the database: pointed
# at the development database or the app's Redis by mistake, that would wipe them.
if settings.test_database_name == _database_of(settings.database_url):
    pytest.exit(
        f"TEST_DATABASE_NAME is the application's own database ({settings.test_database_name})."
        " Tests drop it at the end; choose another name.",
        returncode=2,
    )
if settings.test_redis_url == settings.redis_url:
    pytest.exit(
        "TEST_REDIS_URL is the application's Redis. Tests flush it; use another database "
        "number (the default is /15).",
        returncode=2,
    )

# Set before any test module reads it (pytest imports conftest first), so
# test_migrations.py, which derives its own database from this name, is per-run too.
_TEST_DB_BASE = settings.test_database_name
settings.test_database_name = f"{_TEST_DB_BASE}_{os.getpid()}"
TEST_DB_NAME = settings.test_database_name

TEST_DATABASE_URL = _swap_database(settings.database_url, TEST_DB_NAME)
ADMIN_DATABASE_URL = _swap_database(settings.database_url, "postgres")


@pytest.fixture(scope="session", autouse=True)
def fast_password_hashing() -> Iterator[None]:
    """Argon2id with its real parameters costs about 0.1 s and 64 MiB per hash — by
    design — and the suite registers and signs in hundreds of accounts. The same
    algorithm with minimal cost keeps that to milliseconds. It changes the work factor
    only: hashing and verifying run through exactly the same code."""
    production = security.password_hasher
    security.password_hasher = PasswordHash(
        (Argon2Hasher(time_cost=1, memory_cost=1024, parallelism=1),)
    )
    yield
    security.password_hasher = production


@pytest_asyncio.fixture(scope="session")
async def engine(request: pytest.FixtureRequest) -> AsyncGenerator:
    # CREATE DATABASE cannot run inside a transaction, hence AUTOCOMMIT.
    admin = create_async_engine(ADMIN_DATABASE_URL, isolation_level="AUTOCOMMIT")

    try:
        async with admin.connect() as conn:
            # Databases left by runs that were killed before their teardown: the same
            # name pattern, and nobody connected. A live run always holds connections to
            # its own, so it is never touched.
            leftovers = await conn.scalars(
                text(
                    "SELECT datname FROM pg_database WHERE datname ~ :pattern "
                    "AND datname <> :mine AND datname NOT IN "
                    "(SELECT datname FROM pg_stat_activity WHERE datname IS NOT NULL)"
                ),
                {"pattern": f"^{_TEST_DB_BASE}_[0-9]+(_migrations)?$", "mine": TEST_DB_NAME},
            )
            for leftover in list(leftovers):
                await conn.execute(text(f'DROP DATABASE IF EXISTS "{leftover}"'))
            # A leftover of a killed run that had this process id gets replaced, not
            # reused: the schema must be exactly what the models say.
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{TEST_DB_NAME}" WITH (FORCE)'))
            await conn.execute(text(f'CREATE DATABASE "{TEST_DB_NAME}"'))
    except Exception as exc:  # noqa: BLE001 - any connection failure means "no database"
        await admin.dispose()
        infra_unavailable(
            request.config,
            "postgres",
            f"PostgreSQL unreachable ({type(exc).__name__}). Run: docker compose up -d db",
        )
    finally:
        await admin.dispose()

    test_engine = create_async_engine(TEST_DATABASE_URL)

    # create_all rather than running migrations: this suite tests application behaviour,
    # and the migration is verified separately by `alembic upgrade head` against the dev
    # database. Keeping them apart means a broken migration cannot mask a broken rule.
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    yield test_engine

    await test_engine.dispose()
    admin = create_async_engine(ADMIN_DATABASE_URL, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{TEST_DB_NAME}" WITH (FORCE)'))
    finally:
        await admin.dispose()


@pytest_asyncio.fixture(autouse=True)
async def clean_tables(request: pytest.FixtureRequest) -> AsyncGenerator[None]:
    """Empty every table before each test that uses the database, so ordering cannot
    matter. A test that never asks for the database (scoring, content analysis) skips
    this — and so runs, rather than skipping, when Postgres is down.

    TRUNCATE ... CASCADE is far faster than deleting rows, and resets the tables in one
    statement regardless of foreign keys.
    """
    if "engine" not in request.fixturenames:
        yield
        return
    engine = request.getfixturevalue("engine")
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "TRUNCATE applications, job_skills, candidate_skills, skills, "
                "candidates, jobs, refresh_tokens, users CASCADE"
            )
        )
    yield


@pytest_asyncio.fixture
async def session(engine) -> AsyncGenerator[AsyncSession]:
    """A session for tests that exercise the database directly, bypassing HTTP."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db_session:
        yield db_session


@pytest_asyncio.fixture
async def publisher(engine) -> InlineJobPublisher:
    """The publishing workflow, run inline. Tests may flip `publisher.available`."""
    return InlineJobPublisher(async_sessionmaker(engine, expire_on_commit=False))


@pytest_asyncio.fixture
async def processor(engine) -> InlineApplicationProcessor:
    """Application processing (scoring, confirmation), run inline."""
    return InlineApplicationProcessor(async_sessionmaker(engine, expire_on_commit=False))


@pytest_asyncio.fixture
async def temporal(request: pytest.FixtureRequest) -> Client:
    """A client for the Compose Temporal server; the test skips if it is unreachable."""
    try:
        client = await asyncio.wait_for(
            Client.connect(settings.temporal_address, namespace=settings.temporal_namespace),
            timeout=5,
        )
        await asyncio.wait_for(client.service_client.check_health(), timeout=5)
    except Exception as exc:  # noqa: BLE001 - any failure means "no server to test against"
        infra_unavailable(
            request.config,
            "temporal",
            f"Temporal unreachable ({type(exc).__name__}). Run: docker compose up -d temporal",
        )
    return client


@pytest_asyncio.fixture
async def test_redis() -> AsyncGenerator[Redis]:
    """Redis logical database 15 — never the app's — emptied before each test.

    Not skipped when Redis is down: the idempotency store fails open, so most tests run
    regardless. Tests that need Redis ask for `redis_available` too.
    """
    redis = Redis.from_url(settings.test_redis_url, decode_responses=True, socket_timeout=1)
    try:
        await redis.flushdb()
    except (RedisError, OSError):
        pass
    yield redis
    await redis.aclose()


@pytest_asyncio.fixture
async def redis_available(request: pytest.FixtureRequest, test_redis: Redis) -> None:
    try:
        await test_redis.ping()
    except (RedisError, OSError) as exc:
        infra_unavailable(
            request.config,
            "redis",
            f"Redis unreachable ({type(exc).__name__}). Run: docker compose up -d redis",
        )


@pytest_asyncio.fixture
async def recruiter(engine) -> User:
    """A recruiter account, created the way the CLI creates one."""
    async with async_sessionmaker(engine, expire_on_commit=False)() as db_session:
        return await auth_service.create_staff_account(
            db_session, "recruiter@example.com", TEST_PASSWORD, "Sara Ahmed"
        )


@pytest_asyncio.fixture
async def admin(engine) -> User:
    """An admin account, created the way `create-admin` creates one."""
    async with async_sessionmaker(engine, expire_on_commit=False)() as db_session:
        return await auth_service.create_staff_account(
            db_session, "admin@example.com", TEST_PASSWORD, "Nadia Malik", role=Role.ADMIN
        )


def bearer(user_id: uuid.UUID) -> dict[str, str]:
    """Authorization headers for a user, minted directly rather than by signing in."""
    return {"Authorization": f"Bearer {create_access_token(user_id)}"}


@pytest_asyncio.fixture
async def client(
    engine,
    recruiter: User,
    publisher: InlineJobPublisher,
    processor: InlineApplicationProcessor,
    test_redis: Redis,
) -> AsyncGenerator[AsyncClient]:
    """An HTTP client bound to the app, with its dependencies redirected, signed in as
    a recruiter. A request that should run as a candidate passes that candidate's
    headers (tests.factories.make_candidate returns them); `anonymous` sends none.

    dependency_overrides is FastAPI's seam for exactly this: the app is untouched, but
    every route that asks for a session gets one pointed at the test database, and every
    route that starts a workflow gets the inline publisher.
    """
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def override_get_session() -> AsyncGenerator[AsyncSession]:
        async with factory() as db_session:
            yield db_session

    app.dependency_overrides[get_session] = override_get_session
    app.dependency_overrides[get_job_publisher] = lambda: publisher
    app.dependency_overrides[get_application_processor] = lambda: processor
    app.dependency_overrides[get_idempotency_store] = lambda: IdempotencyStore(
        test_redis, ttl_seconds=3600, lock_seconds=60
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport, base_url="http://test", headers=bearer(recruiter.id)
    ) as async_client:
        yield async_client

    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def anonymous(client: AsyncClient) -> AsyncGenerator[AsyncClient]:
    """The same app and overrides as `client` — they live on the app — with no
    credentials."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as raw:
        yield raw
