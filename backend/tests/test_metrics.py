"""Prometheus metrics: what the API records, and the label rules (FR-10.5-10.7).

The registry is process-global and other tests make requests too, so every assertion
is on the *change* a request makes, read with REGISTRY.get_sample_value.
"""

import re
import uuid

import pytest
from httpx import AsyncClient
from prometheus_client import REGISTRY, generate_latest
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.metrics import register_pool_gauges
from tests.factories import TEST_PASSWORD, apply, make_candidate, make_job
from tests.observability import get_jobs_failing_with, sample

DURATION = "smarthire_http_request_duration_seconds_count"


def requests_counted(method: str, route: str, status_class: str) -> float:
    return sample(DURATION, method=method, route=route, status_class=status_class)


# --- HTTP ---------------------------------------------------------------------------------


async def test_a_request_is_timed_under_its_route_template(client: AsyncClient) -> None:
    job = await make_job(client)
    before = requests_counted("GET", "/jobs/{job_id}", "2xx")

    response = await client.get(f"/jobs/{job['id']}")

    assert response.status_code == 200
    assert requests_counted("GET", "/jobs/{job_id}", "2xx") == before + 1
    exposition = generate_latest().decode()
    assert (
        'smarthire_http_request_duration_seconds_count{method="GET",'
        'route="/jobs/{job_id}",status_class="2xx"}'
    ) in exposition
    # Never the raw path, which holds the id.
    assert job["id"] not in exposition


async def test_an_unknown_path_is_unmatched(client: AsyncClient) -> None:
    before = requests_counted("GET", "unmatched", "4xx")

    response = await client.get(f"/no-such-thing/{uuid.uuid4()}")

    assert response.status_code == 404
    assert requests_counted("GET", "unmatched", "4xx") == before + 1


async def test_an_unknown_method_is_one_label_value(client: AsyncClient) -> None:
    before = requests_counted("OTHER", "/jobs", "4xx")

    response = await client.request("FOO", "/jobs")

    assert response.status_code == 405
    assert requests_counted("OTHER", "/jobs", "4xx") == before + 1


