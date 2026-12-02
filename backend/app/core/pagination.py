"""Pagination: the query parameters going in, and the page envelope coming out.

Two kinds, chosen by how big a list can grow:

- **Offset** (`PaginationDep`, `Page`): "skip 40, take 20", with numbered pages and a
  total. For lists that stay small — the hiring team, the skill vocabulary.
- **Keyset** (`CursorPaginationDep`, `CursorPage`, `keyset_page`): "the 20 after this
  row". For lists that grow without bound — jobs, applications, candidates.

Why the big lists cannot use offsets: to serve "skip 300,000", Postgres reads 300,000
rows and throws them away, so every page is slower than the one before. Measured on a
million-row copy of the jobs table, page 15,000 took 844 ms with an offset and 0.44 ms
with a cursor. A cursor names the last row seen, `(created_at, id)`, and the query asks
for rows past it, which the `(…, created_at)` indexes answer by starting right there.

What keyset gives up: jumping to page 37 (there is only next and previous), and the
total, which would need a COUNT over every matching row on every page load — the slowest
part of the request at that size. Screens that need a number use the count endpoints
(/applications/stage-counts, /jobs/status-counts), which are GROUP BYs over an index.
"""

import base64
import binascii
import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import Depends, Query
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field
from sqlalchemy import Select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from app.core.config import settings

_LimitParam = Annotated[
    int,
    Query(ge=1, le=settings.max_page_size, description="Rows per page"),
]


@dataclass(slots=True)
class Pagination:
    limit: int
    offset: int


def pagination_params(
    limit: _LimitParam = settings.default_page_size,
    # Capped at the largest 32-bit integer: a larger offset overflowed in the driver and
    # surfaced as a 500.
    offset: Annotated[int, Query(ge=0, le=2_147_483_647, description="Rows to skip")] = 0,
) -> Pagination:
    """Offset pagination, with a ceiling on limit.

    The ceiling matters: without it a client can ask for a million rows and pull the
    whole table into memory.
    """
    return Pagination(limit=limit, offset=offset)


PaginationDep = Annotated[Pagination, Depends(pagination_params)]


# PEP 695 generic syntax — `class Page[T]` replaces the older TypeVar plus Generic[T].
# Python 3.12+ only, which this project already requires.
class Page[T](BaseModel):
    """A page of results.

    Returning a bare list would leave a client unable to tell "20 results" from "20 of
    340". `total` is the count matching the filter, ignoring limit and offset.
    """

    items: list[T]
    total: int = Field(description="Total rows matching the filter, ignoring pagination")
    limit: int
    offset: int

    @classmethod
    def of(cls, rows: Sequence[Any], total: int, pagination: Pagination) -> "Page[T]":
        """Build a page from ORM rows. Each row is validated into the item schema `T`,
        which is where serialization happens — see `from_attributes` on the read schemas.
        """
        return cls(items=rows, total=total, limit=pagination.limit, offset=pagination.offset)


# --- Keyset pagination ---------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Cursor:
    """A position in a list: the sort key of one row.

    `id` breaks ties, because rows written in one transaction share `created_at`.
    Sent to the client as an opaque token, so its shape can change without breaking
    anyone; the client only ever hands back a token this API gave it.
    """

    created_at: datetime
    id: uuid.UUID

    def encode(self) -> str:
        raw = json.dumps([self.created_at.isoformat(), str(self.id)], separators=(",", ":"))
        return base64.urlsafe_b64encode(raw.encode()).rstrip(b"=").decode()

    @classmethod
    def decode(cls, token: str) -> "Cursor":
        try:
            raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
            created_at, row_id = json.loads(raw)
            if not isinstance(created_at, str) or not isinstance(row_id, str):
                raise ValueError
            moment = datetime.fromisoformat(created_at)
            if moment.tzinfo is None:
                raise ValueError
            # Normalised here, where an impossible time is a 422: year 1 at +14:00 is
            # before datetime.min in UTC, and would otherwise overflow in the driver (500).
            return cls(moment.astimezone(UTC), uuid.UUID(row_id))
        # binascii.Error, JSONDecodeError and UnicodeDecodeError are all ValueErrors; a
        # TypeError is valid JSON of the wrong shape, such as a number; OverflowError is
        # a time that does not exist in UTC.
        except (ValueError, TypeError, OverflowError, binascii.Error) as error:
            raise ValueError(
                "Not a cursor this API issued. Start again from the first page."
            ) from error


