"""Shared write-gate helpers below both `verbs` and `collections`.

Lives below `verbs` and `collections` so collection verbs can validate item keys and
resolve items without creating a circular import back into `verbs`, and `create_item`
can pre-validate a target collection without leaving behind an orphan item.
"""

from __future__ import annotations

from zotero_core.domain.errors import Reason, WriteBlocked
from zotero_core.domain.ports.catalogue import Catalogue
from zotero_core.domain.ports.write_transport import Cookjohn
from zotero_core.domain.read_mode import ReadMode
from zotero_core.domain.services.gates import VerificationOutcome, verification_verdict
from zotero_core.domain.services.identity import is_key

_NOT_REGULAR = ("note", "attachment", "annotation")


def check_keys(item_keys) -> list[str]:
    """Normalise and shape-check a batch of item keys. Order preserved, duplicates dropped."""
    if isinstance(item_keys, str):
        item_keys = [item_keys]
    keys = list(dict.fromkeys(item_keys or []))
    if not keys:
        raise WriteBlocked(Reason.NO_ITEM_KEYS, "no item keys given — refusing an empty write")
    bad = [k for k in keys if not isinstance(k, str) or not is_key(k)]
    if bad:
        raise WriteBlocked(
            Reason.MALFORMED_ITEM_KEY,
            f"not Zotero item keys (expected 8 uppercase alphanumerics): {bad}",
            {"malformed": bad, "given": keys},
        )
    return keys


def require_items(store: Catalogue, keys: list[str]):
    """Every key must resolve in the user library, or the whole batch is refused."""
    states = store.item_states(keys)
    if states.missing:
        raise WriteBlocked(
            Reason.UNKNOWN_ITEM_KEYS,
            f"no item in the user library for {list(states.missing)} — refusing the whole "
            "batch, because the plugin would apply the rest and report success",
            {"missing": list(states.missing), "given": keys, "read_mode": states.read_mode},
        )
    return states


def require_regular_item(states, key: str) -> None:
    """Refuse notes, attachments, and annotations where only regular items are valid."""
    if states[key].item_type in _NOT_REGULAR:
        raise WriteBlocked(
            Reason.WRONG_ITEM_TYPE,
            f"{key} is a {states[key].item_type}, and metadata fields only exist on "
            "regular items — notes carry their content, attachments carry their file",
            {"item_key": key, "item_type": states[key].item_type},
        )


def check_collection_key(collection_key: str) -> str:
    """Validate an 8-character collection key."""
    if not isinstance(collection_key, str) or not is_key(collection_key):
        raise WriteBlocked(
            Reason.MALFORMED_ITEM_KEY,
            f"{collection_key!r} is not a collection key (8 uppercase alphanumerics)",
            {"collection_key": collection_key},
        )
    return collection_key


def find_collection(cookjohn: Cookjohn, collection_key: str) -> dict:
    """Resolve a collection through cookjohn, refusing if it does not exist."""
    reply = cookjohn.call("get_collection_details", {"collectionKey": collection_key})
    if not isinstance(reply, dict) or not reply:
        raise WriteBlocked(
            Reason.UNKNOWN_COLLECTION_KEY,
            f"no collection with key {collection_key}",
            {"collection_key": collection_key, "reply": reply},
        )
    return reply


def finalize_verification(
    read_mode: ReadMode,
    *,
    exists: bool,
    matched: bool,
    verdict: dict,
    failure_message: str,
) -> dict:
    """Apply the unified `ReadMode.LIVE` vs `SNAPSHOT` rule to a verification dict.

    Raises `WriteBlocked(Reason.VERIFICATION_FAILED)` when a live read disagrees;
    returns `verdict` with `"verified": True` or `"verified": "unverified"` otherwise.
    """
    outcome = verification_verdict(read_mode, exists=exists, matched=matched)
    verdict["read_mode"] = read_mode
    if outcome is VerificationOutcome.VERIFIED:
        verdict["verified"] = True
        return verdict
    if outcome is VerificationOutcome.FAILED:
        verdict["verified"] = False
        raise WriteBlocked(Reason.VERIFICATION_FAILED, failure_message, verdict)
    verdict["verified"] = "unverified"
    return verdict
