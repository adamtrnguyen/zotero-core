"""Collection CRUD. All of it rides cookjohn's MCP; the caller never sees that.

Collections are the one part of the surface where the plugin exposes a genuinely
dangerous option, and it is a keyword argument on an innocuous-sounding verb:

    delete_collection(collectionKey, deleteItems=True)

cookjohn's own description says "WARNING: This is a destructive operation... Set
deleteItems=true to also send items in the collection to trash." So one boolean turns
"delete this folder" into "trash everything filed in it". It is gated here, refused
without `force=True`, and the membership is journalled first -- because the inverse of
that cascade is a list of item keys nobody would otherwise have.

Deleting a collection is NOT deleting its items by default, which is worth stating
plainly: the items stay in the library, they just stop being filed there. That makes
the default form recoverable only in part -- the collection itself is gone from the
`collections` table and cannot be restored from the trash the way an item can, since
Zotero's trash holds items. So the manifest records the name, the parent, and every
member key, which together are enough to rebuild it by hand.
"""

from __future__ import annotations

from zotero_core.application.results import ok
from zotero_core.application.services.gates import (
    check_collection_key,
    check_keys,
    finalize_verification,
    find_collection,
    require_items,
)
from zotero_core.application.services.session import WriteSession
from zotero_core.domain.errors import Reason, WriteBlocked
from zotero_core.domain.read_mode import ReadMode
from zotero_core.domain.services.identity import is_key


def _member_keys(cookjohn, collection_key: str) -> list[str]:
    """Item keys filed in a collection, for the manifest. Best effort by design.

    A failure to enumerate must not block the operation: the enumeration exists to
    make an undo possible, and refusing to delete an empty-looking collection because
    a read hiccuped would be the gate protecting itself rather than the library. What
    it must not do is report an empty list as if it were confirmed -- so a failure
    surfaces as the string marker below, which reads as unknown in the manifest.
    """
    try:
        reply = cookjohn.call(
            "get_collection_items", {"collectionKey": collection_key, "limit": 1000}
        )
    except WriteBlocked:
        return ["<enumeration failed>"]
    keys: list[str] = []

    def walk(node):
        if isinstance(node, dict):
            for field in ("key", "itemKey"):
                value = node.get(field)
                if isinstance(value, str) and is_key(value):
                    keys.append(value)
                    return
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(reply)
    return list(dict.fromkeys(keys))


def create_collection(
    name: str,
    *,
    parent_collection: str | None = None,
    session: WriteSession,
) -> dict:
    """Create a collection, refusing a name that already exists at the same level.

    The duplicate check is a real gate rather than politeness: Zotero permits two
    sibling collections with identical names, and `calibre2zotero` and
    `calibre-zotero-jump` BOTH look up their target collection by NAME ("calibre").
    A second collection with that name makes which one they find depend on iteration
    order, and half the imports quietly land in the wrong folder.
    """
    if not (name or "").strip():
        raise WriteBlocked(Reason.MISSING_REQUIRED_FIELD, "collection name is required")
    if parent_collection:
        check_collection_key(parent_collection)
    info = session.require("cookjohn")
    if parent_collection:
        find_collection(session.cookjohn, parent_collection)

    existing = session.cookjohn.call("search_collections", {"q": name, "limit": 50})
    clashes = _same_name_siblings(existing, name, parent_collection)
    if clashes:
        raise WriteBlocked(
            Reason.DUPLICATE_ITEM,
            f"a collection named {name!r} already exists at this level ({clashes}) — two "
            "siblings with one name make a name-based lookup nondeterministic",
            {"name": name, "existing": clashes},
        )

    arguments: dict = {"name": name}
    if parent_collection:
        arguments["parentCollection"] = parent_collection
    reply = session.cookjohn.call("create_collection", arguments)
    key = session.cookjohn.find_key(reply, prefer=("collectionKey", "key"))
    if not key:
        raise WriteBlocked(
            Reason.COOKJOHN_RETURNED_NO_KEY,
            "create_collection returned no collection key — nothing verifiable was created",
            {"reply": reply},
        )
    return ok(
        "create_collection",
        transport="cookjohn",
        collection_key=key,
        name=name,
        parent_collection=parent_collection,
        cookjohn=reply,
        verification=_verify_collection(
            session.collections, key, name=name, parent_key=parent_collection
        ),
        undo_call=f"delete_collection({key!r})",
        versions=info,
    )


