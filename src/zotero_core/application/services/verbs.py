"""The CRUD surface. Item verbs live here; collection verbs live in `collections.py`.

A CALLER NEVER PICKS A TRANSPORT
-------------------------------
That is the whole design constraint, and it is why this module is the surface rather
than one client per plugin. Zotero's write capability is split across two plugins on
two ports with no overlap:

    create / update / notes / tags   cookjohn zotero-mcp-plugin   :23121 (MCP JSON-RPC)
    linked attachments / trash / restore   zotero-linker           :23119 (plain HTTP)

Before this package a caller had to know that split, and two of them learned it by
copying a client. Which transport serves a verb is now an implementation detail of
that verb -- visible in the `transport` field of the result for debugging, never in
the signature.

Reads are NOT re-exported here. `zotero_core.infrastructure` owns them and is already
correct; wrapping them would create a second answer to "what is in the library",
which is the exact failure this package exists to end.

THE GATES
---------
  * Zotero must be RUNNING, with the plugin that verb needs (the inverted
    precondition -- see `liveness.py`)
  * keys are shape-checked, then RESOLVED against the library before anything is sent
  * a create is duplicate-checked first
  * an operation that REPLACES a list refuses unless asked twice
  * whatever is about to be overwritten is journalled, with its inverse where one can be
    expressed (a `write_note` update, and metadata fields that were absent before, have none)
  * the result is re-read rather than believed

WHAT REPLACES RATHER THAN MERGES, AND WHY IT IS GATED
----------------------------------------------------
Two of cookjohn's tools destroy data as a side effect of setting data:

  `write_tag` action='set'        replaces every tag on the item
  `write_metadata` creators=[...]  replaces every creator on the item

So `add_tags` and `remove_tags` are the normal additive/subtractive path; `set_tags` and
`replace_creators` are separately named and refuse without `force=True` so dropping values
is always an explicit decision. History: docs/history/write-verification.md.
"""

from __future__ import annotations

import json
import math
import os
import re

from zotero_core.application.results import ok
from zotero_core.application.services.gates import (
    check_keys,
    finalize_verification,
    find_collection,
    require_items,
    require_regular_item,
)
from zotero_core.application.services.session import WriteSession
from zotero_core.domain.annotation_type import ANNOTATION_TYPE_NAMES
from zotero_core.domain.errors import Reason, WriteBlocked
from zotero_core.domain.ports.catalogue import Catalogue
from zotero_core.domain.read_mode import ReadMode
from zotero_core.domain.services.gates import partition_trash_batch
from zotero_core.domain.services.identity import is_key

_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_ZOTERO_DATE_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2} (.+)$")


# --------------------------------------------------------------------------
# CREATE
# --------------------------------------------------------------------------


def _create_preflight(
    item_type: str,
    fields: dict[str, str],
    collection_key: str | None,
    calibre_uuid: str | None,
) -> dict[str, str]:
    """The shape checks that run before Zotero is touched. Returns the fields to send.

    Split out of `create_item` because the checks and the write are separate concerns
    and the combined function tripped ruff's complexity ceiling -- which is a fair
    signal here rather than a nuisance: it is the part a reader wants to audit on its
    own.
    """
    if not item_type or not isinstance(item_type, str):
        raise WriteBlocked(Reason.UNKNOWN_ITEM_TYPE, "item_type is required")
    fields = dict(fields or {})
    if not fields.get("title", "").strip():
        raise WriteBlocked(
            Reason.MISSING_REQUIRED_FIELD,
            "title is mandatory — an untitled item is near-unfindable in the Zotero GUI",
            {"given_fields": sorted(fields)},
        )
    if collection_key and not is_key(collection_key):
        raise WriteBlocked(
            Reason.MALFORMED_ITEM_KEY,
            f"{collection_key!r} is not a collection key",
            {"collection_key": collection_key},
        )
    if calibre_uuid:
        stamp = f"calibre-uuid: {calibre_uuid}"
        existing = fields.get("extra", "")
        # Appended, never assigned over: `extra` is a free-text field that carries other
        # people's conventions (BBT's Citation Key lives there), and replacing it to add
        # one line would delete them.
        fields["extra"] = f"{existing}\n{stamp}".strip() if existing else stamp
    return fields


def create_item(
    item_type: str,
    fields: dict[str, str],
    *,
    creators: list[dict[str, str]] | None = None,
    tags: list[str] | None = None,
    collection_key: str | None = None,
    calibre_uuid: str | None = None,
    force: bool = False,
    session: WriteSession,
) -> dict:
    """Create a regular item, refusing a guaranteed duplicate.

    `title` is mandatory. cookjohn will create a titleless item quite happily, and it
    is then near-unfindable in the GUI -- the analogue of calibre-core's mandatory
    title/authors rule, which exists because `calibredb add` with no metadata parses
    the FILENAME and silently inverts the record.

    `calibre_uuid` stamps `calibre-uuid: <uuid>` into `extra` and is ALSO the dedupe
    key checked before creating. That is the fix for the divergence this package was
    built to end: `importers/calibre2zotero` deduped on this stamp while
    `calibre-zotero-jump` deduped on a `zotero` identifier held on the Calibre side,
    and the two disagree precisely when a push half-succeeded.

    force=True downgrades a duplicate `block` to a warning carried in the result.
    """
    fields = _create_preflight(item_type, fields, collection_key, calibre_uuid)
    info = session.require("cookjohn")
    if collection_key:
        find_collection(session.cookjohn, collection_key)
    dup = session.duplicates.check(
        title=fields.get("title"),
        doi=fields.get("DOI"),
        isbn=fields.get("ISBN"),
        calibre_uuid=calibre_uuid,
        creators=creators or (),
    )
    if dup["verdict"] == "block" and not force:
        raise WriteBlocked(
            Reason.DUPLICATE_ITEM,
            f"an item with the same identifier already exists — refusing to create "
            f"a second ({[s['signal'] for s in dup['signals']]})",
            {"duplicate_check": dup, "hint": "force=True"},
        )

    arguments: dict = {"action": "create", "itemType": item_type, "fields": fields}
    if creators:
        arguments["creators"] = list(creators)
    if tags:
        arguments["tags"] = list(tags)
    reply = session.cookjohn.call("write_item", arguments)
    item_key = session.cookjohn.find_key(reply)
    if not item_key:
        # cookjohn can answer without a key. Reporting ok=True here would make a
        # no-op indistinguishable from a create -- calibre-core's `add_book` guards
        # the same way against `calibredb` exiting 0 with no id.
        raise WriteBlocked(
            Reason.COOKJOHN_RETURNED_NO_KEY,
            "write_item returned no item key — nothing verifiable was created",
            {"reply": reply},
        )

    result = ok(
        "create_item",
        transport="cookjohn",
        item_key=item_key,
        item_type=item_type,
        title=fields.get("title"),
        duplicate_check=dup,
        cookjohn=reply,
        undo_call=f"trash_items(['{item_key}'])",
        versions=info,
    )
    if collection_key:
        from zotero_core.application.services.collections import add_items_to_collection

        result["collection"] = add_items_to_collection(collection_key, [item_key], session=session)
    # Verify by READING it back: the create is only real if the item resolves.
    after = session.store.item_states([item_key])
    verdict_detail: dict = {}
    if not after[item_key].exists:
        verdict_detail["item_key"] = item_key
        verdict_detail["reply"] = reply
    result["verification"] = finalize_verification(
        after.read_mode,
        exists=bool(after[item_key].exists),
        matched=True,
        verdict=verdict_detail,
        failure_message=f"write_item reported {item_key} but no such item is in the library",
    )
    return result


