"""Which read mode served a query — the honesty mechanism, given a type.

`zotero.sqlite` is WAL-mode. With the app running, a plain `mode=ro` read can lose to
Zotero's lock; `immutable=1` always answers, but from a SNAPSHOT — it tells sqlite the
file cannot change, so the WAL is ignored and commits not yet checkpointed are missing.

    LIVE      the answer reflects the database as of now (`infrastructure/sqlite/connect.py`)
    SNAPSHOT  the answer may predate a commit that has already happened
    NONE      nothing was read (an empty batch); not a claim about the database

`str, Enum` rather than `enum.StrEnum` so Python 3.10 stays supported while keeping
`== "mode=ro"`, `in {...}`, and `json.dumps` serialization intact. `__str__` is pinned
to `str.__str__` so string interpolation emits `"mode=ro"`, not `"ReadMode.LIVE"`.
History: docs/history/sqlite-reads.md.
"""

from __future__ import annotations

from enum import Enum


class ReadMode(str, Enum):
    """How a sqlite read was served. Values are the CONTRACT — never reword them."""

    LIVE = "mode=ro"
    SNAPSHOT = "immutable=1"
    # Not a mode the database returned: no query ran. Reported rather than left blank so a
    # caller can tell "nothing was read" from "read, and it was live".
    NONE = "none"

    __str__ = str.__str__

    @property
    def is_snapshot(self) -> bool:
        """True when the answer may lag a commit that has already happened.

        The question every post-write verification actually wants to ask, and the reason
        a failed read-back is reported as `unverified` rather than as a failure: under a
        snapshot, "I cannot see it" and "it is not there" are indistinguishable.
        """
        return self is ReadMode.SNAPSHOT
