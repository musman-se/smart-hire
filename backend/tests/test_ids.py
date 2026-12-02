"""Primary-key ids are UUID version 7: random enough to be unguessable, ordered by time."""

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models import RefreshToken
from app.core import ids
from app.core.ids import new_id
from tests.factories import apply, make_candidate, make_job


def test_an_id_is_a_version_7_uuid() -> None:
    value = new_id()

    assert value.version == 7
    assert value.variant == uuid.RFC_4122


def test_an_id_starts_with_the_time_it_was_made(monkeypatch: pytest.MonkeyPatch) -> None:
    moment_ms = 1_795_000_000_123  # an arbitrary millisecond in 2026
    monkeypatch.setattr(ids.time, "time_ns", lambda: moment_ms * 1_000_000 + 456_789)

    assert new_id().int >> 80 == moment_ms


def test_ids_made_later_sort_after_ids_made_earlier(monkeypatch: pytest.MonkeyPatch) -> None:
    # Postgres orders uuid values byte by byte, which is the same as ordering the integers
    # and the strings. One id per millisecond, oldest first, must already be in order.
    now_ms = iter(range(1_795_000_000_000, 1_795_000_000_200))
    monkeypatch.setattr(ids.time, "time_ns", lambda: next(now_ms) * 1_000_000)

    made = [new_id() for _ in range(200)]

    assert made == sorted(made)
    assert [str(value) for value in made] == sorted(str(value) for value in made)


def test_ids_made_in_the_same_millisecond_are_still_unique(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ids.time, "time_ns", lambda: 1_795_000_000_000 * 1_000_000)

    made = {new_id() for _ in range(10_000)}

    assert len(made) == 10_000


async def test_rows_created_through_the_api_get_version_7_ids(
    client: AsyncClient, session: AsyncSession
) -> None:
    # One row of each kind the API creates: the model default (jobs, refresh tokens)
    # and the ids the services set themselves (users, applications).
    job = await make_job(client)
    candidate = await make_candidate(client)
    application = (await apply(client, job, candidate)).json()
    refresh_token_ids = (await session.scalars(select(RefreshToken.id))).all()

    created = [job["id"], candidate["id"], application["id"], *map(str, refresh_token_ids)]

    assert refresh_token_ids, "signing in should have stored a refresh token"
    assert {uuid.UUID(value).version for value in created} == {7}