def _verify_attachment(
    store: Catalogue, attachment_key: str | None, parent_item_key: str, *, expect_file: bool
) -> dict:
    """Confirm the attachment exists, hangs off the right parent, and has a FILE."""
    if not attachment_key:
        return finalize_verification(
            ReadMode.NONE,
            exists=False,
            matched=False,
            verdict={"note": "no attachment key came back, so there is nothing to read back"},
            failure_message="",
        )
    states = store.item_states([attachment_key])
    state = states.get(attachment_key)
    if state is None or not state.exists:
        return finalize_verification(
            states.read_mode,
            exists=False,
            matched=False,
            verdict={
                "note": (
                    "the attachment does not read back. If read_mode is immutable=1 this may "
                    "be a snapshot lagging the commit rather than a failed write"
                ),
            },
            failure_message=f"attachment {attachment_key} did not read back in live database",
        )

    verdict: dict = {"item_type": state.item_type}
    if state.item_type != "attachment":
        verdict["disagreed"] = f"expected an attachment, found {state.item_type!r}"
        return finalize_verification(
            states.read_mode,
            exists=True,
            matched=False,
            verdict=verdict,
            failure_message=verdict["disagreed"],
        )
    if state.parent_key != parent_item_key:
        verdict["disagreed"] = f"expected parent {parent_item_key!r}, found {state.parent_key!r}"
        return finalize_verification(
            states.read_mode,
            exists=True,
            matched=False,
            verdict=verdict,
            failure_message=verdict["disagreed"],
        )

    info = store.attachment_info(attachment_key)
    verdict["link_mode"] = info.get("link_mode")
    verdict["path"] = info.get("path")
    if not expect_file:
        return finalize_verification(
            states.read_mode, exists=True, matched=True, verdict=verdict, failure_message=""
        )
    if info.get("file_exists") is None:
        verdict["file"] = "unresolved"
        verdict["note"] = info.get("note", "the path could not be resolved from the database alone")
        return finalize_verification(
            states.read_mode, exists=True, matched=True, verdict=verdict, failure_message=""
        )
    if not info.get("file_exists"):
        verdict["file"] = "missing"
        verdict["note"] = (
            "the attachment row exists but its file does not — this is the shape of a "
            "dangling link, which opens to an error in Zotero"
        )
        return finalize_verification(
            states.read_mode,
            exists=True,
            matched=False,
            verdict=verdict,
            failure_message=f"attachment {attachment_key} file is missing on disk",
        )
    verdict["file"] = "present"
    return finalize_verification(
        states.read_mode, exists=True, matched=True, verdict=verdict, failure_message=""
    )


def link_attachment(
    parent_item_key: str,
    path: str,
    *,
    title: str | None = None,
    session: WriteSession,
) -> dict:
    """Attach a file BY REFERENCE — no copy into ~/Zotero/storage."""
    check_keys([parent_item_key])
    if not os.path.isabs(path):
        raise WriteBlocked(
            Reason.FILE_NOT_FOUND,
            f"{path!r} is not absolute — Zotero resolves a relative path against its "
            "own working directory, producing an attachment that points at nothing",
            {"path": path},
        )
    if not os.path.isfile(path):
        raise WriteBlocked(
            Reason.FILE_NOT_FOUND,
            f"no regular file at {path} — a linked attachment records the path without reading "
            "it, so this would create a broken link that looks fine until it is opened",
            {"path": path},
        )
    info = session.require("linker")
    require_items(session.store, [parent_item_key])
    reply = session.linker.post(
        "link-attachment",
        {"parentItemKey": parent_item_key, "path": path, "title": title or os.path.basename(path)},
    )
    attachment_key = reply.get("attachmentKey")
    return ok(
        "link_attachment",
        transport="linker",
        parent_item_key=parent_item_key,
        attachment_key=attachment_key,
        path=path,
        linker=reply,
        verification=_verify_attachment(
            session.store, attachment_key, parent_item_key, expect_file=True
        ),
        undo_call=f"trash_items(['{attachment_key}'])" if attachment_key else None,
        versions=info,
    )


