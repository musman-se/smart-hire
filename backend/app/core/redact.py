"""Keeping personal data out of logs and traces.

Error text is the leak nobody writes on purpose. A driver's message carries the values
that failed — `Key (email)=(jane@example.com) already exists`, and SQLAlchemy appends
`[parameters: ('jane@example.com', ...)]` to every statement error — and a log line or a
span that quotes the exception quotes the address with it. Logs are kept for weeks and
read by people who never needed to see a candidate's email; traces sit in Jaeger.

So every exception message that is logged or stored goes through `redact()` first, and
every email address that has to be mentioned goes through `mask_email()`. As a safety
net, the log formatters run every message and stack trace through `redact()` again, and
the span exporter does the same to exception text and masks emails in every attribute.

This module imports nothing from the app, so logging, telemetry and any service can use
it without an import cycle.
"""

import re

# An email-shaped token: something@domain.tld. Deliberately loose — masking a string that
# only looks like an address costs nothing; missing a real one leaks it.
# The local part is bounded at 64 characters (the RFC maximum) on purpose. Unbounded, a
# long run of word characters with no "@" (an 8 KB request path in the access log) makes
# every start position consume the whole run and backtrack: quadratic time, spent on the
# event loop for every log line. Bounded, each start position costs at most 64 steps.
# The local part takes RFC 5322's atext, which registration accepts: with only [\w.+-],
# "mary.o'connor@example.com" matched from the "c" and logged as "mary.o'c***@…". Two
# atext characters are left out on purpose, "=" and "/": they separate a log line's
# key=value fields and a URL's path segments, and taking them would swallow the label
# ("to=j***@…" becoming "t***@…"). People's addresses do not use them; machine-made
# bounce addresses do, and show their part up to the last "=" or "/" unmasked.
_EMAIL = re.compile(r"[\w.!#$%&'*+?^`{|}~-]{1,64}@[\w-]+(?:\.[\w-]+)+")
# Postgres' DETAIL repeats the offending row's values, and a NOT NULL or CHECK violation's
# "Failing row contains (…)" prints text columns as they are, newlines included: a
# multi-line cover letter spans several lines. So everything from DETAIL: up to the next
# part of the error text goes (asyncpg's HINT:, SQLAlchemy's [SQL:, [parameters: and
# "Background" lines, the next exception of a chained stack trace), or to the end of the
# text. Linear: the lookahead fails at once except at the start of a line.
# Inside an ExceptionGroup's stack trace (asyncio.TaskGroup raises one even for a single
# failure) every line of a sub-exception starts with "    | ", so "|" may lead a line too,
# and the group's frame lines ("+-+---- 1 ----", "+------") end a sub-exception. Those are
# matched by their run of dashes, not by a leading "+": a cover letter's line may start
# with "+92 300 …", and ending the drop there would keep the rest of the row.
_DETAIL = re.compile(
    r"^[ \t|]*DETAIL:.*?"
    r"(?=^[ \t|]*(?:HINT:|\[SQL:|\[parameters:|\(Background on this error"
    r"|Traceback \(most recent call last\)|\+ Exception Group Traceback"
    r"|\+(?:-\+)?-{16}"
    r"|The above exception was|During handling of the above exception)|\Z)",
    re.MULTILINE | re.DOTALL,
)
# SQLAlchemy's statement parameters: "[parameters: (...)]", possibly over several lines,
# up to the closing bracket at the end of a line (or of the text). Applied by
# _drop_parameters, never with .sub(): see there.
_PARAMETERS_START = "[parameters: "
_PARAMETERS = re.compile(r"\[parameters: .*?\](?=[ \t]*(?:\n|$))", re.DOTALL)
# "Key (email)=(jane@example.com)" — the column and the value of a violated constraint.
# The column list is bounded (Postgres names are at most 63 characters; a key has a few):
# unbounded, "Key (" repeated without a ")" is quadratic, like the email pattern was.
_KEY_VALUE = re.compile(r"Key \([^)]{0,512}\)=\([^)]*\)")

ELLIPSIS = "…"


def mask_email(address: str) -> str:
    """An address reduced to its first letter and its domain: jane@example.com becomes
    j***@example.com — enough to tell two apart in a log, not enough to write to anyone.
    Anything that is not an address becomes "***"."""
    local, at, domain = address.partition("@")
    if not at or not local or not domain:
        return "***"
    return f"{local[0]}***@{domain}"


def mask_emails_in(text: str) -> str:
    """Every email-shaped token in `text`, masked."""
    if "@" not in text:  # nearly every log line and span attribute: no regex at all
        return text
    return _EMAIL.sub(lambda match: mask_email(match.group(0)), text)


def _drop_parameters(text: str) -> str:
    """Every `[parameters: …]` block removed, in linear time.

    `_PARAMETERS.sub()` would retry at every "[parameters: " when one has no closing
    bracket, each scanning to the end of the text: quadratic on text an attacker can
    shape (a request path is decoded before it is logged). But a block that finds no end
    means no later block can either — any end after a later start is after this one too —
    so the first miss ends the search."""
    parts: list[str] = []
    position = 0
    while (start := text.find(_PARAMETERS_START, position)) != -1:
        match = _PARAMETERS.match(text, start)
        if match is None:
            break
        parts.append(text[position:start])
        position = match.end()
    parts.append(text[position:])
    return "".join(parts)


def redact(text: object, *, max_length: int | None = 1000) -> str:
    """An exception (or any text) made safe to log or store.

    Drops Postgres DETAIL (all of it), SQLAlchemy's statement parameters and constraint
    key/value fragments, masks every email address, and caps the length — a stack of
    chained errors can be megabytes. `max_length=None` keeps the whole text (stack traces).
    """
    if text is None:
        return ""
    result = str(text)
    result = _DETAIL.sub("", result)
    result = _drop_parameters(result)
    result = _KEY_VALUE.sub("Key (…)", result)
    result = mask_emails_in(result)
    if max_length is not None and len(result) > max_length:
        result = result[: max_length - 1] + ELLIPSIS
    return result