def _same_name_siblings(
    reply,
    name: str,
    parent_collection: str | None,
    *,
    exclude_key: str | None = None,
) -> list[dict]:
    """Collections matching `name` exactly, at the same nesting level.

    Case-insensitive, because "Calibre" and "calibre" are the same folder to a human
    doing a name lookup and Zotero will happily hold both.
    """
    found: list[dict] = []
    wanted = name.strip().casefold()

    def walk(node):
        if isinstance(node, dict):
            node_key = node.get("key")
            node_name = node.get("name") or node.get("collectionName")
            if (
                node_key != exclude_key
                and isinstance(node_name, str)
                and node_name.strip().casefold() == wanted
            ):
                parent = node.get("parentCollection") or node.get("parentKey") or None
                if (parent or None) == (parent_collection or None):
                    found.append({"key": node_key, "name": node_name})
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(reply)
    return found


def _check_reparent_cycle(collections, collection_key: str, new_parent: str) -> None:
    """Refuse re-parenting a collection under itself or any of its descendants."""
    if new_parent == collection_key:
        raise WriteBlocked(
            Reason.COLLECTION_CYCLE,
            f"cannot set {collection_key} as its own parent collection",
            {"collection_key": collection_key, "parent_collection": new_parent},
        )
    tree = collections.tree()
    parent_by_key = {node.key: node.parent_key for node in tree.flat()}
    cursor: str | None = new_parent
    seen: set[str] = set()
    while cursor and cursor not in seen:
        if cursor == collection_key:
            raise WriteBlocked(
                Reason.COLLECTION_CYCLE,
                f"re-parenting {collection_key} under {new_parent} would create a cycle",
                {"collection_key": collection_key, "parent_collection": new_parent},
            )
        seen.add(cursor)
        cursor = parent_by_key.get(cursor)


def _check_update_collection_gates(
    session: WriteSession,
    collection_key: str,
    *,
    name: str | None,
    parent_collection: str | None,
) -> tuple[str | None, str | None]:
    """Validate rename/re-parent preconditions and return `(old_name, old_parent)`."""
    before = find_collection(session.cookjohn, collection_key)
    old_name = before.get("name") or before.get("collectionName")
    old_parent = before.get("parentCollection") or before.get("parentKey") or None
    if parent_collection:
        find_collection(session.cookjohn, parent_collection)
        _check_reparent_cycle(session.collections, collection_key, parent_collection)
    target_name = name if name is not None else (old_name or "")
    target_parent = (parent_collection or None) if parent_collection is not None else old_parent
    if target_name:
        existing = session.cookjohn.call("search_collections", {"q": target_name, "limit": 50})
        clashes = _same_name_siblings(
            existing, target_name, target_parent, exclude_key=collection_key
        )
        if clashes:
            raise WriteBlocked(
                Reason.DUPLICATE_ITEM,
                f"a collection named {target_name!r} already exists at this level ({clashes})",
                {"collection_key": collection_key, "name": target_name, "existing": clashes},
            )
    return old_name, old_parent


def update_collection(
    collection_key: str,
    *,
    name: str | None = None,
    parent_collection: str | None = None,
    journal_dir: str | None = None,
    session: WriteSession,
) -> dict:
    """Rename or re-parent a collection, journalling the previous name and parent.

    `parent_collection=""` moves it to the top level, which is cookjohn's own
    convention. That is why the parameter defaults to None rather than "": the two
    mean different things here, and collapsing them would make every rename also
    move the collection to the root.
    """
    check_collection_key(collection_key)
    if name is None and parent_collection is None:
        raise WriteBlocked(
            Reason.NOTHING_TO_DO,
            "neither name nor parent_collection given — refusing a no-op update",
            {"collection_key": collection_key},
        )
    if name is not None and not name.strip():
        raise WriteBlocked(
            Reason.MISSING_REQUIRED_FIELD,
            "collection name cannot be blank",
            {"collection_key": collection_key},
        )
    if parent_collection:
        check_collection_key(parent_collection)
    info = session.require("cookjohn")
    old_name, old_parent = _check_update_collection_gates(
        session, collection_key, name=name, parent_collection=parent_collection
    )

    manifest = session.journal.write_manifest(
        "update_collection",
        before={
            "collection_key": collection_key,
            "name": old_name,
            "parent_collection": old_parent,
        },
        inverse=(
            f"update_collection({collection_key!r}, name={old_name!r}, "
            f"parent_collection={(old_parent or '')!r})"
        ),
        journal_dir=journal_dir,
    )
    arguments: dict = {"collectionKey": collection_key}
    if name is not None:
        arguments["name"] = name
    if parent_collection is not None:
        arguments["parentCollection"] = parent_collection
    try:
        reply = session.cookjohn.call("update_collection", arguments)
    except Exception as exc:
        session.journal.mark_aborted(manifest, reason=str(exc))
        raise
    try:
        verification = _verify_collection(
            session.collections, collection_key, name=name, parent_key=parent_collection
        )
    except WriteBlocked as exc:
        if exc.code == Reason.VERIFICATION_FAILED:
            session.journal.mark_aborted(manifest, reason=exc.reason)
        raise
    return ok(
        "update_collection",
        transport="cookjohn",
        collection_key=collection_key,
        before={"name": old_name, "parent_collection": old_parent},
        name=name,
        parent_collection=parent_collection,
        cookjohn=reply,
        verification=verification,
        undo_manifest=manifest,
        versions=info,
    )