def import_attachment(
    parent_item_key: str,
    path: str,
    *,
    title: str | None = None,
    session: WriteSession,
) -> dict:
    """Attach a file BY COPY into Zotero's storage. Contrast `link_attachment`."""
    check_keys([parent_item_key])
    if not os.path.isabs(path):
        raise WriteBlocked(
            Reason.FILE_NOT_FOUND,
            f"{path!r} is not absolute — Zotero reads it from its own working directory, "
            "which is not this process's",
            {"path": path},
        )
    if not os.path.isfile(path):
        raise WriteBlocked(Reason.FILE_NOT_FOUND, f"no regular file at {path}", {"path": path})
    info = session.require("cookjohn")
    require_items(session.store, [parent_item_key])
    arguments = {"action": "import", "parentItemKey": parent_item_key, "filePath": path}
    if title:
        arguments["title"] = title
    reply = session.cookjohn.call("write_item", arguments)
    attachment_key = session.cookjohn.find_key(reply)
    if not attachment_key:
        raise WriteBlocked(
            Reason.COOKJOHN_RETURNED_NO_KEY,
            "cookjohn accepted the import but returned no attachment key — the file may "
            "or may not have been attached; check the parent item",
            {"parent_item_key": parent_item_key, "path": path, "cookjohn": reply},
        )
    return ok(
        "import_attachment",
        transport="cookjohn",
        parent_item_key=parent_item_key,
        attachment_key=attachment_key,
        path=path,
        cookjohn=reply,
        verification=_verify_attachment(
            session.store, attachment_key, parent_item_key, expect_file=True
        ),
        undo_call=f"trash_items(['{attachment_key}'])",
        versions=info,
    )


# --------------------------------------------------------------------------
# UPDATE
# --------------------------------------------------------------------------


def _diff_metadata_fields(
    was: dict[str, str], aliases: dict[str, str], fields: dict[str, str]
) -> tuple[dict[str, str], list[str], bool]:
    """Compute `(overwritten, added, all_unchanged)` honoring Zotero base-field mappings."""

    def _stored_key(name: str) -> str:
        if name in was:
            return name
        mapped = aliases.get(name)
        if mapped and mapped in was:
            return mapped
        return name

    all_unchanged = all(was.get(_stored_key(k)) == v for k, v in fields.items())
    overwritten: dict[str, str] = {}
    added: list[str] = []
    for k in fields:
        stored = _stored_key(k)
        if stored in was:
            overwritten[stored] = was[stored]
        else:
            added.append(k)
    added.sort()
    return overwritten, added, all_unchanged


def update_metadata(
    item_key: str,
    fields: dict[str, str],
    *,
    journal_dir: str | None = None,
    session: WriteSession,
) -> dict:
    """Set metadata fields on one regular item, journalling the previous values."""
    check_keys([item_key])
    if not fields:
        raise WriteBlocked(
            Reason.NOTHING_TO_DO,
            "no fields given — refusing a no-op update",
            {"item_key": item_key},
        )
    info = session.require("cookjohn")
    states = require_items(session.store, [item_key])
    require_regular_item(states, item_key)

    was = session.store.item_fields(item_key)
    aliases = session.store.base_field_map(states[item_key].item_type)
    overwritten, added, all_unchanged = _diff_metadata_fields(was, aliases, fields)
    if all_unchanged:
        raise WriteBlocked(
            Reason.NOTHING_TO_DO,
            f"every field already holds the given value on {item_key} — refusing a no-op write",
            {"item_key": item_key, "fields": sorted(fields)},
        )

    manifest = session.journal.write_manifest(
        "update_metadata",
        before={
            "item_key": item_key,
            "title": states[item_key].title,
            "fields": overwritten,
            "fields_absent_before": added,
            "note": (
                "fields listed in fields_absent_before did not exist; this path cannot "
                "remove a field, so the inverse only covers `fields`"
            ),
        },
        inverse=(f"update_metadata({item_key!r}, {overwritten!r})" if overwritten else None),
        journal_dir=journal_dir,
    )
    try:
        reply = session.cookjohn.call("write_metadata", {"itemKey": item_key, "fields": fields})
    except Exception as exc:
        session.journal.mark_aborted(manifest, reason=str(exc))
        raise
    try:
        verification = _verify_fields(session.store, item_key, fields, states[item_key].item_type)
    except WriteBlocked as exc:
        if exc.code == Reason.VERIFICATION_FAILED and len(exc.detail.get("disagreed", [])) == len(
            fields
        ):
            session.journal.mark_aborted(manifest, reason=exc.reason)
        raise
    result = ok(
        "update_metadata",
        transport="cookjohn",
        item_key=item_key,
        fields_written=fields,
        fields_overwritten=overwritten,
        fields_added=added,
        cookjohn=reply,
        undo_manifest=manifest,
        undo_call=f"update_metadata({item_key!r}, {overwritten!r})" if overwritten else None,
        versions=info,
    )
    result["verification"] = verification
    return result


def _is_zotero_normalized_date(written: str, stored: str) -> bool:
    """True when `stored` is Zotero's multipart date form (`YYYY-MM-DD <written>`)."""
    match = _ZOTERO_DATE_PREFIX_RE.fullmatch(stored)
    if not match:
        return False
    return match.group(1).strip() == written.strip()


def _verify_fields(
    store: Catalogue, item_key: str, written: dict[str, str], item_type: str = ""
) -> dict:
    """Re-read fields and classify each one, handling base-field maps and date normalization."""
    now, read_mode = store.item_fields_with_mode(item_key)
    aliases = store.base_field_map(item_type) if item_type else {}
    normalized: dict[str, str] = {}
    mapped: dict[str, str] = {}
    missing: list[str] = []
    for key, value in written.items():
        stored = now.get(key)
        resolved_name = key
        if stored is None and key in aliases:
            stored = now.get(aliases[key])
            if stored is not None:
                mapped[key] = aliases[key]
                resolved_name = aliases[key]
        if stored == value:
            continue
        if (
            stored is not None
            and resolved_name == "date"
            and _is_zotero_normalized_date(value, stored)
        ):
            normalized[key] = stored
        else:
            mapped.pop(key, None)
            missing.append(key)
    verdict: dict = {}
    if normalized:
        verdict["normalized_by_zotero"] = normalized
    if mapped:
        verdict["mapped_to_type_field"] = mapped
    if missing:
        verdict["disagreed"] = sorted(missing)
        verdict["note"] = (
            "no trace of the written value came back; the post-write read may be an "
            "immutable snapshot lagging the commit, so check the item in Zotero"
        )
    return finalize_verification(
        read_mode,
        exists=True,
        matched=not missing,
        verdict=verdict,
        failure_message=(
            f"metadata update on {item_key} did not verify on live read-back: {sorted(missing)}"
        ),
    )