async def test_an_unhandled_error_counts_as_5xx_and_leaves_nothing_in_flight(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The exception passes through the middleware before Starlette renders the 500, so
    the middleware must record it itself — and still decrement the in-flight gauge."""
    before = requests_counted("GET", "/jobs", "5xx")
    in_flight = sample("smarthire_http_requests_in_flight")

    response = await get_jobs_failing_with(client, monkeypatch, RuntimeError("boom"))

    assert response.status_code == 500
    assert requests_counted("GET", "/jobs", "5xx") == before + 1
    assert sample("smarthire_http_requests_in_flight") == in_flight


async def test_metrics_are_not_an_api_route(client: AsyncClient) -> None:
    """Metrics are served on METRICS_PORT, inside the Compose network only."""
    response = await client.get("/metrics")

    assert response.status_code == 404
    assert "smarthire_" not in response.text


# --- label rules ----------------------------------------------------------------------------

FORBIDDEN_LABEL_NAMES = {"user_id", "job_id", "application_id", "event_id", "email", "path"}
UUID_SHAPE = re.compile(r"[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}", re.I)


async def test_no_label_holds_an_id_an_email_or_free_text(client: AsyncClient) -> None:
    """Scans every series in the registry — later features' metrics included, with no
    change to this test. Traffic first, so the HTTP series have values to scan."""
    job = await make_job(client)
    candidate = await make_candidate(client)
    await apply(client, job, candidate)
    await client.get(f"/jobs/{uuid.uuid4()}")
    await client.get(f"/candidates/{uuid.uuid4()}")

    problems = []
    for metric in REGISTRY.collect():
        for series in metric.samples:
            for name, value in series.labels.items():
                if name in FORBIDDEN_LABEL_NAMES:
                    problems.append(f"{series.name}: label name {name}")
                if UUID_SHAPE.search(value) or "@" in value or len(value) > 64:
                    problems.append(f"{series.name}: {name}={value!r}")

    assert problems == []


# --- business counters ----------------------------------------------------------------------


@pytest.mark.usefixtures("redis_available")
async def test_an_application_counts_once_even_when_replayed(client: AsyncClient) -> None:
    job = await make_job(client)
    candidate = await make_candidate(client)
    headers = {"Idempotency-Key": str(uuid.uuid4())} | candidate["auth"]
    before = sample("smarthire_applications_submitted_total")

    first = await client.post(f"/jobs/{job['id']}/applications", json={}, headers=headers)
    replay = await client.post(f"/jobs/{job['id']}/applications", json={}, headers=headers)

    assert first.status_code == replay.status_code == 201
    assert replay.headers["Idempotent-Replayed"] == "true"
    assert sample("smarthire_applications_submitted_total") == before + 1


async def test_a_refused_application_is_not_counted(client: AsyncClient) -> None:
    job = await make_job(client)
    candidate = await make_candidate(client)
    await apply(client, job, candidate)
    before = sample("smarthire_applications_submitted_total")

    duplicate = await apply(client, job, candidate)

    assert duplicate.status_code == 409
    assert sample("smarthire_applications_submitted_total") == before


async def test_a_stage_change_counts_under_its_target_stage(client: AsyncClient) -> None:
    job = await make_job(client)
    candidate = await make_candidate(client)
    application = (await apply(client, job, candidate)).json()
    before = sample("smarthire_stage_changes_total", to_stage="screening")
    url = f"/applications/{application['id']}/stage"

    moved = await client.post(url, json={"stage": "screening"})
    again = await client.post(url, json={"stage": "screening"})  # a no-op: not counted

    assert moved.status_code == again.status_code == 200
    assert sample("smarthire_stage_changes_total", to_stage="screening") == before + 1


async def test_publishing_counts_a_published_job(client: AsyncClient) -> None:
    before = sample("smarthire_jobs_published_total", outcome="published")

    await make_job(client)  # the inline publisher runs the real activities

    assert sample("smarthire_jobs_published_total", outcome="published") == before + 1


async def test_a_content_refresh_counts_as_refreshed(client: AsyncClient) -> None:
    job = await make_job(client)
    before = sample("smarthire_jobs_published_total", outcome="refreshed")

    response = await client.post(f"/jobs/{job['id']}/publish")

    assert response.status_code == 202
    assert sample("smarthire_jobs_published_total", outcome="refreshed") == before + 1


async def test_sign_ins_are_counted_by_outcome(client: AsyncClient) -> None:
    candidate = await make_candidate(client)
    ok = sample("smarthire_auth_events_total", event="login_ok")
    failed = sample("smarthire_auth_events_total", event="login_failed")

    good = await client.post(
        "/auth/login", json={"email": candidate["email"], "password": TEST_PASSWORD}
    )
    bad = await client.post(
        "/auth/login", json={"email": candidate["email"], "password": "not-the-password"}
    )

    assert good.status_code == 200 and bad.status_code == 401
    assert sample("smarthire_auth_events_total", event="login_ok") == ok + 1
    assert sample("smarthire_auth_events_total", event="login_failed") == failed + 1


async def test_refresh_and_logout_are_counted(client: AsyncClient) -> None:
    candidate = await make_candidate(client)
    pair = (
        await client.post(
            "/auth/login", json={"email": candidate["email"], "password": TEST_PASSWORD}
        )
    ).json()
    refreshed = sample("smarthire_auth_events_total", event="refresh_ok")
    logged_out = sample("smarthire_auth_events_total", event="logout")

    new_pair = (
        await client.post("/auth/refresh", json={"refresh_token": pair["refresh_token"]})
    ).json()
    await client.post("/auth/logout", json={"refresh_token": new_pair["refresh_token"]})
    # Signing out again is a no-op, and not an event.
    await client.post("/auth/logout", json={"refresh_token": new_pair["refresh_token"]})

    assert sample("smarthire_auth_events_total", event="refresh_ok") == refreshed + 1
    assert sample("smarthire_auth_events_total", event="logout") == logged_out + 1


# --- database pool --------------------------------------------------------------------------


async def test_pool_gauges_follow_the_engine_and_never_go_negative(engine) -> None:
    register_pool_gauges(engine)
    register_pool_gauges(engine)  # re-pointing is allowed

    async with engine.connect():
        assert sample("smarthire_db_pool_checked_out") >= 1
    # QueuePool.overflow() is negative until the pool is full; the gauge is floored.
    assert sample("smarthire_db_pool_overflow") >= 0


async def test_the_overflow_gauge_counts_connections_beyond_the_pool(engine) -> None:
    """One pooled connection, two more allowed beyond it: holding three reads 3 checked
    out, 2 in overflow — the signal that DB_POOL_SIZE is too small."""
    small = create_async_engine(engine.url, pool_size=1, max_overflow=2)
    try:
        register_pool_gauges(small)
        async with small.connect(), small.connect(), small.connect():
            assert sample("smarthire_db_pool_checked_out") == 3
            assert sample("smarthire_db_pool_overflow") == 2
    finally:
        register_pool_gauges(engine)
        await small.dispose()
