# Observability

How to see what SmartHire is doing: **traces** (one request, followed from the browser
call through the API, every SQL statement, into the Temporal workflow and its
activities), **metrics** (rates, latencies and business counters, with alert rules) and
**logs** (every line carries the request id and the trace id, so the three connect).

Module 3, feature F1. Later features (F2 outbox relay and Kafka consumers, F3 Celery)
add their processes, spans and metrics to the same tools; the pipeline dashboard
already has their panels.

## 1. Tools and URLs

All of them start with `docker compose up`. Ports are configurable in `.env`.

| Tool | URL | What it is for |
|---|---|---|
| Jaeger | http://localhost:16686 | Traces: search by service, tag or trace id; see every span of one request |
| Prometheus | http://localhost:9090 | Metrics store; *Status > Targets* shows every scraped process, *Alerts* the rules |
| Grafana | http://localhost:3001 | Dashboards (folder *SmartHire*). Anonymous viewers can look; `admin` / `GRAFANA_ADMIN_PASSWORD` to edit |
| Temporal UI | http://localhost:8233 | Every workflow run, its history and its failures |

Grafana is provisioned from files in the repository: both data sources and the three
dashboards appear with no clicks. Changing a dashboard means editing
`observability/grafana/dashboards/*.json` (the UI refuses to save over a provisioned one).

> **Known limitation — Grafana's Jaeger data source.** Grafana 13's Jaeger plugin still
> calls Jaeger's legacy query API (`/api/services`, `/api/traces?service=…`), which
> Jaeger 2.23 no longer serves. In Grafana, *Explore → Jaeger* can open a trace **by
> id** (that endpoint still exists), but its search form and the data source's *Test*
> button fail with "404 Not Found". Search traces in the Jaeger UI itself. Fixing it
> means a Jaeger version that still serves the legacy API or a Grafana plugin that
> speaks v3; neither is pinned here yet.

```
observability/
├── jaeger/config.yaml                       Jaeger v2: OTLP/HTTP in, in-memory store, UI
├── prometheus/prometheus.yml                scrape jobs (DNS discovery per Compose service)
├── prometheus/alerts.yml                    alert rules — every threshold lives here
├── prometheus/alerts_test.yml               promtool unit tests for the rules
└── grafana/
    ├── provisioning/datasources/            Prometheus (uid prometheus) and Jaeger (uid jaeger)
    ├── provisioning/dashboards/             folder SmartHire, read from dashboards/
    └── dashboards/                          api.json, pipeline.json, hiring.json
```

## 2. Following one request (trace walk-through)

1. **Find the trace id.** Any error the API returns carries it in the envelope and in a
   header (successful responses carry the header too):

   ```json
   {"error": {"code": "not_found", "message": "Job 0193… does not exist.",
              "request_id": "b893da179ec84f9db7006e9be868aa3c",
              "trace_id": "80c96c3b69294e06474ed9d559fc7150"}}
   ```

   `X-Request-ID` and `X-Trace-ID` are on the response. `trace_id` is `null` (and the
   header absent) only when tracing is off. With tracing on, **every** request has a
   trace id, sampled or not — it still ties the API's and the worker's log lines
   together — but Jaeger holds the trace only when the request was sampled (W3C trace
   flag `01`). At the development ratio of 1.0 that is every request; at a production
   ratio of 0.05–0.1 most ids, and most admins' **View trace** links, lead to "trace not
   found", and the log lines are what remains (§6, §8).
2. **Open it in Jaeger.** Paste the trace id into the search box at the top of
   http://localhost:16686. With only a request id (from a log line, or a user's
   report), search service `smarthire-api` with *Tags* `smarthire.request_id=<id>` —
   the API's server span carries it.
