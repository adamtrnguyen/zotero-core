"""Pure domain decision predicates for write verification, duplicate tiers, liveness, and trash."""

from __future__ import annotations

from enum import Enum

from zotero_core.domain.errors import Reason
from zotero_core.domain.read_mode import ReadMode


class VerificationOutcome(str, Enum):
    """Post-write read-back verdict."""

    VERIFIED = "verified"
    UNVERIFIED = "unverified"
    FAILED = "failed"


def verification_verdict(
    read_mode: ReadMode, *, exists: bool, matched: bool
) -> VerificationOutcome:
    """Classify a post-write read-back from `(read_mode, exists, matched)`.

    An `immutable=1` snapshot (or `none`) cannot distinguish a failed write from a
    checkpoint-lagging snapshot, so any disagreement under a non-live read is
    `UNVERIFIED`, never `FAILED`. A `mode=ro` (`LIVE`) read that disagrees or sees
    a missing row is `FAILED`.
    """
    if exists and matched:
        return VerificationOutcome.VERIFIED
    if read_mode is ReadMode.LIVE:
        return VerificationOutcome.FAILED
    return VerificationOutcome.UNVERIFIED


def classify_duplicate_candidate(
    *,
    doi_match: bool,
    isbn_match: bool,
    uuid_match: bool,
    title_match: bool,
    surname_match: bool,
    trashed: bool,
) -> str:
    """Classify one candidate item match as `'block'`, `'warn'`, or `'ok'`.

    Trashed items are reported as signals but never block or warn.
    A title match requires a matching first-author surname; title alone never warns.
    """
    if trashed:
        return "ok"
    if doi_match or isbn_match or uuid_match:
        return "block"
    if title_match and surname_match:
        return "warn"
    return "ok"


def aggregate_duplicate_verdict(candidate_verdicts: list[str] | tuple[str, ...]) -> str:
    """Fold per-candidate verdicts into the overall `'block' | 'warn' | 'ok'` verdict."""
    if any(v == "block" for v in candidate_verdicts):
        return "block"
    if any(v == "warn" for v in candidate_verdicts):
        return "warn"
    return "ok"


def attribute_liveness(probe_up: bool, transport_error: str) -> tuple[str, bool]:
    """Attribute a failed transport probe -> `(reason_code, app_is_down)`.

    When a connection-level failure (`ZOTERO_NOT_RUNNING` or `COOKJOHN_NOT_INSTALLED`)
    occurs and the app probe says Zotero is down (`probe_up=False`), re-attribute to
    `(Reason.ZOTERO_NOT_RUNNING, True)`. Otherwise preserve `(transport_error, False)`.
    """
    if (
        transport_error
        in (
            Reason.ZOTERO_NOT_RUNNING,
            Reason.COOKJOHN_NOT_INSTALLED,
        )
        and not probe_up
    ):
        return Reason.ZOTERO_NOT_RUNNING, True
    return transport_error, False


def partition_trash_batch(
    *,
    want_trashed: bool,
    force: bool,
    trashed_flags: tuple[bool, ...],
) -> tuple[str | None, tuple[int, ...], tuple[int, ...]]:
    """Partition a trash/restore batch into `(block_code, send_indices, noop_indices)`.

    Returns `(None, send_indices, noop_indices)` when the batch may proceed, or
    `(reason_code, (), noop_indices)` when the gate blocks it.
    """
    noop_indices = tuple(
        i for i, is_trashed in enumerate(trashed_flags) if is_trashed == want_trashed
    )
    send_indices = tuple(
        i for i, is_trashed in enumerate(trashed_flags) if is_trashed != want_trashed
    )
    if noop_indices and not force:
        code = Reason.ALREADY_TRASHED if want_trashed else Reason.NOT_TRASHED
        return code, (), noop_indices
    if not send_indices:
        return Reason.NOTHING_TO_DO, (), noop_indices
    return None, send_indices, noop_indices
