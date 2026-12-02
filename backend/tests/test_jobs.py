"""Job API behaviour."""

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.jobs.models import (
    DESCRIPTION_MAX_LENGTH,
    DESCRIPTION_MIN_LENGTH,
    TITLE_MIN_LENGTH,
    Job,
)
from tests.factories import make_job


async def test_create_job_starts_as_draft(client: AsyncClient) -> None:
    response = await client.post(
        "/jobs",
        json={
            "title": "Backend Engineer",
            "description": "Build the SmartHire platform backend.",
            "required_skills": ["Python", " FastAPI ", "python"],
            "min_experience_years": 2,
        },
    )

    assert response.status_code == 201
    job = response.json()
    assert job["status"] == "draft"
    assert job["published_at"] is None
    # Skills are trimmed, lowercased and de-duplicated by the schema validator, and
    # come back in alphabetical order — the order the skill_set relationship loads in.
    assert job["required_skills"] == ["fastapi", "python"]


async def test_client_cannot_create_an_already_published_job(client: AsyncClient) -> None:
    """status is not part of JobCreate, so sending it is ignored rather than honoured."""
    response = await client.post(
        "/jobs",
        json={
            "title": "Sneaky Job",
            "description": "Trying to skip the publishing transition.",
            "status": "published",
        },
    )

    assert response.status_code == 201
    assert response.json()["status"] == "draft"


async def test_publish_sets_status_and_timestamp(client: AsyncClient) -> None:
    job = await make_job(client, publish=False)
    assert job["status"] == "draft"

    response = await client.post(f"/jobs/{job['id']}/publish")

    assert response.status_code == 202
    assert response.json()["status"] == "processing"  # accepted, not yet done
    published = (await client.get(f"/jobs/{job['id']}")).json()
    assert published["status"] == "published"
    assert published["published_at"] is not None


async def test_publishing_twice_is_idempotent(client: AsyncClient) -> None:
    job = await make_job(client)

    response = await client.post(f"/jobs/{job['id']}/publish")

    assert response.status_code == 202
    assert response.json()["status"] == "published"


async def test_closed_job_cannot_be_edited(client: AsyncClient) -> None:
    job = await make_job(client)
    await client.post(f"/jobs/{job['id']}/close")

    response = await client.patch(f"/jobs/{job['id']}", json={"title": "New title entirely"})

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "job_not_open"


async def test_patch_leaves_unsent_fields_alone(client: AsyncClient) -> None:
    job = await make_job(client, publish=False, department="Engineering")

    response = await client.patch(f"/jobs/{job['id']}", json={"title": "Staff Backend Engineer"})

    assert response.status_code == 200
    updated = response.json()
    assert updated["title"] == "Staff Backend Engineer"
    assert updated["department"] == "Engineering"  # untouched, not reset to null


async def test_unknown_job_returns_structured_404(client: AsyncClient) -> None:
    response = await client.get(f"/jobs/{uuid.uuid4()}")

    assert response.status_code == 404
    body = response.json()
    assert body["error"]["code"] == "not_found"
    assert body["error"]["request_id"]  # correlates with the server log line


async def test_validation_error_uses_the_same_envelope(client: AsyncClient) -> None:
    response = await client.post("/jobs", json={"title": "no", "description": "short"})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


async def test_list_filters_by_status_and_skill(client: AsyncClient) -> None:
    await make_job(client, title="Published Python Role", required_skills=["python"])
    await make_job(client, publish=False, title="Draft Go Role", required_skills=["go"])

    published = await client.get("/jobs", params={"status": "published"})
    by_skill = await client.get("/jobs", params={"skill": "go"})

    assert [job["title"] for job in published.json()["items"]] == ["Published Python Role"]
    assert [job["title"] for job in by_skill.json()["items"]] == ["Draft Go Role"]


async def test_a_full_page_says_there_is_another(client: AsyncClient) -> None:
    for index in range(3):
        await make_job(client, title=f"Role number {index}")

    body = (await client.get("/jobs", params={"limit": 2})).json()

    assert len(body["items"]) == 2
    assert body["next_cursor"] is not None
    assert body["previous_cursor"] is None  # the first page
    assert "total" not in body  # a count over millions of rows is what keyset avoids


async def test_limit_above_the_ceiling_is_rejected(client: AsyncClient) -> None:
    response = await client.get("/jobs", params={"limit": 5000})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


async def test_patch_rejects_null_for_a_required_field(client: AsyncClient) -> None:
    """Omitting a field leaves it alone; sending null for a NOT NULL column is an error
    the API must catch — not one the database reports as a 500."""
    job = await make_job(client, publish=False)

    response = await client.patch(f"/jobs/{job['id']}", json={"title": None})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


@pytest.mark.parametrize(
    ("title", "description", "constraint"),
    [
        ("Long Role", "x" * (DESCRIPTION_MAX_LENGTH + 1), "ck_jobs_description_length"),
        ("Short Role", "x" * (DESCRIPTION_MIN_LENGTH - 1), "ck_jobs_description_length"),
        ("x" * (TITLE_MIN_LENGTH - 1), "A perfectly ordinary description.", "ck_jobs_title_length"),
    ],
)
async def test_the_database_refuses_text_outside_the_bounds(
    session: AsyncSession, title: str, description: str, constraint: str
) -> None:
    """The API's 422 covers requests; the check constraints cover every other writer —
    a script, a pgAdmin edit, a future service."""
    session.add(Job(title=title, description=description))

    with pytest.raises(IntegrityError, match=constraint):
        await session.commit()
    await session.rollback()


async def test_a_description_at_the_limit_is_stored(client: AsyncClient) -> None:
    """The bound is inclusive in both places: what the API accepts, the database keeps."""
    job = await make_job(client, publish=False, description="x" * DESCRIPTION_MAX_LENGTH)

    assert len(job["description"]) == DESCRIPTION_MAX_LENGTH