def _creator_key(creator: dict) -> tuple:
    """A creator reduced to what a comparison should care about.

    Absent and empty are the SAME thing here. A caller writing
    `{"creatorType": "author", "lastName": "Welling"}` gets back
    `{"creatorType": "author", "firstName": "", "lastName": "Welling"}` -- Zotero fills
    the missing half -- and omitting `creatorType` defaults to `"author"`.

    An organisation is single-field (`name`, fieldMode=1) and a person is two-field, so
    both slots are carried rather than one being coerced into the other.
    """
    return (
        (creator.get("creatorType") or "author").strip(),
        (creator.get("firstName") or "").strip(),
        (creator.get("lastName") or "").strip(),
        (creator.get("name") or "").strip(),
    )


def _verify_creators(store: Catalogue, item_key: str, written) -> dict:
    """Re-read the creators and compare IN ORDER."""
    after, read_mode = store.item_creators_with_mode(item_key)
    expected = [_creator_key(c) for c in written]
    actual = [_creator_key(c) for c in after]
    if expected == actual:
        return finalize_verification(
            read_mode,
            exists=True,
            matched=True,
            verdict={"creators_after": list(after)},
            failure_message="",
        )
    verdict: dict = {
        "creators_after": list(after),
        "expected": [dict(c) for c in written],
    }
    if sorted(expected) == sorted(actual):
        verdict["note"] = (
            "the same creators came back in a DIFFERENT ORDER; first-author order drives "
            "duplicate detection, so this is a real difference, not cosmetic"
        )
    else:
        verdict["note"] = (
            "the creators read back do not match what was written; the post-write read "
            "may be an immutable snapshot lagging the commit, so check the item in Zotero"
        )
    return finalize_verification(
        read_mode,
        exists=True,
        matched=False,
        verdict=verdict,
        failure_message=f"creators on {item_key} did not match after live read-back",
    )


def replace_creators(
    item_key: str,
    creators: list[dict[str, str]],
    *,
    force: bool = False,
    journal_dir: str | None = None,
    session: WriteSession,
) -> dict:
    """REPLACE every creator on an item. Refuses without force=True."""
    check_keys([item_key])
    info = session.require("cookjohn")
    states = require_items(session.store, [item_key])
    require_regular_item(states, item_key)

    was = session.store.item_creators(item_key)
    if not force:
        raise WriteBlocked(
            Reason.REFUSING_TO_REPLACE,
            f"this REPLACES all {len(was)} creator(s) on {item_key} rather than adding to "
            "them — pass force=True once you have read what is there",
            {
                "item_key": item_key,
                "current_creators": list(was),
                "would_become": creators,
                "hint": "force=True",
            },
        )
    manifest = session.journal.write_manifest(
        "replace_creators",
        before={"item_key": item_key, "creators": list(was), "title": states[item_key].title},
        inverse=f"replace_creators({item_key!r}, {list(was)!r}, force=True)",
        journal_dir=journal_dir,
    )
    try:
        reply = session.cookjohn.call(
            "write_metadata", {"itemKey": item_key, "creators": list(creators)}
        )
    except Exception as exc:
        session.journal.mark_aborted(manifest, reason=str(exc))
        raise
    try:
        verification = _verify_creators(session.store, item_key, creators)
    except WriteBlocked as exc:
        if exc.code == Reason.VERIFICATION_FAILED:
            session.journal.mark_aborted(manifest, reason=exc.reason)
        raise
    return ok(
        "replace_creators",
        transport="cookjohn",
        item_key=item_key,
        creators_before=list(was),
        creators_written=list(creators),
        cookjohn=reply,
        verification=verification,
        undo_manifest=manifest,
        undo_call=f"replace_creators({item_key!r}, {list(was)!r}, force=True)",
        versions=info,
    )


# --------------------------------------------------------------------------
# tags — additive by default, replacement gated
# --------------------------------------------------------------------------


def add_tags(item_key: str, tags: list[str], *, session: WriteSession) -> dict:
    """Add tags, keeping the existing ones. No manifest: the `undo_call` restores the old list
    with `set_tags(..., force=True)`."""
    return _tag_op("add", item_key, tags, session=session)


def remove_tags(
    item_key: str,
    tags: list[str],
    *,
    journal_dir: str | None = None,
    session: WriteSession,
) -> dict:
    """Remove specific tags, leaving the rest. Journalled — it destroys something."""
    return _tag_op(
        "remove",
        item_key,
        tags,
        journal_dir=journal_dir,
        session=session,
    )


def set_tags(
    item_key: str,
    tags: list[str],
    *,
    force: bool = False,
    journal_dir: str | None = None,
    session: WriteSession,
) -> dict:
    """REPLACE every tag on an item. Refuses without force=True.

    Separate from `add_tags` on purpose. Tags in this library are curated knowledge
    that no online source carries, and `write_tag` action='set' deletes all of them
    to install a new list. A caller who wanted to add one and reached for 'set' would
    not find out until the tags were gone.
    """
    return _tag_op(
        "set",
        item_key,
        tags,
        force=force,
        journal_dir=journal_dir,
        session=session,
    )