def _verify_collection(collections, collection_key: str, *, name=None, parent_key=None) -> dict:
    """Confirm a collection exists and, where given, carries the expected name/parent."""
    tree = collections.tree()
    node = next((n for n in tree.flat() if n.key == collection_key), None)
    if node is None:
        return finalize_verification(
            tree.read_mode,
            exists=False,
            matched=False,
            verdict={
                "note": (
                    "the collection does not read back. If read_mode is immutable=1 this may "
                    "be a snapshot lagging the commit rather than a failed write"
                ),
            },
            failure_message=f"collection {collection_key} did not read back in live database",
        )
    disagreed = {}
    if name is not None and node.name != name:
        disagreed["name"] = {"expected": name, "found": node.name}
    if parent_key is not None and node.parent_key != (parent_key or None):
        disagreed["parent_key"] = {"expected": parent_key, "found": node.parent_key}
    if disagreed:
        return finalize_verification(
            tree.read_mode,
            exists=True,
            matched=False,
            verdict={"disagreed": disagreed},
            failure_message=f"collection {collection_key} disagreed on read-back: {disagreed}",
        )
    return finalize_verification(
        tree.read_mode,
        exists=True,
        matched=True,
        verdict={"path": node.path},
        failure_message="",
    )


def _members_of(collections, collection_key: str) -> tuple[set[str], ReadMode]:
    members = collections.items(collection_key, include_trashed=True)
    return {m.item_key for m in members.members}, members.read_mode


def _verify_membership(collections, collection_key: str, keys, *, present: bool) -> dict:
    """Confirm each key IS (or is NOT) in the collection after the write."""
    after, read_mode = _members_of(collections, collection_key)
    wanted = set(keys)
    wrong = sorted(wanted - after) if present else sorted(wanted & after)
    if not wrong:
        return finalize_verification(
            read_mode, exists=True, matched=True, verdict={}, failure_message=""
        )
    field = "missing_from_collection" if present else "still_in_collection"
    return finalize_verification(
        read_mode,
        exists=True,
        matched=False,
        verdict={
            field: wrong,
            "note": (
                "the membership does not read back as expected. If read_mode is immutable=1 "
                "this may be a snapshot lagging the commit rather than a failed write"
            ),
        },
        failure_message=(
            f"collection {collection_key} membership disagreed on live read-back: {wrong}"
        ),
    )


def _verify_gone(collections, collection_key: str) -> dict:
    """Confirm a collection is ABSENT. The one verification that inverts."""
    tree = collections.tree()
    still_there = any(node.key == collection_key for node in tree.flat())
    if not still_there:
        return finalize_verification(
            tree.read_mode, exists=True, matched=True, verdict={}, failure_message=""
        )
    return finalize_verification(
        tree.read_mode,
        exists=True,
        matched=False,
        verdict={
            "note": (
                "the collection still reads as present. If read_mode is immutable=1 this may "
                "be a snapshot taken before the commit rather than a failed delete — check "
                "Zotero before rebuilding, because a rebuild creates a NEW key"
            ),
        },
        failure_message=f"collection {collection_key} still exists in live database after delete",
    )