3. **Read the spans.** A publish request shows:

   ```
   smarthire-api     POST /jobs/{job_id}/publish                       (SERVER)
   smarthire-api       SELECT / UPDATE ...                             (one per statement)
   smarthire-api       StartWorkflow:PublishJob                        (Temporal client)
   smarthire-worker      RunWorkflow:PublishJob
   smarthire-worker        StartActivity:extract_job_content
   smarthire-worker          RunActivity:extract_job_content
   smarthire-worker            SELECT / INSERT ...
   smarthire-worker        ... RunActivity:mark_job_published
   ```

   The worker's spans are in the same trace: the Temporal interceptor carries the trace
   context in the workflow's headers, so the hop through Temporal is one trace, not two.
   Applying works the same way (`StartWorkflow:ProcessApplication` →
   `RunActivity:score_application` → …). A live publish trace had 38 spans across both
   services; an application 33.
4. **Find the logs.** Every log line of that request — the API's and the worker's —
   carries the same `trace_id`:
   `docker compose logs api worker | grep 80c96c3b69294e06474ed9d559fc7150`.

Without the UI, Jaeger's query API (v3; the older `/api/traces?service=` search was
removed in Jaeger 2.x, `/api/traces/<trace id>` still works):

```bash
curl -s "http://localhost:16686/api/v3/traces/<trace id>"
curl -s -G http://localhost:16686/api/v3/traces \
  --data-urlencode "query.service_name=smarthire-api" \
  --data-urlencode 'query.attributes={"smarthire.request_id":"<request id>"}' \
  --data-urlencode "query.start_time_min=2026-12-06T00:00:00Z" \
  --data-urlencode "query.start_time_max=2026-12-07T00:00:00Z"
```

