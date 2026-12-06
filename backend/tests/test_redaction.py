"""Personal data never reaches a log line or a span (FR-10.8, §1.5 rule 3, §1.7).

Unit cases for `redact()`, then the two real leaks it exists for: a unique violation on
registration (the driver's message names the email twice) and a search query string
(a candidate's name), checked on what the exporter would send to Jaeger.
"""

import time
import uuid
from collections.abc import Iterator

import pytest
from httpx import AsyncClient
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from sqlalchemy import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.enums import Role
from app.auth.models import User
from app.core.redact import redact
from tests.factories import TEST_PASSWORD, make_candidate

# --- redact() -------------------------------------------------------------------------------


def test_an_email_in_an_error_is_masked() -> None:
    assert redact("no mailbox jane@example.com") == "no mailbox j***@example.com"


def test_a_detail_line_is_dropped() -> None:
    """asyncpg's str(): the message, "\\nDETAIL:  …", then "\\nHINT:  …" if any."""
    text = (
        'duplicate key value violates unique constraint "uq_users_email"\n'
        "DETAIL:  Key (email)=(jane@example.com) already exists.\n"
        "HINT:  a hint"
    )
    expected = 'duplicate key value violates unique constraint "uq_users_email"\nHINT:  a hint'
    assert redact(text) == expected


def test_a_detail_over_several_lines_is_dropped_whole() -> None:
    """A NOT NULL or CHECK violation's DETAIL prints the failing row's text columns as
    they are, newlines and all. Only the parts of the error text after it survive:
    SQLAlchemy's statement and "Background" lines, or, in a stack trace, the next
    exception of the chain."""
    row = "Failing row contains (0193, Dear team,\n\nplease call me on +92 300 1234567, Jane Doe)."
    sqlalchemy_message = (
        "(sqlalchemy.dialects.postgresql.asyncpg.IntegrityError) "
        "<class 'asyncpg.exceptions.NotNullViolationError'>: null value in column \"job_id\"\n"
        f"DETAIL:  {row}\n"
        "[SQL: INSERT INTO applications (cover_letter) VALUES ($1)]\n"
        "(Background on this error at: https://sqlalche.me/e/20/gkpj)"
    )
    stack_trace = (
        "Traceback (most recent call last):\n"
        '  File "x.py", line 1, in <module>\n'
        'asyncpg.exceptions.NotNullViolationError: null value in column "job_id"\n'
        f"DETAIL:  {row}\n"
        "\n"
        "The above exception was the direct cause of the following exception:\n"
        "\n"
        "Traceback (most recent call last):\n"
        '  File "y.py", line 2, in <module>\n'
        "sqlalchemy.exc.IntegrityError: (IntegrityError) null value\n"
        f"DETAIL:  {row}"
    )

    # asyncio.TaskGroup raises an ExceptionGroup even for one failure; Python prints each
    # sub-exception's lines behind "    | " and closes it with a "+----" frame line.
    group_trace = (
        "  + Exception Group Traceback (most recent call last):\n"
        '  |   File "z.py", line 3, in <module>\n'
        "  | ExceptionGroup: unhandled errors in a TaskGroup (2 sub-exceptions)\n"
        "  +-+---------------- 1 ----------------\n"
        "    | Traceback (most recent call last):\n"
        '    |   File "z.py", line 4, in boom\n'
        '    | asyncpg.exceptions.NotNullViolationError: null value in column "job_id"\n'
        "    | DETAIL:  Failing row contains (0193, Dear team,\n"
        "    | \n"
        "    | +92 300 1234567, Jane Doe).\n"
        "    +---------------- 2 ----------------\n"
        "    | KeyError: 'k'\n"
        "    +------------------------------------\n"
    )

    for text in (sqlalchemy_message, stack_trace, group_trace):
        redacted = redact(text, max_length=None)
        for leaked in ("DETAIL", "Failing row", "+92 300", "Jane Doe", "please call"):
            assert leaked not in redacted
    assert "[SQL: INSERT INTO applications" in redact(sqlalchemy_message)
    assert "Background on this error" in redact(sqlalchemy_message)
    chained = redact(stack_trace, max_length=None)
    assert "The above exception was the direct cause" in chained
    assert 'File "y.py"' in chained and "sqlalchemy.exc.IntegrityError" in chained
    grouped = redact(group_trace, max_length=None)
    assert "NotNullViolationError" in grouped and "KeyError: 'k'" in grouped  # rest kept


