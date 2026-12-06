# SmartHire — Backend

Core recruitment platform for SmartHire. **Modules 1 and 2:** foundation and core
services, plus the application workflow and the job publishing pipeline.

Job and candidate management with the brief's three rules — duplicate applications,
eligibility, application limits — enforced under concurrency; job publishing as a
Temporal workflow that extracts structured content; application tracking, scoring and
confirmation; idempotent creates.

## Stack

| Layer | Choice | Why |
|---|---|---|
| Language | Python 3.13 | Assignment stack |
| Framework | FastAPI | ASGI application; derives validation and OpenAPI from type hints |
| Server | Uvicorn | ASGI server; separable from the app |
| Database | PostgreSQL 17 | Constraints, arrays, native enums |
| ORM | SQLAlchemy 2.0 async + asyncpg | Async all the way down, no blocking driver |
| Migrations | Alembic | Reviewable, reversible schema history |
| Config | pydantic-settings | Every setting from an environment variable, validated at startup |
| Workflows | Temporal (Python SDK) | Durable, retried, observable multi-step processes |
| Cache | Redis | Idempotency records with expiry |
| Observability | OpenTelemetry + Prometheus client | Traces to Jaeger over OTLP; metrics scraped by Prometheus — see [docs/OBSERVABILITY.md](../docs/OBSERVABILITY.md) |
| Tests | pytest + httpx | In-process ASGI transport; real Postgres, Temporal and Redis |
| Local infra | Docker Compose | One command to a working stack |

## Running it

### With Docker — everything, one command

```bash
cp .env.example .env          # at the repository root
docker compose up --build
docker compose run --rm seed  # optional: demo data
```

- API: http://localhost:8000
- Interactive docs: http://localhost:8000/docs
- Temporal UI: http://localhost:8233
- Jaeger (traces): http://localhost:16686 · Grafana: http://localhost:3001 · Prometheus: http://localhost:9090
- Postgres: `localhost:5432` · Redis: `localhost:6379`

Compose starts `db`, then a one-shot `migrate` that runs `alembic upgrade head`, and
only then `api` and `worker`. Neither ever runs against an out-of-date schema. The worker
does not hot-reload: `docker compose restart worker` after editing workflow code.

### Configuration

Every setting is an environment variable, read and validated by
[app/core/config.py](app/core/config.py). The root [.env.example](../.env.example) lists
all of them with their defaults. The backend reads the root `.env` and then
`backend/.env` (personal overrides); real environment variables win over both.

`POSTGRES_PASSWORD` is the one setting with no default in code: the backend and Compose
both refuse to start without it (or, for the backend, a full `DATABASE_URL`). With
`ENVIRONMENT=production`, the backend also refuses `PUBLISHING_FAULT_RATE` above 0.

| Group | Variables |
|---|---|
| Database | `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` — or one `DATABASE_URL` |
| Pool | `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `DB_POOL_TIMEOUT_SECONDS`, `DB_POOL_RECYCLE_SECONDS`, `DB_ECHO` |
| App | `APP_NAME`, `ENVIRONMENT`, `LOG_LEVEL` |
| Rules | `MAX_APPLICATIONS_PER_CANDIDATE`, `DEFAULT_PAGE_SIZE`, `MAX_PAGE_SIZE` |
| Temporal | `TEMPORAL_ADDRESS`, `TEMPORAL_NAMESPACE`, `TEMPORAL_TASK_QUEUE` |
| Workflows | `PUBLISHING_MAX_ATTEMPTS`, `PUBLISHING_FAULT_RATE`, `APPLICATION_PROCESSING_MAX_ATTEMPTS`, `WORKER_SHUTDOWN_GRACE_SECONDS` |
| Redis | `REDIS_URL`, `REDIS_TIMEOUT_SECONDS`, `IDEMPOTENCY_TTL_SECONDS`, `IDEMPOTENCY_LOCK_SECONDS` |
| Observability | `OTEL_ENABLED`, `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_TRACES_SAMPLER_ARG`, `METRICS_PORT`, `TEMPORAL_METRICS_PORT`, `LOG_FORMAT` — see [OBSERVABILITY.md §10](../docs/OBSERVABILITY.md#10-settings) |
| Tests | `TEST_DATABASE_NAME`, `TEST_REDIS_URL` |

### Without Docker — API local, Postgres in a container

```bash
docker compose up -d db

python -m venv .venv
.\.venv\Scripts\Activate.ps1      # PowerShell. macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"