def _verify_tags(
    action: str, was, now, requested, *, read_mode: ReadMode = ReadMode.SNAPSHOT
) -> dict:
    """Turn the before/after tag state into a verification verdict."""
    was_s, now_s, want = set(was), set(now), set(requested)
    if action == "add":
        missing = sorted(want - now_s)
        expected = was_s | want
    elif action == "remove":
        missing = sorted(now_s & want)  # these should be GONE
        expected = was_s - want
    else:  # set
        missing = sorted(want - now_s)
        expected = want

    if missing:
        return finalize_verification(
            read_mode,
            exists=True,
            matched=False,
            verdict={
                "disagreed": missing,
                "note": (
                    "the tags read back do not reflect the request; the post-write read may be "
                    "an immutable snapshot lagging the commit, so check the item in Zotero"
                ),
            },
            failure_message=f"{action}_tags disagreed on live read-back: {missing}",
        )

    unexpected = sorted(now_s - expected)
    if unexpected and action == "set":
        return finalize_verification(
            read_mode,
            exists=True,
            matched=False,
            verdict={
                "disagreed": unexpected,
                "note": "set_tags REPLACES; these tags should not have survived",
            },
            failure_message=f"set_tags left unexpected tags on live read-back: {unexpected}",
        )
    verdict: dict = {}
    if unexpected:
        verdict["also_present"] = unexpected
    return finalize_verification(
        read_mode, exists=True, matched=True, verdict=verdict, failure_message=""
    )


def _check_tag_gates(
    action: str, item_key: str, tags: list[str], was: tuple[str, ...], force: bool
) -> None:
    if action == "set" and not tags and not was:
        raise WriteBlocked(
            Reason.NOTHING_TO_DO,
            f"{item_key} already has no tags — refusing a no-op set",
            {"item_key": item_key},
        )
    if action == "set" and not force:
        raise WriteBlocked(
            Reason.REFUSING_TO_REPLACE,
            f"this REPLACES all {len(was)} tag(s) on {item_key} rather than adding to them "
            "— use add_tags to add, or pass force=True to replace deliberately",
            {
                "item_key": item_key,
                "current_tags": list(was),
                "would_become": tags,
                "hint": "force=True or add_tags()",
            },
        )
    if action == "add" and set(tags) <= set(was):
        raise WriteBlocked(
            Reason.NOTHING_TO_DO,
            f"{item_key} already carries {sorted(set(tags))} — refusing a no-op write",
            {"item_key": item_key, "current_tags": list(was)},
        )
    if action == "remove" and not (set(tags) & set(was)):
        raise WriteBlocked(
            Reason.NOTHING_TO_DO,
            f"{item_key} carries none of {sorted(set(tags))} — refusing a no-op write",
            {"item_key": item_key, "current_tags": list(was)},
        )


def _tag_op(
    action: str,
    item_key: str,
    tags: list[str],
    *,
    force: bool = False,
    journal_dir: str | None = None,
    session: WriteSession,
) -> dict:
    check_keys([item_key])
    if not tags and action != "set":
        raise WriteBlocked(
            Reason.NOTHING_TO_DO,
            f"no tags given — refusing a no-op {action}",
            {"item_key": item_key},
        )
    info = session.require("cookjohn")
    require_items(session.store, [item_key])
    was = session.store.item_tags([item_key])[item_key]
    _check_tag_gates(action, item_key, tags, was, force)

    manifest = None
    if action in ("set", "remove"):
        manifest = session.journal.write_manifest(
            f"{action}_tags",
            before={"item_key": item_key, "tags": list(was)},
            inverse=f"set_tags({item_key!r}, {list(was)!r}, force=True)",
            journal_dir=journal_dir,
        )
    try:
        reply = session.cookjohn.call(
            "write_tag", {"action": action, "itemKey": item_key, "tags": list(tags)}
        )
    except Exception as exc:
        if manifest:
            session.journal.mark_aborted(manifest, reason=str(exc))
        raise
    after_map, read_mode = session.store.item_tags_with_mode([item_key])
    now = after_map[item_key]
    try:
        verification = _verify_tags(action, was, now, tags, read_mode=read_mode)
    except WriteBlocked as exc:
        if manifest and exc.code == Reason.VERIFICATION_FAILED:
            session.journal.mark_aborted(manifest, reason=exc.reason)
        raise
    return ok(
        f"{action}_tags",
        transport="cookjohn",
        item_key=item_key,
        tags_before=list(was),
        tags_after=list(now),
        verification=verification,
        cookjohn=reply,
        undo_manifest=manifest,
        undo_call=f"set_tags({item_key!r}, {list(was)!r}, force=True)",
        versions=info,
    )


# --------------------------------------------------------------------------
# notes
# --------------------------------------------------------------------------


def _note_preflight(action, content, parent_item_key, note_key) -> None:
    """Shape checks for a note write, before Zotero is touched."""
    if action not in ("create", "update", "append"):
        raise WriteBlocked(
            Reason.MISSING_REQUIRED_FIELD,
            f"action must be create, update or append (got {action!r})",
        )
    if not (content or "").strip():
        raise WriteBlocked(Reason.MISSING_REQUIRED_FIELD, "note content is required")
    if action == "create" and parent_item_key:
        check_keys([parent_item_key])
    if action in ("update", "append"):
        if not note_key:
            raise WriteBlocked(
                Reason.MISSING_REQUIRED_FIELD, f"note_key is required to {action} a note"
            )
        check_keys([note_key])


def _note_existing_checks(session, action, parent_item_key, note_key, journal_dir) -> str | None:
    """Resolve whichever item the note write depends on, and journal a replacement.

    Returns the manifest path when one was written. Only `update` gets a manifest:
    `append` adds without destroying, and `create` has no prior state.
    """
    if action == "create":
        if parent_item_key:
            require_items(session.store, [parent_item_key])
        return None
    states = require_items(session.store, [note_key])
    if states[note_key].item_type != "note":
        raise WriteBlocked(
            Reason.WRONG_ITEM_TYPE,
            f"{note_key} is a {states[note_key].item_type}, not a note",
            {"item_key": note_key, "item_type": states[note_key].item_type},
        )
    if action != "update":
        return None
    return session.journal.write_manifest(
        "write_note",
        before={
            "note_key": note_key,
            "title": states[note_key].title,
            "parent_key": states[note_key].parent_key,
            # The previous BODY is deliberately not copied -- see `write_note`'s
            # docstring. Recorded as a flag so a reader of the manifest is told what is
            # missing rather than assuming the body was captured.
            "body_recorded": False,
            "note": "content replaced; the previous body was not copied here",
        },
        inverse=None,
        journal_dir=journal_dir,
    )


