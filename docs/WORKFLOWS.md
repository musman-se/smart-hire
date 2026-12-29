# SmartHire — Workflows

**Module 2: Application Workflow + Publishing Pipeline** · 18 October 2026

How SmartHire runs its two background workflows on Temporal, and how each one stays
correct when something fails halfway. The data model behind them is in
[DATABASE.md](DATABASE.md); the overall shape in [ARCHITECTURE.md](ARCHITECTURE.md).

---

## 1. Why a workflow engine

Publishing a job is four steps: extract skills and keywords, break the description into
parts, store the result, mark the job ready. Done inside the HTTP request, any failure
between steps leaves a half-published job, a crash loses the work in flight, and a slow
step holds the recruiter's browser open.

Temporal turns those steps into a **durable workflow**: the server records the result of
every completed step, retries failed steps with backoff, and if a worker dies, another
replays the record and resumes from the next step. The API only *starts* the workflow and
answers `202 Accepted`.

| Without Temporal | With Temporal |
|---|---|
| Hand-written retry loops around every call | One retry policy per workflow, declared once |
| Crash mid-way = lost work, inconsistent state | Crash mid-way = resume from the last completed step |
| "Is it running? Did it fail? Why?" — grep logs | Every run, input, attempt and error browsable at http://localhost:8233 |
| Two clicks start two runs | One workflow id per job: the second click replaces the first run, so only one ever runs |

### The vocabulary

| Term | Meaning here |
|---|---|
| **Workflow** | The orchestration: which steps, in what order, what to do on failure. `PublishJobWorkflow`, `ProcessApplicationWorkflow`. Must be deterministic. |
| **Activity** | One step that does real work — here, database reads and writes. May fail; is retried; runs **at least once**. |
| **Worker** | The process that runs workflow and activity code (`app/worker.py`, Compose service `worker`). Stateless: kill it and nothing is lost. |
| **Task queue** | The named queue (`smarthire`) the server puts tasks on and workers poll. |
| **Workflow id** | A business-meaningful id (`publish-job-<job id>`). Temporal allows one *running* workflow per id. |
| **History** | The server's record of every event in a run. Replaying it rebuilds the workflow's state after a crash. |

## 2. Topology

```mermaid
flowchart LR
    Browser --> web["web · nginx"] --> api["api · FastAPI"]
    api -->|start workflow| temporal[("temporal<br/>server + UI :8233")]
    worker["worker · app/worker.py"] -->|poll task queue| temporal
    api --> db[("db · Postgres")]
    worker --> db
    api --> redis[("redis<br/>idempotency keys")]
```

The API and the worker are the same image running different commands. Neither talks to
the other: they meet only through Temporal and Postgres.

## 3. PublishJob

```mermaid
sequenceDiagram
    participant R as Recruiter
    participant API
    participant DB as Postgres
    participant T as Temporal
    participant W as Worker
    R->>API: POST /jobs/{id}/publish
    API->>DB: lock job · draft → processing · commit
    API->>T: start PublishJob(id = publish-job-{id}, TERMINATE_EXISTING)
    API-->>R: 202 · status processing
    T->>W: tasks
    par
        W->>DB: extract_skills_and_keywords
    and
        W->>DB: break_down_description
    end
    W->>DB: store_job_content (one transaction, replace-all)
    W->>DB: mark_job_published (only if still processing)
    Note over W,DB: an activity out of retries → mark_job_publish_failed
```

| Step | Does | Idempotent because |
|---|---|---|
| `extract_skills_and_keywords` | Matches the text against the skill vocabulary; ranks keywords | Read-only |
| `break_down_description` | Splits into summary / responsibilities / requirements / benefits | Read-only |
| `store_job_content` | Replaces the job's sections, keywords and extracted skills | Delete-then-insert in **one transaction**: all or nothing, same result every run |
| `mark_job_published` | `processing → published`, sets `published_at` | Compare-and-set: `UPDATE ... WHERE status = 'processing'` — a second run changes nothing |
| `mark_job_publish_failed` | `processing → publish_failed` + reason | Same compare-and-set |

**Retries:** 1 s, 2 s, 4 s, 8 s ... capped at 20 s, up to `PUBLISHING_MAX_ATTEMPTS` (5)
per activity. A deleted job raises a *non-retryable* error and fails at once, and so does
data Postgres rejects (`fail_fast_on_bad_data`, `core/temporal.py`). The
compensation step, `mark_job_publish_failed`, is the exception: it retries **without
limit** (backing off to a minute), because if it could give up, the job would stay
`processing` with nothing running.

**No execution timeout.** A run waiting for a worker should wait — that is the durability
the workflow exists for. A workflow timeout would end it with no compensation, stranding
the job; the activities' own timeouts bound the actual work.

**The newest request wins.** Every start uses the `TERMINATE_EXISTING` conflict policy:
a run already in flight is replaced. Attaching to it instead (`USE_EXISTING`) could let
an old run — started for text since edited, or before a close and reopen — publish
stale content. Nothing is lost by replacing a run: every step reads the job fresh and is
idempotent.