alembic upgrade head
uvicorn app.main:app --reload
python -m app.worker              # in a second terminal, with Temporal running
```

## API

All paths, with the interactive version at `/docs` (sign in with `/auth/login`, then
paste the access token into **Authorize**).

### Authentication

Every endpoint needs `Authorization: Bearer <access token>` except the first four of
these, the two invitation endpoints, and the health probes:

| Method | Path | Purpose |
|---|---|---|
| POST | `/auth/register` | A candidate creates their account and profile. Does not sign in |
| POST | `/auth/login` | Email + password → access token (15 min) + refresh token |
| POST | `/auth/refresh` | Refresh token → a new pair. Each refresh token works once |
| POST | `/auth/logout` | End the session: its refresh token is deleted |
| GET | `/auth/me` | The signed-in user (requires a token) |
| POST | `/auth/change-password` | Current + new password (requires a token). Ends every session and returns a new pair for the caller |
| POST | `/auth/invitations/preview` | An invitation token → whose invitation it is (name, email, expiry) |
| POST | `/auth/invitations/accept` | Token + new password → the invited recruiter's password is set, and they are signed in |

Nobody signs up as staff over HTTP. Each installation creates its first admin from the
command line, which creates the account and profile together and prompts for the
password; after that, admins invite recruiters (`POST /recruiters`). `create-recruiter`
does the same for a recruiter, for scripts:

```bash
docker compose exec api python -m app.auth.cli create-admin owner@example.com --name "Nadia Malik"
docker compose exec api python -m app.auth.cli create-recruiter alice@example.com --name "Alice Ahmed"
```

**Roles.** A recruiter manages jobs, publishing and the hiring pipeline, and reads every
candidate and application. An admin does all of that and manages the hiring team. A candidate reads published jobs, applies as themselves, and
reads, edits and withdraws only their own profile and applications — without the match
score or the recruiter's stage notes. A closed job stays readable to the candidates who
applied to it; reopened as a draft it is hidden again, from them too, until it is
republished — a draft may be rewritten for another role. Candidates never see a job's
`publish_error`. Another user's profile or application, or a job a candidate could never
have seen, answers 404, as if it did not exist. Full table:
[ARCHITECTURE.md §4.25](../docs/ARCHITECTURE.md#425-secure-by-default-roles-at-the-boundary-404-for-other-peoples-data).

### Jobs

| Method | Path | Purpose |
|---|---|---|
| GET | `/jobs` | List. Filters: `status`, `skill`, `search`, `limit`, `offset`. Candidates get published jobs only |
| POST | `/jobs` | Create — always as a draft |
| GET | `/jobs/status-counts` | Recruiters: how many jobs in each status, in one request |
| GET | `/jobs/{job_id}` | Fetch one |
| PATCH | `/jobs/{job_id}` | Partial update; unsent fields untouched |
| DELETE | `/jobs/{job_id}` | Delete; applications cascade |
| POST | `/jobs/{job_id}/publish` | **202** — starts the publishing workflow; job → `processing`. On a published job, re-runs the analysis (it stays published) |
| GET | `/jobs/{job_id}/publication` | Job status + workflow status + live step |
| GET | `/jobs/{job_id}/content` | Extracted sections, keywords, mentioned skills |
| POST | `/jobs/{job_id}/close` | → closed |
| POST | `/jobs/{job_id}/reopen` | closed → draft |

### Candidates

| Method | Path | Purpose |
|---|---|---|
| GET | `/candidates` | List (recruiters). Filters: `skill`, `search`, `min_experience`, and `ids` (repeat it, up to 100) to fetch many by id in one request |
| GET | `/candidates/{candidate_id}` | Fetch one — a candidate only their own |
| PATCH | `/candidates/{candidate_id}` | Update your profile (email excluded) |
| DELETE | `/candidates/{candidate_id}` | Delete your account, profile and applications |

A candidate's id is their account's id, so `/auth/me` gives it. Registering is
`POST /auth/register`.

### Recruiters

| Method | Path | Purpose |
|---|---|---|
| GET | `/recruiters/me` | Your profile (recruiter or admin): name, title, email |
| PATCH | `/recruiters/me` | Update your name or title (email excluded) |
| GET | `/recruiters` | Admin: the whole hiring team, with each person's status (active, invited, deactivated) |
| POST | `/recruiters` | Admin: add a recruiter (email, name, title). Returns an invitation token, shown once |
| POST | `/recruiters/{recruiter_id}/invitation` | Admin: a new link for someone who has not set a password; the old one stops working |
| POST | `/recruiters/{recruiter_id}/deactivate` | Admin: they can no longer sign in, and every session ends at once |
| POST | `/recruiters/{recruiter_id}/reactivate` | Admin: they sign in with their old password again |

A staff profile is created with its account: by an admin's invitation, or by the CLI.

### Applications

| Method | Path | Purpose |
|---|---|---|
| POST | `/jobs/{job_id}/applications` | Apply as the signed-in candidate — enforces all three rules |
| GET | `/jobs/{job_id}/applications` | Applications for one job |
| GET | `/applications` | List. Filters: `job_id`, `candidate_id`, `stage`. A candidate gets their own |
| GET | `/applications/stage-counts` | Recruiters: how many applications in each stage, across all jobs or one `job_id` |
| GET | `/applications/job-counts` | Recruiters: applications received per job (repeat `job_id`, up to 100) |
| GET | `/applications/{application_id}` | Fetch one |
| POST | `/applications/{application_id}/stage` | Advance through the pipeline |
| DELETE | `/applications/{application_id}` | Withdraw (the candidate) — moves to `withdrawn`, keeps the row |
| GET | `/applications/{application_id}/history` | Every stage change, oldest first |
| GET | `/applications/{application_id}/notifications` | Messages sent about it |
| POST | `/applications/{application_id}/process` | **202** — (re)run scoring and the confirmation |

`POST /jobs` and `POST /jobs/{job_id}/applications` accept an `Idempotency-Key` header:
a retry with the same key and body, from the same user, gets the original response
(marked `Idempotent-Replayed: true`) and performs nothing twice. Registration does not:
its body carries a password — see `app/auth/router.py`.

### Skills

| Method | Path | Purpose |
|---|---|---|
| GET | `/skills` | The shared skill vocabulary. Filter: `search` (prefix) |

Skills are created implicitly when a job or candidate first lists one.

### Health

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | Liveness — process is up. Checks nothing else. |
| GET | `/health/ready` | Readiness — 503 if Postgres is unreachable |

Separate on purpose: a liveness probe that checks the database reports the API as dead
during a brief database blip, and an orchestrator then restarts a healthy process.

Neither probe is traced: they are polled every few seconds and would bury real requests
in Jaeger (the readiness check's own SQL is suppressed too).

## Errors

Every failure — including FastAPI's own validation errors — returns one shape:

```json
{
  "error": {
    "code": "duplicate_application",
    "message": "This candidate has already applied to this job.",
    "request_id": "74dfeaec055e4a57b4ab96de62c473d1",
    "trace_id": "80c96c3b69294e06474ed9d559fc7150"
  }
}
```

`code` is stable and safe to branch on. `request_id` appears on every log line for that
request and in the `X-Request-ID` response header. `trace_id` is the OpenTelemetry trace
of the request — open it in Jaeger to see every span, the worker's included — and is
also in the `X-Trace-ID` header. It is `null` only when tracing is off; with tracing on
every request has one, but Jaeger holds the trace only if the request was sampled
(`OTEL_TRACES_SAMPLER_ARG`), so at a production ratio most ids are for the logs. See [docs/OBSERVABILITY.md](../docs/OBSERVABILITY.md#2-following-one-request-trace-walk-through).

| Code | HTTP | Meaning |
|---|---|---|
| `validation_error` | 422 | Request body or query failed schema validation |
| `not_authenticated` | 401 | No access token |
| `invalid_token` | 401 | Access token forged, expired, or its user deleted — refresh, then sign in |
| `invalid_credentials` | 401 | Wrong email or password (one answer for both) |
| `invalid_refresh_token` | 401 | Refresh token unknown, expired or already used — sign in |
| `forbidden` | 403 | Your role cannot do this |
| `invalid_current_password` | 403 | Changing the password with the wrong current one. Not a 401: the token is fine |
| `not_found` | 404 | No such job, candidate, or application — or not yours to see |
| `duplicate_email` | 409 | An account with this email already exists |
| `duplicate_application` | 409 | Candidate already applied to this job |
| `job_not_open` | 409 | The job's state refuses it: applying to a job that is not `published`, editing one that is `processing` or `closed`, publishing a closed job, reopening one that is not closed |
| `not_eligible` | 422 | Experience or skills do not meet the job's requirements |
| `application_limit_reached` | 409 | Candidate is at their active application limit |
| `job_capacity_reached` | 409 | Job hit its `max_applications` cap |
| `invalid_stage_transition` | 409 | Illegal move through the hiring pipeline |
| `idempotency_in_progress` | 409 | Same Idempotency-Key, first request still running |
| `idempotency_key_reused` | 422 | Same Idempotency-Key, different body |
| `workflow_unavailable` | 503 | Temporal unreachable; nothing was changed |
| `internal_error` | 500 | Unexpected; details are logged, not returned |

## Business rules

**Duplicate applications.** A unique constraint on `(job_id, candidate_id)`. The service
also pre-checks to return a friendly 409 on the common path, but the constraint is what
makes the rule true — two concurrent requests can both pass a Python check before either
writes.

**Eligibility.** The job must be `published` (not `processing`); the candidate must meet
`min_experience_years`; if the job lists `required_skills`, the candidate must have at
least one of them.

**Application limits.** A candidate may hold `MAX_APPLICATIONS_PER_CANDIDATE` (default 10)
applications in non-terminal stages. `hired`, `rejected` and `withdrawn` do not count, so
a rejected candidate is not locked out. Applications to a *closed* job still count: closing
stops intake, it does not end the pipeline — the recruiter may still hire from it. A
candidate frees the slot by withdrawing. A job may also set `max_applications` as its own
cap. Both counts are taken under row locks, so they hold under concurrent requests.
Applying twice is always answered `duplicate_application`, checked before every other
rule — not "job full" or "not eligible", which can become true after someone applied.

**Stage machine.** `applied → screening → interview → offer → hired`, with `rejected`
(the recruiter's decision) and `withdrawn` (the candidate's) reachable from any active
stage. All three terminal stages are final. Skipping a stage is rejected, so the
conversion funnel that later modules report describes what actually happened. Every
move is recorded in the application's history.

## Layout

Organised by domain, then by layer — see
[ARCHITECTURE.md §2](../docs/ARCHITECTURE.md#2-packages-and-layers).

```
app/
├── main.py            FastAPI app: middleware, handlers, router table
├── worker.py          Temporal worker: registers every workflow and activity
├── models.py          Model registry, read by Alembic
├── health.py          Liveness and readiness (Postgres, Temporal, Redis)
├── core/              config, db, base models, errors, schemas, pagination, logging,
│                      temporal client, redis client, idempotency,
│                      telemetry (tracing setup, redacting exporter), metrics
│                      (every metric + HTTP middleware), redact (masking rules),
│                      process (common start-up for non-HTTP processes)
├── auth/              users and refresh tokens · security (hashing, JWTs) ·
│                      dependencies (who is calling) · router · cli
├── jobs/              models · schemas · service · router · errors · enums
├── publishing/        content analysis · activities · workflow · publisher · router
├── candidates/        models · schemas · service · router · errors
├── applications/      models · schemas · service · router · errors · enums
│                      scoring · activities · workflow · processor
├── notifications/     the record of every message sent
└── skills/            models · schemas · service · router
migrations/            Alembic revisions — see docs/MIGRATIONS.md
tests/
```

Each domain's `schemas.py` and `models.py` stay separate. Services take a session and
raise their domain's `DomainError` subclasses, so they are callable from a Temporal
activity or a worker without dragging FastAPI along.

## Tests

```bash
docker compose up -d db     # the suite needs a real Postgres
pytest
```

215 tests. They run against a `smarthire_test` database, created on demand, whose tables
are dropped at the end; `test_migrations.py` replays the whole migration history against its own
scratch database. Deliberately not SQLite: the unique constraint, array containment and native
enums either behave differently there or do not exist, and a suite that passes on a
database you do not deploy proves very little.

```bash
ruff check .                # lint
alembic upgrade head        # apply migrations
alembic downgrade -1        # roll one back
alembic check               # fail if models and migrations disagree
```

## Documentation

- [Product Requirements Document](../docs/PRD.md)
- [Architecture and design decisions](../docs/ARCHITECTURE.md)
- [Database design — normalisation, indexes, concurrency](../docs/DATABASE.md)
- [How migrations work](../docs/MIGRATIONS.md)
- [Workflows — publishing and application processing](../docs/WORKFLOWS.md)
- [Observability — traces, metrics, dashboards, alerts, logs](../docs/OBSERVABILITY.md)

## Module roadmap

| Module | Scope | Status |
|---|---|---|
| 1 | Foundation + core services | **Complete** — authentication added after review |
| 2 | Application workflow + publishing pipeline | **Complete** — see [docs/WORKFLOWS.md](../docs/WORKFLOWS.md) |
| 3 | Event-driven system + observability | Next |
| 4 | Semantic layer — embeddings, vector search | Later |
| 5 | AI assistant — LangGraph, recommendations | Later |
