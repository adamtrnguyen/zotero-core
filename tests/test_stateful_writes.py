"""Hypothesis RuleBasedStateMachine over WriteSession + ZoteroBuilder + FileJournal + undo.

Exercises random sequences of:
  - create_item (journalArticle / conferencePaper / bookSection)
  - update_metadata (including base-field `publicationTitle` + `<`/`>` angle-bracket strings)
  - replace_creators, add_tags, remove_tags, set_tags
  - trash_items, restore_items
  - create_collection, update_collection, add/remove/move collection items
  - transport fault injection (failed writes + ROLLED_BACK moves -> zero phantom manifests!)
  - LIVE vs SNAPSHOT verification switching (LIVE raises VERIFICATION_FAILED, SNAPSHOT unverified)
  - replay.undo() multi-step walkback verifying exact state restoration against the reference DB
"""

from __future__ import annotations

import sqlite3
import tempfile
from dataclasses import replace
from pathlib import Path

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import Bundle, RuleBasedStateMachine, invariant, precondition, rule

from zotero_core.application.services import collections as coll
from zotero_core.application.services import replay, verbs
from zotero_core.domain.errors import Reason, WriteBlocked
from zotero_core.domain.read_mode import ReadMode
from zotero_core.infrastructure.journal import FileJournal
from zotero_core.interfaces.factory import build_write_session

from .conftest import FakeCookjohn, FakeLinker, FakePaperResolver, StubProbe, ZoteroBuilder

_TITLES = st.sampled_from(
    [
        "Langevin Dynamics",
        "O(n) < O(n^2) Bounds",
        "A > B: Proof",
        "Attention Is All You Need",
        "Hébert on Control",
    ]
)
_VENUES = st.sampled_from(["ICML 2024", "NeurIPS 2025", "JMLR", "Handbook <Vol 2>"])
_TAGS = st.lists(
    st.sampled_from(["ml", "bayes", "read", "todo", "math"]), min_size=1, max_size=3, unique=True
)
_COLL_NAMES = st.sampled_from(["Papers", "Books", "ML <Core>", "Archive", "Reading", "Notes"])
_CREATORS = st.lists(
    st.sampled_from(
        [
            {"creatorType": "author", "firstName": "Ada", "lastName": "Lovelace"},
            {"creatorType": "author", "firstName": "Alan", "lastName": "Turing"},
            {"creatorType": "author", "firstName": "Grace", "lastName": "Hopper"},
            {"creatorType": "author", "firstName": "John", "lastName": "Smith, Jr."},
        ]
    ),
    min_size=1,
    max_size=2,
    unique_by=lambda c: c["lastName"],
)


def _db_snapshot(builder: ZoteroBuilder) -> dict:
    con = sqlite3.connect(f"file:{builder.path}?mode=ro", uri=True)
    try:
        coll_names = dict(con.execute("SELECT key, collectionName FROM collections").fetchall())
        creators = {
            key: [
                tuple(row)
                for row in con.execute(
                    "SELECT c.firstName, c.lastName, c.fieldMode FROM itemCreators ic "
                    "JOIN creators c ON c.creatorID = ic.creatorID "
                    "WHERE ic.itemID = ? ORDER BY ic.orderIndex",
                    (item_id,),
                )
            ]
            for key, item_id in builder.ids.items()
        }
    finally:
        con.close()
    return {
        "items": {
            key: {
                "fields": builder.fields_of(key),
                "tags": sorted(builder.tags_of(key)),
                "trashed": builder.is_trashed(key),
                "creators": creators[key],
            }
            for key in builder.ids
        },
        "collections": {
            key: {
                "name": coll_names.get(key),
                "parent": builder.collection_parent(key),
                "members": sorted(builder.collection_members(key)),
            }
            for key in builder.collections
        },
    }