**The analysis itself** (`app/publishing/content.py`) is pure functions — strings in,
data out — so it is deterministic, unit-tested in milliseconds, and explainable line by
line. Module 4 replaces spelling-matching with embeddings behind the same activities.

### Updates

Editing the title, description or required skills of a *published* job starts the same
workflow, replacing any run in flight: the newest edit wins, and the job **stays
published** throughout. A job that is `processing` cannot be
edited — the workflow is reading that text.

## 4. ProcessApplication

```mermaid
sequenceDiagram
    participant C as Candidate
    participant API
    participant DB as Postgres
    participant T as Temporal / worker
    C->>API: POST /jobs/{id}/applications
    API->>DB: lock job + candidate · rules · INSERT application + history row · commit
    API->>T: start ProcessApplication (best effort)
    API-->>C: 201
    par
        T->>DB: score_application → match_score
    and
        T->>DB: send_application_received → notifications row
    end
```

The application is **never part of the workflow**. It is committed in the request, so it
is safe the moment the 201 is sent; scoring and the confirmation are follow-up work that
may lag, retry or fail without touching it.

- **Scoring** (`app/applications/scoring.py`): required skills 60%, experience 25%, other
  skills the description mentions 15% — using the publishing workflow's extracted skills.
  Scores rank candidates within one job.
- **Notification**: a row in `notifications` with a unique `dedupe_key`
  (`application_received:<id>`), inserted with `ON CONFLICT DO NOTHING`. Activities run
  at least once; this turns a second run into a no-op, so a candidate never gets two
  emails. Delivery is simulated (logged); a real provider would receive the same key as
  its own idempotency key.
- **Analytics** updates are Module 3's: Kafka consumers of application events.

## 5. Failure modes

Every row was tested, most of them against the real stack. The start policies
(`TERMINATE_EXISTING` for publishing, `USE_EXISTING` for processing) are tested against
the real Temporal server, not only through the inline fakes the API tests use.