def _verify_note(store: Catalogue, note_key: str | None, parent_item_key, action: str) -> dict:
    """Confirm the note item exists, is a note, and hangs off the right parent."""
    if not note_key:
        return finalize_verification(
            ReadMode.NONE,
            exists=False,
            matched=False,
            verdict={"note": "cookjohn returned no note key, so there is nothing to read back"},
            failure_message="",
        )
    states = store.item_states([note_key])
    state = states.get(note_key)
    if state is None or not state.exists:
        return finalize_verification(
            states.read_mode,
            exists=False,
            matched=False,
            verdict={
                "note": (
                    "the note does not read back. If read_mode is immutable=1 this may be a "
                    "snapshot lagging the commit rather than a failed write"
                ),
            },
            failure_message=f"note {note_key} did not read back in live database",
        )
    verdict: dict = {"item_type": state.item_type, "body_checked": False}
    if state.item_type != "note":
        verdict["disagreed"] = f"expected a note, found {state.item_type!r}"
        return finalize_verification(
            states.read_mode,
            exists=True,
            matched=False,
            verdict=verdict,
            failure_message=verdict["disagreed"],
        )
    if action == "create" and parent_item_key and state.parent_key != parent_item_key:
        verdict["disagreed"] = f"expected parent {parent_item_key!r}, found {state.parent_key!r}"
        return finalize_verification(
            states.read_mode,
            exists=True,
            matched=False,
            verdict=verdict,
            failure_message=verdict["disagreed"],
        )
    return finalize_verification(
        states.read_mode, exists=True, matched=True, verdict=verdict, failure_message=""
    )


def write_note(
    content: str,
    *,
    parent_item_key: str | None = None,
    note_key: str | None = None,
    action: str = "create",
    tags: list[str] | None = None,
    journal_dir: str | None = None,
    session: WriteSession,
) -> dict:
    """Create, append to, or replace a note."""
    _note_preflight(action, content, parent_item_key, note_key)
    info = session.require("cookjohn")
    manifest = _note_existing_checks(session, action, parent_item_key, note_key, journal_dir)

    arguments: dict = {"action": action, "content": content}
    if parent_item_key and action == "create":
        arguments["parentKey"] = parent_item_key
    if note_key:
        arguments["noteKey"] = note_key
    if tags:
        arguments["tags"] = list(tags)
    try:
        reply = session.cookjohn.call("write_note", arguments)
    except Exception as exc:
        if manifest:
            session.journal.mark_aborted(manifest, reason=str(exc))
        raise
    key = note_key or session.cookjohn.find_key(reply)
    try:
        verification = _verify_note(session.store, key, parent_item_key, action)
    except WriteBlocked as exc:
        if manifest and exc.code == Reason.VERIFICATION_FAILED:
            session.journal.mark_aborted(manifest, reason=exc.reason)
        raise
    return ok(
        f"write_note:{action}",
        transport="cookjohn",
        note_key=key,
        parent_item_key=parent_item_key,
        cookjohn=reply,
        verification=verification,
        undo_manifest=manifest,
        undo_call=f"trash_items(['{key}'])" if action == "create" and key else None,
        versions=info,
    )


# --------------------------------------------------------------------------
# annotations
# --------------------------------------------------------------------------

#: Types whose whole point is the text they cover. A highlight with no
#: `annotationText` reads back as an empty band in the GUI.
_TEXT_BEARING = ("highlight", "underline")


def _validate_annotation_position(annotation_position: dict | None) -> None:
    if not isinstance(annotation_position, dict):
        raise WriteBlocked(
            Reason.MISSING_REQUIRED_FIELD,
            "annotation_position must be a dict with pageIndex and rects",
            {"given": type(annotation_position).__name__},
        )
    if "pageIndex" not in annotation_position or "rects" not in annotation_position:
        raise WriteBlocked(
            Reason.MISSING_REQUIRED_FIELD,
            "annotation_position needs both pageIndex and rects",
            {"given_keys": sorted(annotation_position)},
        )
    page_index = annotation_position["pageIndex"]
    if isinstance(page_index, bool) or not isinstance(page_index, int) or page_index < 0:
        raise WriteBlocked(
            Reason.MISSING_REQUIRED_FIELD,
            f"annotation_position['pageIndex'] must be a non-negative integer (got {page_index!r})",
            {"pageIndex": page_index},
        )
    rects = annotation_position["rects"]
    if not isinstance(rects, list) or not rects:
        raise WriteBlocked(
            Reason.MISSING_REQUIRED_FIELD,
            "annotation_position['rects'] must be a non-empty list of [x0,y0,x1,y1]",
        )
    for rect in rects:
        if not (isinstance(rect, (list, tuple)) and len(rect) == 4) or not all(
            not isinstance(coord, bool) and isinstance(coord, (int, float)) and math.isfinite(coord)
            for coord in rect
        ):
            raise WriteBlocked(
                Reason.MISSING_REQUIRED_FIELD,
                f"each rect must be 4 finite numbers [x0,y0,x1,y1] (got {rect!r})",
            )


def _annotation_preflight(
    parent_item_key: str,
    annotation_type: str,
    annotation_text: str | None,
    annotation_color: str | None,
    annotation_position: dict | None,
) -> dict:
    """Shape checks for an annotation write, before Zotero is touched."""
    if annotation_type not in ANNOTATION_TYPE_NAMES:
        raise WriteBlocked(
            Reason.UNKNOWN_ITEM_TYPE,
            f"annotation_type must be one of {ANNOTATION_TYPE_NAMES} (got {annotation_type!r})",
            {"annotation_type": annotation_type},
        )
    check_keys([parent_item_key])
    if annotation_type in _TEXT_BEARING and not (annotation_text or "").strip():
        raise WriteBlocked(
            Reason.MISSING_REQUIRED_FIELD,
            f"annotation_text is required for a {annotation_type} -- without it the "
            f"annotation reads back as an empty band in the reader",
        )
    _validate_annotation_position(annotation_position)
    colour = (annotation_color or "#ffd400").strip()
    if not _HEX_COLOR_RE.fullmatch(colour):
        raise WriteBlocked(
            Reason.MISSING_REQUIRED_FIELD,
            f"annotation_color must be a 7-character hex like '#ffd400' (got {colour!r})",
        )
    return {
        "annotationType": annotation_type,
        "annotationColor": colour,
        "annotationPosition": json.dumps(annotation_position),
    }