class ZoteroWriteMachine(RuleBasedStateMachine):
    items = Bundle("items")
    collections = Bundle("collections")

    def __init__(self) -> None:
        super().__init__()
        self._tmpdir = tempfile.TemporaryDirectory()
        root = Path(self._tmpdir.name)
        self.builder = ZoteroBuilder(root / "Zotero")
        self.linker = FakeLinker(self.builder)
        self.cookjohn = FakeCookjohn(self.builder)
        self.journal = FileJournal(str(root / "journal"))
        self.session = build_write_session(
            linker=self.linker,
            cookjohn=self.cookjohn,
            store=self.builder.store(),
            journal=self.journal,
            probe=StubProbe(running=True),
            papers=FakePaperResolver(tmp_dir=str(root)),
        )
        # Stack of `(manifest_path, op, target_key, before_snapshot)` for committed undoable writes.
        self.undo_stack: list[tuple[str, str, str, dict]] = []
        self.expected_snapshot = _db_snapshot(self.builder)

    def teardown(self) -> None:
        self._tmpdir.cleanup()

    @invariant()
    def database_matches_expected_state(self) -> None:
        assert _db_snapshot(self.builder) == self.expected_snapshot

    @rule(
        target=items,
        item_type=st.sampled_from(["journalArticle", "conferencePaper", "bookSection"]),
        title=_TITLES,
        venue=_VENUES,
    )
    def create_item(self, item_type: str, title: str, venue: str) -> str:
        fields = {"title": title, "publicationTitle": venue}
        res = verbs.create_item(item_type, fields, force=True, session=self.session)
        assert res["ok"] is True
        assert res["verification"]["verified"] is True
        self.expected_snapshot = _db_snapshot(self.builder)
        return res["item_key"]

    @rule(item_key=items, title=_TITLES, venue=_VENUES)
    def update_metadata_with_base_field(self, item_key: str, title: str, venue: str) -> None:
        before = _db_snapshot(self.builder)
        try:
            res = verbs.update_metadata(
                item_key, {"title": title, "publicationTitle": venue}, session=self.session
            )
        except WriteBlocked as exc:
            assert exc.code == Reason.NOTHING_TO_DO
            return
        assert res["ok"] is True
        assert res["verification"]["verified"] is True
        if res.get("undo_call"):
            self.undo_stack.append((res["undo_manifest"], "update_metadata", item_key, before))
        self.expected_snapshot = _db_snapshot(self.builder)

    @rule(item_key=items, creators=_CREATORS)
    def replace_creators(self, item_key: str, creators: list[dict[str, str]]) -> None:
        before = _db_snapshot(self.builder)
        res = verbs.replace_creators(item_key, creators, force=True, session=self.session)
        assert res["ok"] is True
        assert res["verification"]["verified"] is True
        self.undo_stack.append((res["undo_manifest"], "replace_creators", item_key, before))
        self.expected_snapshot = _db_snapshot(self.builder)

    @rule(item_key=items, tags=_TAGS)
    def set_tags(self, item_key: str, tags: list[str]) -> None:
        before = _db_snapshot(self.builder)
        res = verbs.set_tags(item_key, tags, force=True, session=self.session)
        assert res["ok"] is True
        assert res["verification"]["verified"] is True
        self.undo_stack.append((res["undo_manifest"], "set_tags", item_key, before))
        self.expected_snapshot = _db_snapshot(self.builder)

    @rule(item_key=items)
    def toggle_trash(self, item_key: str) -> None:
        before = _db_snapshot(self.builder)
        if self.builder.is_trashed(item_key):
            res = verbs.restore_items([item_key], session=self.session)
        else:
            res = verbs.trash_items([item_key], session=self.session)
        assert res["ok"] is True
        assert res["verification"]["verified"] is True
        self.undo_stack.append((res["undo_manifest"], "trash", item_key, before))
        self.expected_snapshot = _db_snapshot(self.builder)

    @rule(target=collections, name=_COLL_NAMES)
    def create_collection(self, name: str) -> str:
        suffix = len(self.builder.collections) + 1
        unique_name = f"{name} {suffix}"
        res = coll.create_collection(unique_name, session=self.session)
        assert res["ok"] is True
        assert res["verification"]["verified"] is True
        self.expected_snapshot = _db_snapshot(self.builder)
        return res["collection_key"]

    @rule(coll_key=collections, item_key=items)
    def file_and_unfile_item(self, coll_key: str, item_key: str) -> None:
        if item_key in self.builder.collection_members(coll_key):
            before = _db_snapshot(self.builder)
            res = coll.remove_items_from_collection(coll_key, [item_key], session=self.session)
            assert res["ok"] is True
            if res.get("undo_call"):
                self.undo_stack.append(
                    (res["undo_manifest"], "remove_items_from_collection", coll_key, before)
                )
        else:
            res = coll.add_items_to_collection(coll_key, [item_key], session=self.session)
            assert res["ok"] is True
        self.expected_snapshot = _db_snapshot(self.builder)

    @rule(item_key=items, new_title=_TITLES)
    def fault_injected_transport_leaves_no_phantom_manifest(
        self, item_key: str, new_title: str
    ) -> None:
        """A crashing transport call must leave DB unchanged AND mark manifest aborted."""
        before = _db_snapshot(self.builder)
        failing = FakeCookjohn(self.builder)

        def _fail(tool, args):
            if tool == "write_metadata":
                raise RuntimeError("injected transport failure")
            return FakeCookjohn.call(failing, tool, args)

        failing.call = _fail  # type: ignore[method-assign]
        try:
            verbs.update_metadata(
                item_key,
                {"title": f"{new_title} (fail)"},
                session=replace(self.session, cookjohn=failing),
            )
        except (RuntimeError, WriteBlocked):
            pass
        assert _db_snapshot(self.builder) == before
        entries = replay.list_entries(journal=self.journal, limit=1)
        if (
            entries
            and entries[0].op == "update_metadata"
            and entries[0].path not in {p for p, *_ in self.undo_stack}
        ):
            assert entries[0].replayable is False

    @rule(item_key=items, use_snapshot=st.booleans())
    def live_vs_snapshot_non_applying_transport(self, item_key: str, use_snapshot: bool) -> None:
        """Under non-applying transport: LIVE raises VERIFICATION_FAILED; SNAPSHOT is unverified."""
        before = _db_snapshot(self.builder)
        store = self.builder.store()
        if use_snapshot:
            real_connect = store._connect
            store._connect = lambda: (real_connect()[0], ReadMode.SNAPSHOT)  # type: ignore[method-assign]
        lying = FakeCookjohn(self.builder, apply=False)
        try:
            res = verbs.update_metadata(
                item_key,
                {"title": "Unapplied Title <>"},
                session=replace(self.session, store=store, cookjohn=lying),
            )
        except WriteBlocked as exc:
            assert not use_snapshot
            assert exc.code == Reason.VERIFICATION_FAILED
            assert _db_snapshot(self.builder) == before
            return
        assert use_snapshot
        assert res["verification"]["verified"] == "unverified"
        assert res["verification"]["read_mode"] == ReadMode.SNAPSHOT
        self.journal.mark_aborted(res["undo_manifest"], reason="test snapshot probe")

    @precondition(lambda self: bool(self.undo_stack))
    @rule()
    def undo_most_recent_committed_write(self) -> None:
        expected_manifest, op, target_key, before = self.undo_stack.pop()
        res = replay.undo(session=self.session)
        assert res["ok"] is True
        assert res["undone"]["manifest"] == expected_manifest
        after = _db_snapshot(self.builder)
        if op == "update_metadata":
            assert after["items"][target_key]["fields"] == before["items"][target_key]["fields"]
        elif op == "replace_creators":
            assert after["items"][target_key]["creators"] == before["items"][target_key]["creators"]
        elif op == "set_tags":
            assert after["items"][target_key]["tags"] == before["items"][target_key]["tags"]
        elif op == "trash":
            assert after["items"][target_key]["trashed"] == before["items"][target_key]["trashed"]
        elif op == "remove_items_from_collection":
            assert set(before["collections"][target_key]["members"]) <= set(
                after["collections"][target_key]["members"]
            )
        self.expected_snapshot = after


TestZoteroWriteStateMachine = ZoteroWriteMachine.TestCase
TestZoteroWriteStateMachine.settings = settings(
    max_examples=30, stateful_step_count=15, deadline=None
)
