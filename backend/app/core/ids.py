"""Primary-key ids: UUID version 7.

A version 7 UUID (RFC 9562) starts with the creation time in milliseconds, followed by
random bits:

    48 bits  Unix time, milliseconds   - ids made later sort after ids made earlier
     4 bits  version (7)
    12 bits  random
     2 bits  variant (RFC 9562)
    62 bits  random

Why not version 4, which is all random? A primary-key index is sorted by id. Random ids
land anywhere in it, so every insert dirties a different page and, once the index is
bigger than memory, reads one from disk first. Time-ordered ids land at the end, like a
counting number, so inserts keep touching the same few pages. On tables headed for
millions of rows that is the difference that matters; lookups by id are equally fast
either way.

What it keeps from version 4: 74 random bits, far too many to guess or count through,
so /jobs/{id} still reveals nothing about how many jobs exist. What it gives up: the id
shows when the row was created, to the millisecond. Every table using it has a
created_at already, and none of them treats its creation time as a secret.

Ids made within the same millisecond are not ordered among themselves (the 74 bits after
the timestamp are random). That costs nothing: they still land in the same corner of the
index, and nothing in the code sorts by id alone.

Python 3.14 adds uuid.uuid7(); this project runs 3.13. When it upgrades, new_id can
return uuid.uuid7() and this module shrinks to one line.
"""

import os
import time
import uuid

_TIMESTAMP_MASK = (1 << 48) - 1
_VERSION_MASK = 0xF << 76
_VARIANT_MASK = 0x3 << 62


def new_id() -> uuid.UUID:
    """A fresh UUID version 7 — the primary key for every UUID table."""
    milliseconds = time.time_ns() // 1_000_000
    random_bits = int.from_bytes(os.urandom(10))  # 80 bits; 6 are overwritten below
    value = (milliseconds & _TIMESTAMP_MASK) << 80 | random_bits
    value = (value & ~_VERSION_MASK) | (0x7 << 76)
    value = (value & ~_VARIANT_MASK) | (0x2 << 62)
    return uuid.UUID(int=value)