| What fails | What happens | Where it is proven |
|---|---|---|
| An activity, transiently | Retried with backoff; the recruiter never sees it | `test_transient_failures_are_retried_until_they_succeed` |
| An activity, every attempt | Compensation: job → `publish_failed` + reason; run marked Failed — after the backoff waits, 1 + 2 + 4 + 8 = 15 s with 5 attempts | `test_exhausted_retries_mark_the_job_failed`; live with `PUBLISHING_FAULT_RATE=1` |
| The worker, mid-publish | Job waits in `processing`; a restarted worker resumes and finishes | Live: worker stopped, publish, worker started → published within seconds |
| Temporal, when publishing | Status change reverted; `503 workflow_unavailable`; nothing half-done | `test_engine_outage_changes_nothing` |
| Temporal, when applying | Application still `201`; unscored; `POST /applications/{id}/process` recovers | `test_an_engine_outage_does_not_fail_the_application` |
| A job closed mid-publish | Stays closed: the final step only leaves `processing` | `test_closing_mid_publish_is_not_undone_by_the_workflow` |
| A double-clicked Publish | One run: the second start replaces the first (`TERMINATE_EXISTING`) | `test_a_second_publish_replaces_the_run_in_flight` (real Temporal); `test_publishing_a_processing_job_starts_a_fresh_run` |
| Temporal slow to answer a start (deadline exceeded) | The run may have started, so the job stays `processing`; `503 workflow_start_unknown`. If it did not start, *Restart publishing* starts it | `test_a_slow_start_leaves_the_job_processing` |
| The analysis, when refreshing a published job after an edit | The job stays `published` (a re-analysis never takes a live job offline); `publish_error` records "Refreshing the analysis failed: …"; publishing it again re-runs the analysis and clears it | `test_a_failed_refresh_is_recorded_and_can_be_rerun` |
| The database, while applications are processed | Scoring and the confirmation retry with backoff, up to once a minute, until it answers (`APPLICATION_PROCESSING_MAX_ATTEMPTS=0`, no limit); both branches finish even if one is still failing | By design; a bounded retry turned a 20 s restart into applications never scored |
| A failure no retry can fix, while applications are processed | A constraint refusing the row (`IntegrityError`), data Postgres rejects (SQLSTATE class 22), wrong SQL (`ProgrammingError`), or a bug in our code (`TypeError`, `KeyError`, `ValueError`…), fails the step at once instead of retrying for ever; anything else that never succeeds is stopped by a 6-hour deadline per step. The run ends, and `POST /applications/{id}/process` starts a fresh one once the cause is fixed | `test_processing_stops_on_the_first_bad_data_error`; `PROGRAMMING_ERRORS`, `PROCESSING_STEP_DEADLINE` in the code |
| Temporal down when a live job's text is edited | The edit is saved and the job stays `published`; `publish_error` says the analysis was not refreshed (the edit's own response already shows it) | `test_a_refresh_that_cannot_start_is_recorded` |
| Temporal down when *Re-run analysis* is pressed | `503 workflow_unavailable`, and truly nothing changed: no `publish_error` is written over a current analysis | `test_re_running_the_analysis_with_temporal_down_changes_nothing` |
| A replaced publishing run with an activity already executing | Terminating a run does not stop an activity already running on a worker; its last write may still land (e.g. the old run's failure reason). The window is one activity; publishing again repairs it. Guarding every write with the run id is the full fix, not yet done | Known, documented |
| A job left `processing` with no run (ended or never started) | The console shows *Restart publishing*; publishing again starts a fresh run | Live: workflow terminated with the Temporal CLI, restarted from the console |
| A recruiter closes the job while Temporal refuses the start | The revert is conditional: the close stands | `test_an_outage_revert_does_not_undo_a_concurrent_close` |
| A retried apply / create | Original response replayed (Idempotency-Key, Redis) | `tests/test_idempotency.py` |
| Redis | Requests run unprotected; database constraints still refuse duplicates | `test_redis_down_fails_open` |
| The notification activity, twice | One row, one email | `test_workflow_scores_and_confirms_exactly_once` |
| The confirmation, after the candidate withdrew (a late or re-run run) | Not sent | `test_no_confirmation_after_a_withdrawal` |

### The dual write

Publishing writes to two systems with no shared transaction: Postgres
(`draft → processing`) and Temporal (start the workflow). Either can fail after the other
succeeded. SmartHire orders and compensates:

1. Commit the status first, so the workflow always finds the job in `processing`.
2. If the start fails, put the status back and answer 503.
3. If the process dies between the two, the job is left in `processing` with nothing
   running. Publishing it again starts a fresh run, and the console offers exactly that:
   a job that is `processing` while its workflow is not running shows *Restart
   publishing*. The stuck state heals on the next click.

The general solution is the **transactional outbox**: write the intent to a table in the
same transaction, and have a relay deliver it. Module 3 brings it in with Kafka.

## 6. Determinism

Temporal rebuilds a workflow after a crash by replaying its history through the workflow
code. A replay must make the same decisions in the same order, so workflow code may not:
read the clock, generate random numbers, do I/O, or read configuration. Everything
variable arrives in the input — which is why `max_attempts` is a field of
`PublishJobInput` rather than a setting read inside the workflow.

Activities have no such rule; that is exactly why all real work lives in them.

## 7. Watching it run

| Where | What |
|---|---|
| http://localhost:8233 | Temporal UI: every run, its input, history, attempts and errors |
| `GET /jobs/{id}/publication` | Job status + workflow status + live step (a Temporal *query*) |
| `GET /jobs/{id}/content` | What was extracted |
| `GET /applications/{id}/history` | Every stage change |
| `GET /applications/{id}/notifications` | Every message sent |
| `docker compose logs -f worker` | `job_content_stored`, `application_scored`, `notification_sent` |

### Demo: retries and failure

```bash
# Every activity attempt fails: watch the retries in the UI, then publish_failed.
docker compose stop worker
docker compose run -d --rm --no-deps -e PUBLISHING_FAULT_RATE=1 --name worker-faulty worker
# ... publish a job in the console ...
docker stop worker-faulty && docker compose start worker   # then Retry publishing

# Half the attempts fail: the job still publishes — retries absorb it.
docker compose run -d --rm --no-deps -e PUBLISHING_FAULT_RATE=0.5 --name worker-flaky worker
```

### Demo: durability

```bash
docker compose stop worker      # publish a job: it waits in "processing"
docker compose start worker     # ...and is published a few seconds later
```

## 8. Configuration

| Variable | Default | Meaning |
|---|---|---|
| `TEMPORAL_ADDRESS` | `localhost:7233` (`temporal:7233` in Compose) | Server gRPC address |
| `TEMPORAL_NAMESPACE` | `default` | Namespace |
| `TEMPORAL_TASK_QUEUE` | `smarthire` | Queue the API starts on and the worker polls — must match |
| `PUBLISHING_MAX_ATTEMPTS` | `5` | Attempts per publishing activity |
| `PUBLISHING_FAULT_RATE` | `0` | Fraction of attempts failed on purpose (demo only) |
| `APPLICATION_PROCESSING_MAX_ATTEMPTS` | `5` | Attempts per processing activity |
| `WORKER_SHUTDOWN_GRACE_SECONDS` | `20` | After SIGTERM, how long running activities get to finish (Compose's `stop_grace_period` is 30 s) |

Workers scale horizontally: `docker compose up -d --scale worker=3`. Verified live — six
jobs published at once were spread two per worker.

## 9. Tests

| File | Runs against |
|---|---|
| `test_content_analysis.py`, `test_scoring.py` | Pure functions only |
| `test_publishing.py`, `test_application_processing.py` | The API, with activities run inline (`tests/fakes.py`) — fast, no Temporal |
| `test_publishing_workflow.py`, `test_application_workflow.py` | A real Temporal server and the production worker, on a private task queue |

The Temporal SDK's own test server could not be downloaded behind this network's TLS
inspection, so the workflow tests use the Compose server instead and skip when it is
unreachable — the same approach the suite takes with Postgres.
