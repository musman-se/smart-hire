"""Application settings — every tunable value, read from environment variables.

Pydantic reads each field from an environment variable of the same name
(case-insensitive): `db_pool_size` is set by `DB_POOL_SIZE`. The `.env` files listed in
model_config are read too, for local development; real environment variables win over
them.
Values are validated at startup, so `DB_POOL_SIZE=lots` stops the process immediately
instead of failing on the first query.

The rule this file exists to enforce: **no other module reads os.environ, and no other
module hard-codes a value that differs between environments.** Hosts, ports,
credentials, pool sizes and business limits all come from here.

Every variable is listed, with its default, in `.env.example` at the repository root.
"""

from functools import cached_property
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL

# The key .env.example ships with. Fine on a laptop; refused when ENVIRONMENT=production.
# tests/test_hardening.py checks the two copies agree.
EXAMPLE_JWT_SECRET_KEY = "local-development-only-replace-me-0123456789abcdef"


# backend/, whatever the working directory: app/core/config.py is two levels below it.
_BACKEND_DIR = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        # The repository root's .env (one file for Compose and the backend alike), then
        # backend/.env for personal overrides. Later files win; real environment
        # variables win over both. Missing files are skipped. Anchored to this file,
        # not to the directory the process happens to start in.
        env_file=(_BACKEND_DIR.parent / ".env", _BACKEND_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Application ---------------------------------------------------------------
    app_name: str = "SmartHire API"
    # Where the process runs. "production" turns on the stricter checks in
    # _check_consistency; every environment logs it at startup.
    environment: Literal["local", "docker", "test", "production"] = "local"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

    # --- Observability (docs/OBSERVABILITY.md) -----------------------------------------
    # Traces: every request, SQL statement, Redis command and Temporal step becomes a span,
    # sent to Jaeger. Off by default, so a laptop without Jaeger and the test suite send
    # nothing; Compose turns it on. Off, the trace id in logs and error bodies is absent.
    otel_enabled: bool = False
    # Where spans go: the base URL of an OTLP/HTTP receiver; "/v1/traces" is appended.
    # OTEL_EXPORTER_OTLP_ENDPOINT and OTEL_TRACES_SAMPLER_ARG deliberately share the
    # standard OpenTelemetry names and meaning, but they are read here and passed
    # explicitly, so the SDK's own environment parsing never decides anything.
    otel_exporter_otlp_endpoint: str = "http://localhost:4318"
    # The fraction of new traces recorded (0.0-1.0). A request that arrives carrying a
    # sampled trace is always recorded, so a trace is never cut in half between the API
    # and the worker. 1.0 suits development; production usually wants 0.05-0.1, and is
    # warned (not refused) when left at 1.0.
    otel_traces_sampler_arg: float = Field(default=1.0, ge=0.0, le=1.0)
    # The port each long-running process serves Prometheus metrics on, inside its
    # container (never published, never an API route). 0 turns the server off: tests,
    # and a second process on the same host that would otherwise fail to bind.
    metrics_port: int = Field(default=0, ge=0, le=65535)
    # The worker's second metrics port, served by the Temporal SDK itself (workflow and
    # activity counts and latencies). 0 = off. Must differ from METRICS_PORT.
    temporal_metrics_port: int = Field(default=0, ge=0, le=65535)
    # "text" reads well in a terminal; "json" is one object per line, which a log
    # collector parses without regular expressions. Compose uses json.
    log_format: Literal["text", "json"] = "text"

    # --- Database ------------------------------------------------------------------
    # The connection is described by its parts, so Docker Compose can hand the same
    # POSTGRES_* variables to the database container and to the API, overriding only
    # POSTGRES_HOST. Inside Compose the host is the service name "db"; on your machine
    # it is "localhost".
    postgres_host: str = "localhost"
    postgres_port: int = Field(default=5432, ge=1, le=65535)
    postgres_user: str = "smarthire"
    # No default: a credential is never baked into the code. Required unless
    # DATABASE_URL supplies the whole connection (see _check_consistency).
    postgres_password: SecretStr | None = None
    postgres_db: str = "smarthire"

    # A full SQLAlchemy URL. When set it wins over the parts above — useful for a
    # managed database that hands you one connection string.
    database_url_override: str | None = Field(default=None, alias="DATABASE_URL")

    # Echo every SQL statement. Useful while learning; refused in production, because it
    # logs every parameter too — password hashes, emails, token hashes.
    db_echo: bool = False

    # Connection pool. Each API process keeps up to pool_size + max_overflow connections
    # open, so (replicas x that sum) must stay under Postgres' max_connections.
    db_pool_size: int = Field(default=5, ge=1)
    db_max_overflow: int = Field(default=10, ge=0)
    db_pool_timeout_seconds: float = Field(default=30, gt=0)
    # Recycle connections older than this, before a firewall or proxy silently drops
    # an idle one. -1 disables recycling.
    db_pool_recycle_seconds: int = -1

    # --- Authentication --------------------------------------------------------------
    # The key that signs access tokens. No default, like POSTGRES_PASSWORD: anyone who
    # knows it can mint a token for any user, so it must never be in the code. At least
    # 32 characters; generate one with
    #   python -c "import secrets; print(secrets.token_urlsafe(48))"
    jwt_secret_key: SecretStr | None = None
    # An access token cannot be revoked before it expires, so it is kept short. The
    # refresh token, which can be revoked, carries the session between them.
    access_token_minutes: int = Field(default=15, ge=1, le=60)
    refresh_token_days: int = Field(default=14, ge=1, le=90)
    # A refresh token presented again this soon after it was rotated is refused, but not
    # taken for theft: it is almost always its own client — a retry after a lost
    # response, or a page reloaded mid-refresh. Later than this, every session ends.
    refresh_reuse_grace_seconds: int = Field(default=10, ge=0, le=60)
    # Threads that hash passwords (Argon2id: ~0.1 s of CPU and 64 MiB each). Sign-ins
    # beyond this many at once queue rather than take more CPU and memory.
    password_hash_workers: int = Field(default=4, ge=1, le=32)
    # How long an admin's invitation link stays usable. The new recruiter sets their own
    # password through it, so it is as sensitive as a password-reset link.
    invitation_ttl_hours: int = Field(default=72, ge=1, le=720)

    # --- Requests ----------------------------------------------------------------------
    # The largest request body accepted; larger ones get 413. See app/core/limits.py.
    max_request_bytes: int = Field(default=1_048_576, ge=64 * 1024)

    # --- Temporal (workflow orchestration) ------------------------------------------
    # host:port of the Temporal server's gRPC frontend. Compose overrides it to
    # temporal:7233 inside its network.
    temporal_address: str = "localhost:7233"
    # A namespace isolates workflows, like a database within a server.
    temporal_namespace: str = "default"
    # Workers poll a task queue by name; the API starts workflows on the same name. A
    # mismatch is silent: workflows wait forever for a worker that never polls.
    temporal_task_queue: str = "smarthire"

    # --- Redis ---------------------------------------------------------------------
    # Compose overrides the host to "redis" inside its network.
    redis_url: str = "redis://localhost:6379/0"
    redis_timeout_seconds: float = Field(default=1.0, gt=0)

    # --- Idempotency keys ------------------------------------------------------------
    # How long a completed request's response is kept for replay.
    idempotency_ttl_seconds: int = Field(default=86_400, ge=60)
    # How long an in-progress claim lasts if the process dies before finishing.
    idempotency_lock_seconds: int = Field(default=60, ge=1)

    # --- Publishing workflow ---------------------------------------------------------
    # Attempts per activity before a publish is given up and the job marked failed.
    publishing_max_attempts: int = Field(default=5, ge=1, le=20)
    # Fraction of activity attempts that fail on purpose, to demonstrate retries.
    # Zero outside a demo.
    publishing_fault_rate: float = Field(default=0.0, ge=0.0, le=1.0)

    # --- Worker -------------------------------------------------------------------
    # On SIGTERM the worker stops polling and gives activities already running this long
    # to finish; whatever is still running after that is cancelled, and Temporal retries
    # it. Keep it below the container's stop_grace_period, or Docker kills the process
    # first.
    worker_shutdown_grace_seconds: float = Field(default=20.0, ge=0)

    # --- Application processing workflow ---------------------------------------------
    # Attempts per activity (scoring, the confirmation message). 0, the default, means
    # no limit: both are idempotent and nobody waits on them, so they keep retrying —
    # once a minute at most — until the database answers. A limit turned a short
    # database outage into applications that were never scored or confirmed.
    application_processing_max_attempts: int = Field(default=0, ge=0, le=20)

    # --- Business rules ------------------------------------------------------------
    # How many applications a candidate may have open at once. Applications in a terminal
    # stage (hired, rejected) do not count, so a rejected candidate is not locked out.
    max_applications_per_candidate: int = Field(default=10, ge=1)

    # Default page size and hard ceiling for list endpoints. The ceiling exists so a
    # client cannot request limit=1000000 and pull the whole table into memory.
    default_page_size: int = Field(default=20, ge=1)
    max_page_size: int = Field(default=100, ge=1)

    # --- Tests ---------------------------------------------------------------------
    # The suite creates this database on the same server if missing, and drops its
    # tables afterwards.
    test_database_name: str = "smarthire_test"
    # A separate Redis logical database (0-15 exist by default), flushed by the tests.
    test_redis_url: str = "redis://localhost:6379/15"

    @model_validator(mode="after")
    def _check_consistency(self) -> "Settings":
        """Mistakes that would otherwise pass startup and break requests later."""
        if self.default_page_size > self.max_page_size:
            raise ValueError(
                f"DEFAULT_PAGE_SIZE ({self.default_page_size}) cannot exceed "
                f"MAX_PAGE_SIZE ({self.max_page_size})"
            )
        for name in ("redis_url", "test_redis_url"):
            if not getattr(self, name).startswith(("redis://", "rediss://", "unix://")):
                raise ValueError(f"{name.upper()} must start with redis://, rediss:// or unix://")
        if self.postgres_password is None and not self.database_url_override:
            raise ValueError(
                "POSTGRES_PASSWORD is not set. Copy .env.example to .env at the repository "
                "root, or set POSTGRES_PASSWORD (or DATABASE_URL) in the environment"
            )
        if self.jwt_secret_key is None:
            raise ValueError(
                "JWT_SECRET_KEY is not set. Add it to .env at the repository root (see "
                ".env.example), or set it in the environment"
            )
        # HS256 is only as strong as its key; a short one can be brute-forced offline from
        # any token the attacker holds.
        if len(self.jwt_secret_key.get_secret_value()) < 32:
            raise ValueError("JWT_SECRET_KEY must be at least 32 characters")
        # The example key is public — it is in the repository — so in production it would
        # let anyone mint a token for any user.
        if (
            self.environment == "production"
            and self.jwt_secret_key.get_secret_value() == EXAMPLE_JWT_SECRET_KEY
        ):
            raise ValueError("JWT_SECRET_KEY is the example value from .env.example")
        # A demo setting that is harmless locally and wrong in production: failing here
        # beats discovering it from publishes that fail on purpose.
        if self.environment == "production" and self.publishing_fault_rate > 0:
            raise ValueError("PUBLISHING_FAULT_RATE must be 0 when ENVIRONMENT=production")
        if self.environment == "production" and self.db_echo:
            raise ValueError("DB_ECHO must be off when ENVIRONMENT=production")
        if not self.otel_exporter_otlp_endpoint.startswith(("http://", "https://")):
            raise ValueError("OTEL_EXPORTER_OTLP_ENDPOINT must start with http:// or https://")
        # The base URL; configure_telemetry appends /v1/traces, and "//v1" would 404.
        self.otel_exporter_otlp_endpoint = self.otel_exporter_otlp_endpoint.rstrip("/")
        # Two servers cannot bind one port: the worker would fail to start its second.
        if self.metrics_port and self.metrics_port == self.temporal_metrics_port:
            raise ValueError(
                f"METRICS_PORT and TEMPORAL_METRICS_PORT cannot both be {self.metrics_port}"
            )
        return self

    @cached_property
    def database_url(self) -> str:
        """The URL the engine and Alembic connect with.

        Built with SQLAlchemy's URL.create rather than an f-string, so a password
        containing "@" or "/" is escaped instead of corrupting the URL.
        """
        if self.database_url_override:
            return self.database_url_override
        assert self.postgres_password is not None  # enforced by _check_consistency
        return URL.create(
            drivername="postgresql+asyncpg",
            username=self.postgres_user,
            password=self.postgres_password.get_secret_value(),
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        ).render_as_string(hide_password=False)


settings = Settings()