def _invalid(parameter: str, message: str, value: str) -> RequestValidationError:
    """A 422 shaped like FastAPI's own, so a bad cursor reads like any bad parameter."""
    return RequestValidationError(
        [{"type": "value_error", "loc": ("query", parameter), "msg": message, "input": value}]
    )


def _decode(parameter: str, token: str | None) -> Cursor | None:
    if token is None:
        return None
    try:
        return Cursor.decode(token)
    except ValueError as error:
        raise _invalid(parameter, str(error), token) from error


@dataclass(slots=True)
class CursorPagination:
    limit: int
    after: Cursor | None = None
    before: Cursor | None = None


def cursor_pagination_params(
    limit: _LimitParam = settings.default_page_size,
    after: Annotated[
        str | None,
        Query(max_length=200, description="`next_cursor` from the previous page"),
    ] = None,
    before: Annotated[
        str | None,
        Query(max_length=200, description="`previous_cursor` from the next page"),
    ] = None,
) -> CursorPagination:
    """Keyset pagination: no cursor for the first page, then `after` or `before`."""
    if after is not None and before is not None:
        raise _invalid("before", "Send after or before, not both.", before)
    return CursorPagination(
        limit=limit, after=_decode("after", after), before=_decode("before", before)
    )


CursorPaginationDep = Annotated[CursorPagination, Depends(cursor_pagination_params)]


@dataclass(slots=True)
class Window[R]:
    """One page of rows, and the cursors either side of it."""

    rows: list[R]
    next_cursor: str | None
    previous_cursor: str | None


async def keyset_page[R](
    session: AsyncSession,
    query: Select[tuple[R]],
    pagination: CursorPagination,
    *,
    created_at: InstrumentedAttribute[datetime],
    row_id: InstrumentedAttribute[uuid.UUID],
    newest_first: bool = True,
) -> Window[R]:
    """Run `query` (already filtered, not yet ordered) for one page.

    The list is ordered by (created_at, id), newest first unless told otherwise. For
    `after`, it reads onward from the cursor in the list's own order. For `before`, it
    reads backwards from the cursor and flips the rows, so they come out in list order
    either way.

    One extra row is read to learn whether there is another page in the reading
    direction, which is the only way to know that without a COUNT.
    """
    key = tuple_(created_at, row_id)
    forward = pagination.before is None
    if pagination.after is not None:
        position = tuple_(pagination.after.created_at, pagination.after.id)
        query = query.where(key < position if newest_first else key > position)
    if pagination.before is not None:
        position = tuple_(pagination.before.created_at, pagination.before.id)
        query = query.where(key > position if newest_first else key < position)

    # Reading forward follows the list's order; reading backward runs against it.
    descending = newest_first == forward
    order = (created_at.desc(), row_id.desc()) if descending else (created_at, row_id)
    rows = list((await session.scalars(query.order_by(*order).limit(pagination.limit + 1))).all())
    more = len(rows) > pagination.limit
    rows = rows[: pagination.limit]
    if not forward:
        rows.reverse()

    def cursor_at(row: R) -> str:
        return Cursor(getattr(row, created_at.key), getattr(row, row_id.key)).encode()

    if not rows:
        return Window(rows=rows, next_cursor=None, previous_cursor=None)
    if forward:
        # Arriving by `after` means the rows before the cursor are a page behind us.
        has_next, has_previous = more, pagination.after is not None
    else:
        # Arriving by `before` means the page we came from is still ahead.
        has_next, has_previous = True, more
    return Window(
        rows=rows,
        next_cursor=cursor_at(rows[-1]) if has_next else None,
        previous_cursor=cursor_at(rows[0]) if has_previous else None,
    )


class CursorPage[T](BaseModel):
    """A page of a list that grows without bound — see the module docstring.

    No total: counting every matching row is what keyset pagination exists to avoid.
    A null cursor means there is no page in that direction.
    """

    items: list[T]
    limit: int
    next_cursor: str | None = Field(description="Pass as `after` for the next page")
    previous_cursor: str | None = Field(description="Pass as `before` for the previous page")

    @classmethod
    def of(
        cls, rows: Sequence[Any], window: Window[Any], pagination: CursorPagination
    ) -> "CursorPage[T]":
        """`rows` is `window.rows`, or those rows prepared for the caller."""
        return cls(
            items=rows,
            limit=pagination.limit,
            next_cursor=window.next_cursor,
            previous_cursor=window.previous_cursor,
        )