_MAX_SORT_COORD = 99999


def _clamp_int(value: object, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return lo
    return max(lo, min(hi, math.floor(value)))


def _rect_top_y(rect: object) -> float | None:
    if not isinstance(rect, (list, tuple)) or len(rect) != 4:
        return None
    y0, y1 = rect[1], rect[3]
    if any(
        isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
        for v in (y0, y1)
    ):
        return None
    return max(y0, y1)


def _sort_index(position: dict) -> str:
    """Compute Zotero's `page|offset|top` sortIndex in PDF top-to-bottom order.

    PDF user-space coordinates have origin (0, 0) at bottom-left, so y increases upward
    on a page. Zotero sorts `annotationSortIndex` lexicographically ascending, so higher
    y maps to a smaller top segment — matching `linker/bootstrap.js:computeSortIndex`.
    """
    page = _clamp_int(position.get("pageIndex", 0), 0, _MAX_SORT_COORD)
    tops = [y for r in (position.get("rects") or ()) if (y := _rect_top_y(r)) is not None]
    top = 0 if not tops else _clamp_int(_MAX_SORT_COORD - math.floor(max(tops)), 0, _MAX_SORT_COORD)
    return f"{page:05d}|{0:06d}|{top:05d}"


def _verify_annotation(store: Catalogue, key: str | None, parent_item_key: str) -> dict:
    """Confirm the annotation exists and hangs off the attachment it was aimed at."""
    if not key:
        return finalize_verification(
            ReadMode.NONE,
            exists=False,
            matched=False,
            verdict={"note": "linker returned no annotation key, so there is nothing to read back"},
            failure_message="",
        )
    states = store.item_states([key])
    state = states.get(key)
    if state is None or not state.exists:
        return finalize_verification(
            states.read_mode,
            exists=False,
            matched=False,
            verdict={
                "note": (
                    "the annotation does not read back. If read_mode is immutable=1 this may "
                    "be a snapshot lagging the commit rather than a failed write"
                ),
            },
            failure_message=f"annotation {key} did not read back in live database",
        )
    verdict: dict = {"item_type": state.item_type, "rects_checked": False}
    if state.parent_key != parent_item_key:
        verdict["disagreed"] = f"expected parent {parent_item_key!r}, found {state.parent_key!r}"
        return finalize_verification(
            states.read_mode,
            exists=True,
            matched=False,
            verdict=verdict,
            failure_message=verdict["disagreed"],
        )
    return finalize_verification(
        states.read_mode, exists=True, matched=True, verdict=verdict, failure_message=""
    )


def create_annotation(
    parent_item_key: str,
    annotation_position: dict,
    *,
    annotation_type: str = "highlight",
    annotation_text: str | None = None,
    annotation_color: str | None = None,
    annotation_comment: str | None = None,
    page_label: str | None = None,
    tags: list[str] | None = None,
    session: WriteSession,
) -> dict:
    """Create a PDF annotation on an ATTACHMENT.

    `parent_item_key` is the attachment key, NOT the parent bibliographic item --
    annotations hang off the PDF, and pointing this at a `journalArticle` is the
    mistake this verb's WRONG_ITEM_TYPE check exists to catch early.

    `annotation_position` is `{"pageIndex": int, "rects": [[x0,y0,x1,y1], ...]}` in PDF
    coordinate space. Getting those rects is OUTSIDE this package: the caller runs a
    coordinate-aware text search over the PDF (PyMuPDF's `page.search_for` returns
    exactly this shape, one rect per wrapped line) and passes the result in. That split
    is deliberate -- adding a PDF parser to a package whose `dependencies = []` is a
    much larger commitment than adding a verb.

    Served by the LINKER, not cookjohn, and that is a finding rather than a preference.
    cookjohn's `write_item` routes `fields` through Zotero's `setField()`, which only
    accepts itemData fields, so a live create answers:

        Failed to set field "annotationType":
        "annotationType" is not a valid itemData field

    Annotation properties are not itemData -- they live in `itemAnnotations` behind
    their own accessors (`item.annotationType = ...`). In-process plugin JS can reach
    them and an itemData write cannot, which is the same reason the linker exists for
    linked-file attachments. Endpoint: POST /zotero-linker/create-annotation,
    linker >= 0.4.0.
    """
    fields = _annotation_preflight(
        parent_item_key,
        annotation_type,
        annotation_text,
        annotation_color,
        annotation_position,
    )
    info = session.require("linker")
    states = require_items(session.store, [parent_item_key])
    parent_type = states[parent_item_key].item_type
    if parent_type != "attachment":
        raise WriteBlocked(
            Reason.WRONG_ITEM_TYPE,
            f"{parent_item_key} is a {parent_type}, not an attachment -- annotations "
            f"hang off the PDF, not off the bibliographic item",
            {"item_key": parent_item_key, "item_type": parent_type},
        )

    if annotation_text:
        fields["annotationText"] = annotation_text
    if annotation_comment:
        fields["annotationComment"] = annotation_comment
    if page_label:
        fields["annotationPageLabel"] = str(page_label)
    fields["annotationSortIndex"] = _sort_index(annotation_position)

    payload: dict = dict(fields)
    payload["parentItemKey"] = parent_item_key
    if tags:
        payload["tags"] = list(tags)
    reply = session.linker.post("create-annotation", payload)
    key = reply.get("annotationKey")
    return ok(
        "create_annotation",
        transport="linker",
        annotation_key=key,
        parent_item_key=parent_item_key,
        annotation_type=annotation_type,
        linker=reply,
        verification=_verify_annotation(session.store, key, parent_item_key),
        undo_manifest=None,
        undo_call=f"trash_items(['{key}'])" if key else None,
        versions=info,
    )


# --------------------------------------------------------------------------
# DELETE — trash and restore, the only removal this package can express
# --------------------------------------------------------------------------


def _resolve_batch(store, keys: list[str], *, want_trashed: bool, force: bool):
    """Existence + no-op gates. Returns (states, keys_to_send)."""
    states = require_items(store, keys)
    block_code, send_indices, noop_indices = partition_trash_batch(
        want_trashed=want_trashed,
        force=force,
        trashed_flags=tuple(states[k].trashed for k in keys),
    )
    noop = [keys[i] for i in noop_indices]
    if block_code in (Reason.ALREADY_TRASHED, Reason.NOT_TRASHED):
        verb = "already in the trash" if want_trashed else "not in the trash"
        raise WriteBlocked(
            block_code,
            f"{noop} {'is' if len(noop) == 1 else 'are'} {verb} — refusing a no-op write "
            "(pass force=True to skip them and proceed with the rest)",
            {
                "noop": noop,
                "titles": {k: states[k].title for k in noop},
                "read_mode": states.read_mode,
                "hint": "force=True",
            },
        )
    if block_code == Reason.NOTHING_TO_DO:
        raise WriteBlocked(
            Reason.NOTHING_TO_DO,
            "every key in the batch is already in the requested state — nothing to do",
            {"skipped": noop, "read_mode": states.read_mode},
        )
    return states, [keys[i] for i in send_indices]


def _trash_op(
    op: str,
    endpoint: str,
    item_keys,
    *,
    want_trashed: bool,
    force: bool,
    copy_db: bool,
    journal_dir: str | None,
    session: WriteSession,
) -> dict:
    """The shared body of trash_items and restore_items."""
    info = session.require("linker")
    keys = check_keys(item_keys)
    states, to_send = _resolve_batch(session.store, keys, want_trashed=want_trashed, force=force)
    skipped = [k for k in keys if k not in set(to_send)]

    inverse = "restore_items" if op == "trash_items" else "trash_items"
    manifest = session.journal.write_manifest(
        op,
        before={
            "item_keys": to_send,
            "read_mode": states.read_mode,
            "items": [
                {
                    "key": k,
                    "title": states[k].title,
                    "item_type": states[k].item_type,
                    "trashed_before": states[k].trashed,
                    "parent_key": states[k].parent_key,
                    "child_keys": list(states[k].child_keys),
                    "collection_count": states[k].collection_count,
                }
                for k in to_send
            ],
        },
        inverse=f"{inverse}({to_send})",
        journal_dir=journal_dir,
    )
    db_backup = (
        session.journal.copy_database(journal_dir, session.store.db_path) if copy_db else None
    )

    try:
        reply = session.linker.post(endpoint, {"itemKeys": to_send})
    except Exception as exc:
        session.journal.mark_aborted(manifest, reason=str(exc))
        raise
    if reply.get("missing"):
        raise WriteBlocked(
            Reason.PARTIAL_APPLY,
            f"the plugin could not resolve {reply['missing']} even though they resolved in "
            "the database moments earlier — the write was partial",
            {"reply": reply, "sent": to_send, "undo_manifest": manifest},
        )

    after = session.store.item_states(to_send)
    all_exist = all(after[k].exists for k in to_send)
    disagreed = [k for k in to_send if not after[k].exists or after[k].trashed != want_trashed]
    verdict_payload: dict = {}
    if disagreed:
        verdict_payload["disagreed"] = sorted(disagreed)
        verdict_payload["note"] = (
            "the post-write read came from an immutable snapshot, which can lag a "
            "just-committed write; check the item in Zotero rather than trusting this"
        )
    try:
        verification = finalize_verification(
            after.read_mode,
            exists=all_exist,
            matched=not disagreed,
            verdict=verdict_payload,
            failure_message=f"the plugin reported success but {disagreed} did not change state",
        )
    except WriteBlocked as exc:
        if exc.code == Reason.VERIFICATION_FAILED and len(disagreed) == len(to_send):
            session.journal.mark_aborted(manifest, reason=exc.reason)
        raise

    result = ok(
        op,
        transport="linker",
        item_keys=to_send,
        skipped=skipped,
        affected=[
            {
                "key": k,
                "title": states[k].title,
                "item_type": states[k].item_type,
                "child_keys": list(states[k].child_keys),
            }
            for k in to_send
        ],
        linker=reply,
        verification=verification,
        undo_manifest=manifest,
        undo_call=f"{inverse}({to_send})",
        versions=info,
    )
    if db_backup:
        result["database_backup"] = db_backup
    return result


def trash_items(
    item_keys,
    *,
    force: bool = False,
    copy_db: bool = False,
    journal_dir: str | None = None,
    session: WriteSession,
) -> dict:
    """Move items to the Zotero trash. Recoverable — see `restore_items`.

    Recoverable is a property of the endpoint, not a hope: `bootstrap.js` calls
    `Zotero.Items.trashTx`, which sets the trash flag inside a transaction. Nothing
    is erased, and a trashed item is an ordinary state for Zotero.

    Works on any item key the running Zotero can resolve, INCLUDING attachments:
    `bootstrap.js` uses `getByLibraryAndKey`, which accepts any item key (the live
    attachment round trip: docs/history/write-verification.md).

    force=True skips keys that are already trashed instead of refusing the batch. It
    never relaxes the liveness or existence gates.
    """
    return _trash_op(
        "trash_items",
        "trash-items",
        item_keys,
        want_trashed=True,
        force=force,
        copy_db=copy_db,
        journal_dir=journal_dir,
        session=session,
    )


def restore_items(
    item_keys,
    *,
    force: bool = False,
    copy_db: bool = False,
    journal_dir: str | None = None,
    session: WriteSession,
) -> dict:
    """Bring items back out of the trash — the inverse of `trash_items`.

    Exists in the same pass as `trash_items` on purpose: an undo that has to be
    performed by hand in the GUI is not an undo the write path can promise, and
    without it the trash gate's "this is recoverable" claim would be someone else's
    problem.
    """
    return _trash_op(
        "restore_items",
        "restore-items",
        item_keys,
        want_trashed=False,
        force=force,
        copy_db=copy_db,
        journal_dir=journal_dir,
        session=session,
    )