def delete_collection(
    collection_key: str,
    *,
    delete_items: bool = False,
    force: bool = False,
    journal_dir: str | None = None,
    session: WriteSession,
) -> dict:
    """Delete a collection. Items stay in the library unless `delete_items=True`."""
    check_collection_key(collection_key)
    info = session.require("cookjohn")
    before = find_collection(session.cookjohn, collection_key)
    members = _member_keys(session.cookjohn, collection_key)

    if delete_items and not force:
        raise WriteBlocked(
            Reason.REFUSING_CASCADE_DELETE,
            f"delete_items=True would send {len(members)} item(s) to the trash as well as "
            "deleting the collection — pass force=True to mean it",
            {
                "collection_key": collection_key,
                "name": before.get("name") or before.get("collectionName"),
                "members": members,
                "hint": "force=True, or delete_items=False to keep the items",
            },
        )

    name = before.get("name") or before.get("collectionName")
    manifest = session.journal.write_manifest(
        "delete_collection",
        before={
            "collection_key": collection_key,
            "name": name,
            "parent_collection": before.get("parentCollection") or before.get("parentKey"),
            "members": members,
            "delete_items": delete_items,
        },
        inverse=(
            f"create_collection({name!r}) then add_items_to_collection(<new key>, {members!r})"
        ),
        journal_dir=journal_dir,
    )
    arguments: dict = {"collectionKey": collection_key}
    if delete_items:
        arguments["deleteItems"] = True
    try:
        reply = session.cookjohn.call("delete_collection", arguments)
    except Exception as exc:
        session.journal.mark_aborted(manifest, reason=str(exc))
        raise
    try:
        verification = _verify_gone(session.collections, collection_key)
    except WriteBlocked as exc:
        if exc.code == Reason.VERIFICATION_FAILED:
            session.journal.mark_aborted(manifest, reason=exc.reason)
        raise
    return ok(
        "delete_collection",
        transport="cookjohn",
        collection_key=collection_key,
        name=name,
        members_at_deletion=members,
        items_trashed=bool(delete_items),
        cookjohn=reply,
        verification=verification,
        undo_manifest=manifest,
        versions=info,
    )


def add_items_to_collection(
    collection_key: str,
    item_keys,
    *,
    session: WriteSession,
) -> dict:
    """File items into a collection. No manifest — the inverse is a removal."""
    check_collection_key(collection_key)
    keys = check_keys(item_keys)
    info = session.require("cookjohn")
    require_items(session.store, keys)
    find_collection(session.cookjohn, collection_key)
    before_members, _ = _members_of(session.collections, collection_key)
    reply = session.cookjohn.call(
        "add_items_to_collection", {"collectionKey": collection_key, "itemKeys": keys}
    )
    return ok(
        "add_items_to_collection",
        transport="cookjohn",
        collection_key=collection_key,
        item_keys=keys,
        already_present=sorted(set(keys) & before_members),
        cookjohn=reply,
        verification=_verify_membership(session.collections, collection_key, keys, present=True),
        undo_call=f"remove_items_from_collection({collection_key!r}, {keys!r})",
        versions=info,
    )


def remove_items_from_collection(
    collection_key: str,
    item_keys,
    *,
    journal_dir: str | None = None,
    session: WriteSession,
) -> dict:
    """Unfile items from a collection. The items stay in the library."""
    check_collection_key(collection_key)
    keys = check_keys(item_keys)
    info = session.require("cookjohn")
    require_items(session.store, keys)
    find_collection(session.cookjohn, collection_key)

    before_members, _ = _members_of(session.collections, collection_key)
    actually_present = [k for k in keys if k in before_members]
    not_in_collection = sorted(set(keys) - before_members)
    inverse_call = (
        f"add_items_to_collection({collection_key!r}, {actually_present!r})"
        if actually_present
        else None
    )
    manifest = session.journal.write_manifest(
        "remove_items_from_collection",
        before={
            "collection_key": collection_key,
            "item_keys": keys,
            "removed_keys": actually_present,
            "not_in_collection": not_in_collection,
        },
        inverse=inverse_call,
        journal_dir=journal_dir,
    )
    try:
        reply = session.cookjohn.call(
            "remove_items_from_collection", {"collectionKey": collection_key, "itemKeys": keys}
        )
    except Exception as exc:
        session.journal.mark_aborted(manifest, reason=str(exc))
        raise
    try:
        verification = _verify_membership(session.collections, collection_key, keys, present=False)
    except WriteBlocked as exc:
        if exc.code == Reason.VERIFICATION_FAILED:
            session.journal.mark_aborted(manifest, reason=exc.reason)
        raise
    return ok(
        "remove_items_from_collection",
        transport="cookjohn",
        collection_key=collection_key,
        item_keys=keys,
        not_in_collection=not_in_collection,
        cookjohn=reply,
        verification=verification,
        undo_manifest=manifest,
        undo_call=inverse_call,
        versions=info,
    )


