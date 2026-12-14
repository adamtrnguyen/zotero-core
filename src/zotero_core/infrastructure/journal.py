"""Recording what a write is about to change, so it can be undone.

WHY THIS IS A MANIFEST AND NOT A DATABASE COPY
----------------------------------------------
calibre-core copies metadata.db before every write because a DB rollback is the only
undo that exists there. Neither half of that holds for Zotero:

  * Zotero already keeps rotating daily copies of `zotero.sqlite` beside it
    (`zotero.sqlite.bak`, `.1.bak`, ...; `ls -l ~/Zotero/zotero.sqlite*` for sizes).
    Copying it per call duplicates what already exists.
  * restoring such a copy is not an undo anyone can safely take: it requires closing
    Zotero and reverts every unrelated change since the copy was made.

So "back up before mutating" is honoured per-operation, by recording the state the
write is about to overwrite plus the call that reverses it. `copy_database` is still
here for a caller who wants the full snapshot, with the cost stated.

WHICH OPERATIONS GET A MANIFEST, AND WHY NOT ALL OF THEM
-------------------------------------------------------
Only the ones that overwrite or remove something. A `create` has no prior state --
journalling "nothing was here" would be filing noise, and it invites the habit of
skimming manifests. What gets one:

    trash / restore          the trash flag
    metadata update          the previous value of every field being written
    tag set / tag remove / creator replace  the entire previous list (set and replace
                             REPLACE, not merge)
    note update              the note's title and parent (not its body)
    collection delete        the name, parent, and membership
    collection rename/move   the name and parent
    remove or move items between collections  the membership being changed

Creates and pure additions (`add_tags`, `add_items_to_collection`) do not, because
the inverse of an addition is a removal the caller can already express.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from zotero_core.infrastructure.sqlite.connect import backup_database

# User-private by default (0o700 dir, 0o600 manifests). Ephemeral per sitting; the
# durable undo for trashed items lives in Zotero's own trash until emptied.
DEFAULT_JOURNAL_DIR = str(Path.home() / ".local" / "state" / "zotero-core" / "journal")


def _ensure_private_dir(path: str) -> None:
    os.makedirs(path, mode=0o700, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def write_manifest(
    op: str,
    *,
    before: dict,
    inverse: str | None = None,
    journal_dir: str | None = None,
) -> str:
    """Write one manifest atomically (`O_CREAT | O_EXCL`, `0o600`) and return its path.

    `journal_dir=None` resolves `DEFAULT_JOURNAL_DIR` at call time so test redirects
    take effect. Atomic exclusive open prevents TOCTOU races and symlink following.
    """
    journal_dir = journal_dir or DEFAULT_JOURNAL_DIR
    _ensure_private_dir(journal_dir)
    now_ns = time.time_ns()
    seconds, micros = divmod(now_ns // 1000, 1_000_000)
    payload = {
        "op": op,
        "written_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "inverse": inverse,
        "before": before,
    }
    while True:
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(seconds)) + f"-{micros:06d}"
        path = os.path.join(journal_dir, f"{op}-{stamp}.json")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            seconds, micros = divmod(seconds * 1_000_000 + micros + 1, 1_000_000)
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
        return path


def mark_manifest_aborted(
    manifest_path: str,
    *,
    reason: str,
    status: str = "aborted",
) -> None:
    """Mark a manifest non-replayable after a failed or rolled-back write.

    Preserves the audit record on disk while preventing `replay.undo()` from
    replaying a phantom write that never took effect.
    """
    try:
        with open(manifest_path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(payload, dict):
        return
    payload["status"] = status
    payload["aborted_reason"] = reason
    tmp_path = f"{manifest_path}.tmp.{os.getpid()}.{time.time_ns()}"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
        os.replace(tmp_path, manifest_path)
    except OSError:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def copy_database(dest_dir: str | None, db_path) -> dict:
    """Copy zotero.sqlite aside as one coherent point in time. Its full size per call.

    The database is WAL-mode, so a committed write can sit in `zotero.sqlite-wal` until
    Zotero checkpoints it; the main file alone is not the database. The copy is taken by
    `sqlite.connect.backup_database`: SQLite's backup API from a read-only connection
    when one can read, else a byte copy of the main file with its `-wal` / `-journal`
    named so the copy opens with them. `method` says which.
    """
    dest_dir = dest_dir or DEFAULT_JOURNAL_DIR
    _ensure_private_dir(dest_dir)
    now_ns = time.time_ns()
    seconds, micros = divmod(now_ns // 1000, 1_000_000)
    while True:
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(seconds)) + f"-{micros:06d}"
        dest = os.path.join(dest_dir, f"zotero.sqlite.backup-{stamp}")
        if not os.path.exists(dest):
            break
        seconds, micros = divmod(seconds * 1_000_000 + micros + 1, 1_000_000)
    method, companions = backup_database(Path(db_path), Path(dest))
    out: dict = {
        "database": dest,
        "method": method,
        "wal": companions.get("-wal"),
        "journal": companions.get("-journal"),
    }
    out["bytes"] = sum(os.path.getsize(p) for p in (dest, *companions.values()))
    return out


class FileJournal:
    """The filesystem implementation of `domain.ports.journal.Journal`."""

    def __init__(self, default_dir: str | None = None):
        self.default_dir = default_dir or DEFAULT_JOURNAL_DIR

    def write_manifest(
        self,
        op: str,
        *,
        before: dict,
        inverse: str | None = None,
        journal_dir: str | None = None,
    ) -> str:
        return write_manifest(
            op, before=before, inverse=inverse, journal_dir=journal_dir or self.default_dir
        )

    def mark_aborted(
        self,
        manifest_path: str,
        *,
        reason: str,
        status: str = "aborted",
    ) -> None:
        mark_manifest_aborted(manifest_path, reason=reason, status=status)

    def copy_database(self, dest_dir: str | None, db_path) -> dict:
        return copy_database(dest_dir or self.default_dir, db_path)