@pytest.mark.parametrize(
    "text",
    [
        "a" * 50_000,  # a long request path: no "@" at all
        "a" * 50_000 + "@",  # … or one at the very end
        "a@" + "b" * 50_000,  # a domain that never reaches a dot
        "[parameters: x" * 3_600,  # parameter blocks that never close
        "Key (" * 10_000,  # constraint keys that never close
        "DETAIL: x\n" + "a\n" * 25_000,  # a DETAIL running to the end
        "DETAIL: x\n" + " |" * 25_000,  # … behind a line prefix that never ends
        "a'%&!#" * 8_000 + "@",  # atext with no address in it
    ],
    ids=[
        "word-run",
        "word-run-then-at",
        "long-domain",
        "parameters",
        "key",
        "detail",
        "detail-prefix",
        "atext-run",
    ],
)
def test_redaction_takes_linear_time_on_hostile_text(text: str) -> None:
    """Every log line goes through redact() on the event loop, uvicorn's access line with
    the (decoded) request path included. A pattern that backtracks quadratically lets one
    anonymous `GET /aaaa…` stall the API: the old email pattern took 0.4 s on 8 KB and
    about 8 s on 32 KB. Linear, 50 KB takes a few milliseconds; 0.5 s leaves room for a
    slow CI machine."""
    started = time.perf_counter()
    redact(text, max_length=None)
    assert time.perf_counter() - started < 0.5


def test_a_long_local_part_is_still_masked() -> None:
    """The local part is bounded at 64 characters for speed. An address that long is
    still masked; only an over-long one (not a valid address) keeps its first part."""
    assert redact("to " + "j" * 64 + "@example.com") == "to j***@example.com"
    assert redact("jane.doe+x@example.com") == "j***@example.com"


@pytest.mark.parametrize(
    "address",
    ["mary.o'connor@example.com", "first%last@example.com", "a&b@example.com", "x!#^~{|}@a.io"],
)
def test_an_address_with_any_character_registration_accepts_is_masked_whole(
    address: str,
) -> None:
    """Registration takes any address email-validator does, apostrophes and the rest of
    RFC 5322's atext included. A narrower pattern matched from after the last character
    it knew and logged most of an O'Connor's name: "mary.o'c***@example.com"."""
    from pydantic import EmailStr, TypeAdapter

    TypeAdapter(EmailStr).validate_python(address)  # a real, registrable address
    local, _, domain = address.partition("@")
    assert redact(f"to {address}.") == f"to {local[0]}***@{domain}."
    # Python's repr of a parameter tuple: the quote joins the match, nothing leaks.
    assert redact("('jane@x.com',)") == "('***@x.com',)"


def test_masking_keeps_the_labels_of_log_fields_and_paths() -> None:
    """ "=" and "/" are atext too, but they separate a log line's fields and a path's
    segments: masking stops at them, so the field name and the path stay readable."""
    assert redact("sent to=jane@example.com") == "sent to=j***@example.com"
    assert redact("GET /api/x?search=jane@x.com") == "GET /api/x?search=j***@x.com"
    assert redact("to=j***@example.com") == "to=j***@example.com"  # masking twice: no change


