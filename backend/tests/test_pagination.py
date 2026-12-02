"""Keyset pagination on the lists that grow without bound: jobs, applications, candidates.

A page is "the rows after this one", named by an opaque cursor, so it costs the same at
any depth and a row added mid-scroll cannot shift what the next page holds.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.pagination import Cursor
from app.jobs.models import Job
from tests.factories import apply, make_candidate, make_job


async def _walk_forward(client: AsyncClient, path: str, **params: Any) -> list[list[str]]:
    """Every page from the first, by next_cursor. Ids per page."""
    pages: list[list[str]] = []
    query = dict(params)
    while True:
        response = await client.get(path, params=query)
        assert response.status_code == 200, response.text
        body = response.json()
        pages.append([item["id"] for item in body["items"]])
        if body["next_cursor"] is None:
            return pages
        query = params | {"after": body["next_cursor"]}


async def _draft_jobs(client: AsyncClient, count: int) -> list[str]:
    """Ids newest first, which is the list's order."""
    created = [
        (await make_job(client, publish=False, title=f"Role number {n}"))["id"]
        for n in range(count)
    ]
    return created[::-1]


async def test_next_cursors_visit_every_row_once_in_order(client: AsyncClient) -> None:
    newest_first = await _draft_jobs(client, 5)

    pages = await _walk_forward(client, "/jobs", limit=2)

    assert pages == [newest_first[0:2], newest_first[2:4], newest_first[4:5]]


async def test_previous_cursors_walk_back_to_the_first_page(client: AsyncClient) -> None:
    newest_first = await _draft_jobs(client, 5)
    first = (await client.get("/jobs", params={"limit": 2})).json()
    second = (await client.get("/jobs", params={"limit": 2, "after": first["next_cursor"]})).json()
    third = (await client.get("/jobs", params={"limit": 2, "after": second["next_cursor"]})).json()

    back_to_second = (
        await client.get("/jobs", params={"limit": 2, "before": third["previous_cursor"]})
    ).json()
    back_to_first = (
        await client.get("/jobs", params={"limit": 2, "before": back_to_second["previous_cursor"]})
    ).json()

    assert [job["id"] for job in back_to_second["items"]] == newest_first[2:4]
    assert [job["id"] for job in back_to_first["items"]] == newest_first[0:2]
    # Stepping back from the second page lands on the first, which has nothing before it.
    assert back_to_first["previous_cursor"] is None
    assert back_to_second["next_cursor"] is not None
    assert third["next_cursor"] is None


async def test_rows_sharing_a_timestamp_are_neither_skipped_nor_repeated(
    client: AsyncClient, session: AsyncSession
) -> None:
    # Rows written in one transaction share created_at; id is the tiebreaker.
    created = await _draft_jobs(client, 5)
    await session.execute(update(Job).values(created_at=datetime(2026, 1, 1, tzinfo=UTC)))
    await session.commit()

    pages = await _walk_forward(client, "/jobs", limit=2)

    seen = [job_id for page in pages for job_id in page]
    assert sorted(seen) == sorted(created)
    assert seen == sorted(created, reverse=True)  # ties broken by id, descending


async def test_a_row_added_mid_scroll_does_not_shift_the_next_page(client: AsyncClient) -> None:
    newest_first = await _draft_jobs(client, 4)
    first = (await client.get("/jobs", params={"limit": 2})).json()

    await make_job(client, publish=False, title="Arrived while reading")
    second = (await client.get("/jobs", params={"limit": 2, "after": first["next_cursor"]})).json()

    # With offsets, the new job would push newest_first[1] onto page two as well.
    assert [job["id"] for job in second["items"]] == newest_first[2:4]


async def test_a_cursor_respects_the_filters_it_is_sent_with(client: AsyncClient) -> None:
    published = [(await make_job(client, title=f"Open role {n}"))["id"] for n in range(3)]
    await make_job(client, publish=False, title="A draft between them")

    pages = await _walk_forward(client, "/jobs", limit=2, status="published")

    assert [job_id for page in pages for job_id in page] == published[::-1]


@pytest.mark.parametrize(
    "token",
    [
        "not-a-cursor",
        "e30",  # base64 of {} — valid JSON, wrong shape
        Cursor(datetime(2026, 1, 1, tzinfo=UTC), uuid.uuid4()).encode()[:-4],  # cut short
        "WyIyMDI2LTAxLTAxVDAwOjAwOjAwIiwiYWJjIl0",  # a naive time and a non-uuid id
        # Year 1 at +14:00, and 9999 at -14:00: valid times that do not exist in UTC.
        Cursor(datetime.fromisoformat("0001-01-01T00:00:00+14:00"), uuid.uuid4()).encode(),
        Cursor(datetime.fromisoformat("9999-12-31T23:00:00-14:00"), uuid.uuid4()).encode(),
    ],
)
async def test_a_malformed_cursor_is_a_validation_error(client: AsyncClient, token: str) -> None:
    response = await client.get("/jobs", params={"after": token})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


async def test_after_and_before_together_are_refused(client: AsyncClient) -> None:
    await _draft_jobs(client, 3)
    cursor = (await client.get("/jobs", params={"limit": 1})).json()["next_cursor"]

    response = await client.get("/jobs", params={"after": cursor, "before": cursor})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


async def test_applications_page_oldest_first_on_request(client: AsyncClient) -> None:
    job = await make_job(client)
    applied = []
    for _ in range(3):
        candidate = await make_candidate(client)
        applied.append((await apply(client, job, candidate)).json()["id"])

    oldest = await _walk_forward(client, "/applications", limit=2, order="oldest")
    newest = await _walk_forward(client, "/applications", limit=2)

    assert oldest == [applied[0:2], applied[2:3]]
    assert newest == [applied[::-1][0:2], applied[::-1][2:3]]


async def test_previous_cursors_follow_the_oldest_first_order(client: AsyncClient) -> None:
    job = await make_job(client)
    applied = []
    for _ in range(3):
        candidate = await make_candidate(client)
        applied.append((await apply(client, job, candidate)).json()["id"])
    params = {"limit": 2, "order": "oldest"}
    first = (await client.get("/applications", params=params)).json()
    last = (
        await client.get("/applications", params=params | {"after": first["next_cursor"]})
    ).json()

    back = (
        await client.get("/applications", params=params | {"before": last["previous_cursor"]})
    ).json()

    assert [a["id"] for a in last["items"]] == applied[2:3]
    assert [a["id"] for a in back["items"]] == applied[0:2]
    assert back["previous_cursor"] is None


async def test_candidates_and_a_jobs_applicants_page_by_cursor(client: AsyncClient) -> None:
    job = await make_job(client)
    candidates = [await make_candidate(client) for _ in range(3)]
    for candidate in candidates:
        await apply(client, job, candidate)

    candidate_pages = await _walk_forward(client, "/candidates", limit=2)
    applicant_pages = await _walk_forward(client, f"/jobs/{job['id']}/applications", limit=2)

    assert [len(page) for page in candidate_pages] == [2, 1]
    assert [c for page in candidate_pages for c in page] == [c["id"] for c in candidates][::-1]
    assert [len(page) for page in applicant_pages] == [2, 1]