What is traced: HTTP server spans (one per request; the ASGI `receive`/`send` sub-spans
are dropped), every SQL statement (statement text with placeholders — never the bound
values), Redis commands (idempotency), Temporal client calls, workflows and activities.
Not traced: `/health` and `/health/ready` (an orchestrator polls them every few seconds;
the readiness check's own SQL is suppressed too), and the CLI tools.

## 3. Processes

Each process names itself in traces (`service.name`), in log lines (`service`) and is
one Prometheus scrape job.

| Compose service | `service.name` | Metrics (inside the Compose network only) | Feature |
|---|---|---|---|
| `api` | `smarthire-api` | `api:9464` (job `api`) | F1 |
| `worker` | `smarthire-worker` | `worker:9464` (job `worker`), Temporal SDK `worker:9465` (job `worker-temporal`) | F1 |
| `relay` | `smarthire-relay` | `relay:9464` | F2 |
| `consumers` | `smarthire-consumers` | `consumers:9464` | F2 |
| `celery-worker` | `smarthire-celery` | `celery-worker:9464` | F3 |

Prometheus finds targets by DNS on the service name, so `docker compose up --scale
worker=3` is three targets with no config change, and a service that does not exist yet
is no target rather than a DOWN one. All resources carry `service.namespace=smarthire`
and `deployment.environment=<ENVIRONMENT>`.

New processes start through `app.core.process.run_process(main, service=...)`, which
sets up logging, tracing, SQL instrumentation, the metrics server and the pool gauges in
one place.

**The metrics port is never published to the host**, and `/metrics` is not an API route
(`curl localhost:8000/metrics` is a 404). Metrics are an operator's view, read by
Prometheus over the internal network. To look at one by hand:
`docker compose exec api python -c "import urllib.request; print(urllib.request.urlopen('http://localhost:9464/metrics').read().decode())"`.

## 4. Metrics

Labels hold only enumerations and route templates (`/jobs/{job_id}`, never `/jobs/0193…`),
so the number of series is bounded no matter how much data there is. A request that
matches no route is labelled `route="unmatched"`; an unknown HTTP method `OTHER`.

| Metric | Type | Labels | Emitted by | Meaning |
|---|---|---|---|---|
| `smarthire_http_request_duration_seconds` | histogram | `method`, `route`, `status_class` (2xx…5xx) | api | Time to answer a request (buckets 5 ms – 10 s) |
| `smarthire_http_requests_in_flight` | gauge | — | api | Requests being served now |
| `smarthire_db_pool_checked_out` | gauge | — | every process | Pool connections lent out now |
| `smarthire_db_pool_overflow` | gauge | — | every process | Connections beyond `DB_POOL_SIZE` (0 until the pool is full) |
| `smarthire_auth_events_total` | counter | `event`: `login_ok`, `login_failed`, `refresh_ok`, `refresh_reuse`, `logout`, `password_changed` | api | Sign-in and session events |
| `smarthire_applications_submitted_total` | counter | — | api | Applications created (counted after the commit; an idempotent replay is not counted again) |
| `smarthire_stage_changes_total` | counter | `to_stage` | api | Application stage moves, withdrawals included; a no-op move is not counted |
| `smarthire_jobs_published_total` | counter | `outcome`: `published`, `refreshed`, `failed` | worker | Publishing runs that changed a job. `published` and a first publish's `failed` are exact (compare-and-set). A refresh is never counted twice: a retried activity counts it only when the row shows that no earlier attempt committed (a failed refresh: the row does not hold this failure's reason yet; a successful one: the row still holds an earlier failure's reason). So a successful refresh retried after an attempt 1 that died before its commit, with no earlier failure on the row, is **not counted**: a small undercount while the worker or database is unhealthy, chosen over double counting |

Counters with a fixed label set are created at zero in every process, so a process that
never emits one (the worker never signs anyone in) exports zeros. Sums over processes
are unaffected.

**Temporal SDK metrics** (job `worker-temporal`, served by the worker's Temporal runtime
on `TEMPORAL_METRICS_PORT`). Three things differ from ours: counters have **no `_total`
suffix**, latencies are histograms in **milliseconds**, and a series appears only at its
first event (a fresh worker has no `temporal_workflow_failed` until a workflow fails, and
then it starts at 1).

| Metric | Meaning |
|---|---|
| `temporal_workflow_completed`, `temporal_workflow_failed` | Workflow runs that ended, by `workflow_type` |
| `temporal_activity_execution_latency` (ms) | Activity run time, by `activity_type` |
| `temporal_activity_execution_failed` | Activity attempts that raised (before retries) |
| `temporal_workflow_endtoend_latency` (ms) | Workflow start to close |
| `temporal_worker_task_slots_available` / `_used` | Worker capacity |
| `temporal_request`, `temporal_request_failure`, `temporal_request_latency` (ms) | Calls from the worker to the Temporal server |

### Dashboards

| Dashboard | uid | Shows |
|---|---|---|
| SmartHire API (home) | `smarthire-api` | Request rate, 5xx ratio, p50/p95/p99 by route, in flight, DB pool, auth events, firing alerts |
| SmartHire Hiring | `smarthire-hiring` | Applications submitted, stage moves by stage, publishing outcomes, sign-ins |
| SmartHire Pipeline | `smarthire-pipeline` | Temporal workflows completed/failed and activity p95 now; outbox, relay, consumer lag, dead letters, Celery and email panels show "No data" until F2/F3 add those metrics |

Every panel has a description (the ⓘ next to its title) saying what it measures and
what to do when it looks wrong.

## 5. Alerts

Rules live in `observability/prometheus/alerts.yml`, evaluated every 15 s. Firing alerts
show at http://localhost:9090/alerts and in the *Firing alerts* panel of the API
dashboard. **There is no Alertmanager**: nothing is paged or emailed. Routing alerts to
people is out of scope for Module 3 (FR-10.10) and is the first thing a production
deployment adds.

| Alert | Condition | Severity | Where to look |
|---|---|---|---|
| `ApiHigh5xxRatio` | 5xx responses > 2 % of all requests over 5 min, sustained 5 min | page | API dashboard → route; Jaeger `error=true`; logs by trace id |
| `WorkflowFailures` | any Temporal workflow failed in the last 15 min (fires at once) | ticket | Temporal UI, status *Failed* |

`WorkflowFailures` has a second clause beyond `increase(temporal_workflow_failed[15m]) >
0`: because the SDK creates the counter at its first failure already at 1, `increase()`
sees no rise and the worker's first failure since it started would never fire. The rule
also fires for a series that exists now, is above zero and did not exist 15 minutes ago
— provided Prometheus was already scraping the worker then (`up{job="worker-temporal"}
offset 15m`). Without that guard a restarted Prometheus, a wiped `prometheus-data`
volume or any longer scrape gap would make a failure from hours ago look new and fire
the alert. The price: a first failure within 15 minutes of Prometheus itself starting
is not alerted (the Temporal UI still shows it). Checked live: with `PUBLISHING_FAULT_RATE=1` a job reached `publish_failed` after 16 s
and the alert fired.

Later features append their rules (outbox age, consumer lag, dead letters, email
failures) to the same group.

**Testing the rules** — promtool feeds synthetic series through the rules and checks
what fires when (pending vs firing, the 1 % case that must stay quiet, both workflow
failure shapes, an old failure seen by a freshly started Prometheus). The backend suite
runs both commands below in the pinned Prometheus image
(`tests/test_observability_config.py`, needs Docker); by hand:

```bash
docker compose exec prometheus promtool test rules /etc/prometheus/alerts_test.yml
docker compose exec prometheus promtool check config /etc/prometheus/prometheus.yml
```

In Git Bash on Windows, prefix both with `MSYS_NO_PATHCONV=1`, or Git Bash rewrites
`/etc/prometheus/...` into a Windows path. After editing a rule:
`docker compose restart prometheus`.

## 6. Logs

`LOG_FORMAT=text` (the default outside Compose) or `json` (Compose sets it). Every line,
in either format, carries the service, the request id and the trace id; `-` (text) or
`null` (JSON) when there is none — a worker's startup line, say.

```
2026-12-06 17:50:28,147 INFO     smarthire-api [b893da17… 80c96c3b…] app.jobs.router: …
```

```json
{"timestamp": "2026-12-06T17:50:28.147Z", "level": "INFO", "service": "smarthire-api",
 "request_id": "b893da179ec84f9db7006e9be868aa3c", "trace_id": "80c96c3b69294e06474ed9d559fc7150",
 "span_id": "86e7c27fcea99eb6", "logger": "uvicorn.access", "message": "…"}
```

JSON lines have exactly those eight keys, plus `exc_info` when an exception is logged.
Messages and stack traces are redacted on the way out (§7); uvicorn's access lines keep
the method, path and status but lose the query string.
Timestamps are UTC with milliseconds. Logs go to stdout only; they are not shipped to
an OpenTelemetry log backend (no SDK LoggerProvider is installed) — `docker compose logs`
is the log store in development.

## 7. What never reaches a span or a log (redaction)

| Data | Rule |
|---|---|
| Email addresses | Masked everywhere: `jane@example.com` → `j***@example.com`, in log lines, span attributes and span events. The whole local part goes, whatever RFC 5322 characters it uses (`mary.o'connor@…` → `m***@…`), except that masking stops at `=` and `/`, so `to=j***@…` and a URL path keep their label |
| Query strings | `url.query` is dropped from spans; `http.target`, `http.url`, `url.full` are cut at `?` (search terms are personal data) |
| SQL values | Statements are recorded with placeholders; SQLAlchemy's `[parameters: …]` block is removed from error text |
| Postgres error detail | The whole `DETAIL:` is removed, every line of it (a `Failing row contains (…)` prints a multi-line cover letter as it is), up to the next part of the error text (`HINT:`, `[SQL:`, the next exception of a stack trace), inside an `ExceptionGroup`'s indented sub-exception lines as well (`asyncio.TaskGroup` raises one even for a single failure). A `Key (email)=(jane@…)` elsewhere becomes `Key (…)` |
| Cost | Redaction runs on every log line, on the event loop, so every pattern is linear in the text: the email pattern's local part is bounded at 64 characters, a line without `@` skips it, and an unclosed `[parameters:` ends the search. A 50 KB hostile request path costs milliseconds (`test_redaction_takes_linear_time_on_hostile_text`) |
| Exception text | Exception messages, stack traces and span status descriptions go through the same redaction, and long messages are truncated. In logs, both formatters run every message and every stack trace (`exc_info`) through it — a logged database error keeps its statement and its stack, never its `[parameters: …]` or `DETAIL:` |
| Query strings in logs | uvicorn's access line is logged without the query: `"GET /candidates HTTP/1.1" 200`, never `?search=<name>` |
| Passwords, tokens | Never logged and never set as span attributes; request bodies are not recorded at all |

The redacting exporter wraps the OTLP exporter, so redaction happens in the process,
before anything leaves it. If redaction itself fails on a span, the span is exported
with its attributes removed rather than as-is. Rules: `app/core/redact.py`; tests:
`tests/test_redaction.py` (including a real duplicate registration and a real search,
checked span by span).

**Trace context from outside.** The API honours an incoming W3C `traceparent` — that is
how one trace crosses processes. From the public side that would let any client force
its requests to be traced whatever the sampling ratio, pick its trace id (and so join
someone else's trace), or carry `baggage` into the workflow headers. So nginx removes
`traceparent`, `tracestate` and `baggage` from every request it proxies to the API
(`frontend/nginx.conf.template`), and the carrier stored with outgoing messages
(`inject_context()`) holds `traceparent`/`tracestate` and the request id, never baggage.
The API's own port (`:8000`) does honour incoming context: it is for development and
must not be exposed in production — everything public goes through nginx.

## 8. Sampling

`OTEL_TRACES_SAMPLER_ARG` is the share of new traces recorded (head sampling,
parent-based: a worker span follows the API's decision, so a trace is never half
recorded).

| Environment | Setting | Why |
|---|---|---|
| Development | `1.0` (default) | Every request is there to look at |
| Production | `0.05`–`0.1` | Enough to see every kind of request many times a minute at real traffic; the API logs a warning at startup when production runs at 1.0 |

An unsampled request still has a trace id (§2), in its log lines and its error
envelope; its spans are simply never recorded — not even its SQL statements' spans,
which the SQL instrumentation skips for unsampled traces instead of building and
dropping them (§11).

Head sampling decides before the request runs, so it cannot keep "every slow or failed
request". That is tail sampling, which needs an OpenTelemetry Collector between the
services and Jaeger; it is not part of this stack.

## 9. When Jaeger or Prometheus is down (FR-10.11)

Observability never breaks the product:

- **Jaeger down** — spans queue in a bounded buffer (at most 2048 spans, exported in
  batches of 512 every 2 s, 5 s timeout) and are dropped when it is full. Requests are
  unaffected. The exporter's warning is logged at most once a minute per source, with
  a count of what was suppressed (`… (suppressed 8 similar)`).
- **Prometheus down** — nothing happens in the services: metrics are pulled, so nothing
  is waiting to be sent. Dashboards have a gap for the time it was down.
- **Metrics port taken** — the process logs `metrics_server_unavailable` and runs on
  without metrics.

Measured: with Jaeger and Prometheus both stopped for 180 s, 2479 requests all returned
200, p95 47.5 ms against a 44 ms baseline, and the api logged 3 exporter warnings in the
3 minutes. Traces resumed when Jaeger came back.

**Jaeger's development store is in memory**: at most 50 000 traces, all gone when the
container restarts. Prometheus keeps 3 days (`prometheus-data` volume). Production would
point Jaeger at Elasticsearch/OpenSearch or Cassandra, or send OTLP to a managed backend.

## 10. Settings

| Variable | Default | Meaning |
|---|---|---|
| `OTEL_ENABLED` | `false` (Compose: `true`) | Tracing on or off. Off: no spans, `trace_id` is `null`, no `X-Trace-ID` |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | `http://localhost:4318` (Compose: `http://jaeger:4318`) | Where spans go (OTLP over HTTP; `/v1/traces` is appended) |
| `OTEL_TRACES_SAMPLER_ARG` | `1.0` (Compose: from `.env`, not overridden) | Share of traces recorded, 0–1 (§8). Compose passes `.env`'s value to the api and worker, so a lower value set for a host run applies to the stack too |
| `METRICS_PORT` | `0` (Compose: `9464`) | Prometheus endpoint port; `0` turns it off |
| `TEMPORAL_METRICS_PORT` | `0` (Compose worker: `9465`) | The Temporal SDK's metrics endpoint in the worker; `0` off. Must differ from `METRICS_PORT` |
| `LOG_FORMAT` | `text` (Compose: `json`) | `text` or `json` (§6) |
| `JAEGER_UI_HOST_PORT`, `JAEGER_OTLP_HOST_PORT`, `PROMETHEUS_HOST_PORT`, `GRAFANA_HOST_PORT` | 16686, 4318, 9090, 3001 | Host ports, bound to 127.0.0.1 |
| `GRAFANA_ADMIN_PASSWORD` | `admin` | Grafana's admin account |

## 11. Overhead (NFR-30)

Measured as NFR-30 asks: 2000 sequential `GET /jobs/{id}` (authenticated, after 200
warm-up requests) against the Compose `api` — one uvicorn process **without** `--reload`
(the file watcher adds noise of its own), Postgres and Redis local. The three settings
were run interleaved, three rounds (off, 1.0, 0.1, off, 1.0, 0.1, …), with the api
container restarted for each run, so drift on the laptop hits all three alike. "Off" is
`OTEL_ENABLED=false` (the HTTP metrics middleware and the inert FastAPI instrumentation
still run); "on" adds real spans for the request and every SQL statement and Redis
command, the redacting exporter and export to Jaeger.

| Setting | p50 (ms) | p95 (ms) | p99 (ms) |
|---|---|---|---|
| Tracing off | 10.21 / 10.40 / 10.59 | 13.23 / 12.62 / 13.94 | 16.23 / 15.40 / 16.73 |
| On, sampling 1.0 | 11.25 / 10.96 / 11.28 | 15.57 / 15.11 / 15.16 | 42.76 / 37.95 / 39.44 |
| On, sampling 0.1 | 10.56 / 10.60 / 10.79 | 13.12 / 13.71 / 13.71 | 17.15 / 17.76 / 16.04 |

Mean p95: off 13.26 ms; sampling 0.1 13.51 ms (**+1.9 %**, target ≤ 3 % — met);
sampling 1.0 15.28 ms (**+15 %**, target ≤ 10 % — **not met**). For scale, the three
"off" runs alone spread from 12.62 to 13.94 ms (±5 %).

What made 0.1 cheap: an unsampled request no longer builds a span for each SQL
statement only to drop it (`instrument_engine` skips statements inside an unsampled
trace). That holds for every engine: `instrument_engine` is the only way an engine gets SQL
spans, so a new engine (F3's per-thread Celery engines) must be passed to it, however it
was created (it is thread-safe: the first install runs under a lock, so threads making their
engines together never wrap `Engine.connect` twice); the instrumentor's own wrapping of `create_async_engine`, which would attach
a tracer without the skip, is undone. Before that change, 0.1 measured +17 % (same request, `--reload`, not
interleaved), barely better than 1.0.

Why 1.0 stays over: at 1.0 every request records ~10 spans, and the batch exporter
encodes and sends 512 of them at a time from a background thread in the same process —
the p99 of ~40 ms is requests waiting behind that work. The batch settings are fixed by
the SPEC (§2.3), and 1.0 is the development setting; production runs 0.05–0.1 (§8) and
the API warns at startup when production runs at 1.0. **Open for the lead**: accept the
1.0 miss for development (waiver), or move export out of the process (an OpenTelemetry
Collector sidecar with a lighter exporter) and measure again.