def test_sqlalchemy_parameters_are_dropped() -> None:
    text = (
        "(IntegrityError) duplicate key\n"
        "[SQL: INSERT INTO users (id, email) VALUES ($1, $2)]\n"
        "[parameters: ('0193', 'a@b.com', 'x')]\n"
        "(Background on this error at: https://sqlalche.me/e/20/gkpj)"
    )
    redacted = redact(text)
    assert "[parameters:" not in redacted
    assert "a@b.com" not in redacted
    assert "[SQL: INSERT INTO users" in redacted
    assert "Background on this error" in redacted


def test_parameters_spanning_lines_are_dropped() -> None:
    text = "boom\n[parameters: ('a@b.com',\n 'second line')]\ntail"
    assert redact(text) == "boom\n\ntail"


def test_a_key_value_fragment_is_dropped() -> None:
    assert "jane" not in redact("Key (email)=(jane@example.com) already exists")


def test_long_text_is_truncated() -> None:
    redacted = redact("x" * 5000)
    assert len(redacted) == 1000
    assert redacted.endswith("…")
    assert len(redact("x" * 5000, max_length=None)) == 5000


def test_none_is_empty_and_anything_else_is_text() -> None:
    assert redact(None) == ""
    assert redact(ValueError("bad value")) == "bad value"


async def test_the_real_unique_violation_redacts_to_nothing_personal(
    session: AsyncSession,
) -> None:
    email = f"jane-{uuid.uuid4().hex[:8]}@example.com"
    row = {"email": email, "password_hash": "x", "role": Role.CANDIDATE}
    await session.execute(insert(User).values(id=uuid.uuid4(), **row))
    await session.commit()

    with pytest.raises(IntegrityError) as caught:
        await session.execute(insert(User).values(id=uuid.uuid4(), **row))
    await session.rollback()

    raw = str(caught.value)
    assert email in raw  # what would have leaked
    assert "@" not in redact(raw)
    assert "@" not in redact(raw, max_length=None)


# --- what the exporter sends ------------------------------------------------------------------


def _strings(span: ReadableSpan) -> Iterator[str]:
    """Every string the exporter would send for a span: attributes, status, events."""
    yield span.name
    if span.status.description:
        yield span.status.description
    for value in (span.attributes or {}).values():
        yield from (value if isinstance(value, tuple) else (value,))
    for event in span.events:
        yield event.name
        for value in (event.attributes or {}).values():
            yield from (value if isinstance(value, tuple) else (value,))


def _all_strings(spans: InMemorySpanExporter) -> list[str]:
    return [s for span in spans.get_finished_spans() for s in _strings(span) if isinstance(s, str)]


async def test_a_duplicate_registration_leaves_no_email_in_any_span(
    anonymous: AsyncClient, spans: InMemorySpanExporter
) -> None:
    body = {
        "email": f"zaphod-{uuid.uuid4().hex[:8]}@example.com",
        "full_name": "Zaphod Beeblebrox",
        "password": TEST_PASSWORD,
    }
    assert (await anonymous.post("/auth/register", json=body)).status_code == 201
    spans.clear()

    duplicate = await anonymous.post("/auth/register", json=body)

    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "duplicate_email"
    # Not vacuous: the failing INSERT was recorded, the driver's message in its status.
    failed = [s for s in spans.get_finished_spans() if s.status.status_code is StatusCode.ERROR]
    assert any("unique constraint" in (s.status.description or "") for s in failed)
    for text in _all_strings(spans):
        assert "@" not in text, text
        assert "Key (email)" not in text, text
        assert "[parameters:" not in text, text


async def test_a_search_term_leaves_no_trace_in_any_span(
    client: AsyncClient, spans: InMemorySpanExporter
) -> None:
    await make_candidate(client, full_name="Zaphod Beeblebrox")
    spans.clear()

    response = await client.get("/candidates", params={"search": "Zaphod"})

    assert response.status_code == 200
    assert spans.get_finished_spans(), "the request was traced"
    for span in spans.get_finished_spans():
        assert "url.query" not in (span.attributes or {})
    for text in _all_strings(spans):
        assert "Zaphod" not in text, text
        assert "search=" not in text, text