def move_items_between_collections(
    from_collection_key: str,
    to_collection_key: str,
    item_keys,
    *,
    force: bool = False,
    journal_dir: str | None = None,
    session: WriteSession,
) -> dict:
    """Move items from one collection to another. ONE verb, ONE manifest, WITH ROLLBACK."""
    check_collection_key(from_collection_key)
    check_collection_key(to_collection_key)
    if from_collection_key == to_collection_key:
        raise WriteBlocked(
            Reason.NOTHING_TO_DO,
            "source and target are the same collection — refusing a no-op move",
            {"collection_key": from_collection_key},
        )
    keys = check_keys(item_keys)
    info = session.require("cookjohn")
    require_items(session.store, keys)
    find_collection(session.cookjohn, from_collection_key)
    find_collection(session.cookjohn, to_collection_key)

    before = {
        m.item_key
        for m in session.collections.items(from_collection_key, include_trashed=True).members
    }
    absent = [key for key in keys if key not in before]
    if absent and not force:
        raise WriteBlocked(
            Reason.NOTHING_TO_DO,
            f"{len(absent)} of {len(keys)} item(s) are not in the source collection — "
            "moving them would only file them into the target",
            {"not_in_source": absent, "source_holds": sorted(before)},
        )

    target_before = {
        m.item_key
        for m in session.collections.items(to_collection_key, include_trashed=True).members
    }
    new_to_target = [key for key in keys if key not in target_before]

    manifest = session.journal.write_manifest(
        "move_items_between_collections",
        before={
            "from_collection_key": from_collection_key,
            "to_collection_key": to_collection_key,
            "item_keys": keys,
            "source_members_before": sorted(before),
            "already_in_target": sorted(set(keys) & target_before),
        },
        inverse=(
            f"move_items_between_collections({to_collection_key!r}, "
            f"{from_collection_key!r}, {keys!r})"
        ),
        journal_dir=journal_dir,
    )

    try:
        added = session.cookjohn.call(
            "add_items_to_collection", {"collectionKey": to_collection_key, "itemKeys": keys}
        )
    except Exception as exc:
        session.journal.mark_aborted(manifest, reason=str(exc))
        raise
    try:
        removed = session.cookjohn.call(
            "remove_items_from_collection",
            {"collectionKey": from_collection_key, "itemKeys": keys},
        )
    except Exception as exc:
        try:
            if new_to_target:
                session.cookjohn.call(
                    "remove_items_from_collection",
                    {"collectionKey": to_collection_key, "itemKeys": new_to_target},
                )
        except Exception as undo_exc:
            raise WriteBlocked(
                Reason.PARTIAL_APPLY,
                "the remove failed AND the rollback failed — items are in both "
                "collections; undo with the manifest",
                {
                    "error": str(exc),
                    "rollback_error": str(undo_exc),
                    "undo_manifest": manifest,
                },
            ) from exc
        session.journal.mark_aborted(manifest, reason=str(exc), status="rolled_back")
        raise WriteBlocked(
            Reason.ROLLED_BACK,
            f"could not remove from the source collection: {exc} — the add was undone, "
            "nothing changed",
            {"error": str(exc), "undo_manifest": manifest},
        ) from exc

    after_source, src_mode = _members_of(session.collections, from_collection_key)
    after_target, dst_mode = _members_of(session.collections, to_collection_key)
    combined_mode = (
        ReadMode.SNAPSHOT if (src_mode.is_snapshot or dst_mode.is_snapshot) else src_mode
    )
    still_in_source = sorted(set(keys) & after_source)
    missing_from_target = sorted(set(keys) - after_target)
    matched = not still_in_source and not missing_from_target
    verdict_payload: dict = {
        "still_in_source": still_in_source,
        "missing_from_target": missing_from_target,
    }
    if not matched:
        verdict_payload["note"] = (
            "the move does not read back on both collections; if read_mode is immutable=1 "
            "this may be a snapshot lagging the commit"
        )
    verification = finalize_verification(
        combined_mode,
        exists=True,
        matched=matched,
        verdict=verdict_payload,
        failure_message=(
            f"move from {from_collection_key} to {to_collection_key} did not verify on live "
            f"read-back (still_in_source={still_in_source}, "
            f"missing_from_target={missing_from_target})"
        ),
    )

    return ok(
        "move_items_between_collections",
        transport="cookjohn",
        from_collection_key=from_collection_key,
        to_collection_key=to_collection_key,
        item_keys=keys,
        not_in_source=absent,
        cookjohn={"added": added, "removed": removed},
        verification=verification,
        undo_manifest=manifest,
        undo_call=(
            f"move_items_between_collections({to_collection_key!r}, "
            f"{from_collection_key!r}, {keys!r})"
        ),
        versions=info,
    )
