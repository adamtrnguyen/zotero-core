"""Regression tests for P1 integrity, leaks, journal/undo safety, and ReadMode parity."""

from __future__ import annotations

import json
import os
import stat
from dataclasses import replace
from pathlib import Path

import pytest

from zotero_core.application.services import collections as coll
from zotero_core.application.services import replay, verbs
from zotero_core.domain.errors import Reason, WriteBlocked
from zotero_core.domain.read_mode import ReadMode
from zotero_core.infrastructure import journal as journal_mod
from zotero_core.infrastructure.sqlite.annotations import ZoteroAnnotationStore
from zotero_core.infrastructure.sqlite.duplicates import check_duplicate
from zotero_core.infrastructure.sqlite.search import ZoteroSearchStore
from zotero_core.interfaces.factory import build_context

from .conftest import FakeCookjohn, FakeLinker


def test_with_citekeys_preserves_content_type(zotero):
    zotero.add("PARENT01", title="HTML Note Paper")
    zotero.add(
        "ATTACH01",
        title="Snapshot",
        item_type="attachment",
        parent="PARENT01",
        content_type="text/html",
    )
    zotero.add("ANN00001", title="", item_type="annotation", parent="ATTACH01")

    class _StubBBT:
        def citation_keys(self, keys):
            return dict.fromkeys(keys, "smith2024")

        def search_item(self, query):
            return None

    ctx = build_context(zotero_db_path=zotero.path, bbt=_StubBBT())
    result = ctx.get_sources_with_annotations(include_citekeys=True)
    assert result["count"] == 1
    src = result["sources"][0]
    assert src.citekey == "smith2024"
    assert src.content_type == "text/html"


def test_duplicate_surname_matches_comma_suffix_and_firstname_only(zotero):
    zotero.add(
        "ITEM0001",
        title="A Study of Suffixes",
        creators=[{"creatorType": "author", "firstName": "John", "lastName": "Smith, Jr."}],
    )
    zotero.add(
        "ITEM0002",
        title="Mononym Work",
        creators=[{"creatorType": "author", "firstName": "Plato", "lastName": ""}],
    )
    res1 = check_duplicate(
        zotero.store(),
        title="A Study of Suffixes",
        creators=[{"creatorType": "author", "firstName": "John", "lastName": "Smith, Jr."}],
    )
    assert res1["verdict"] == "warn"
    assert res1["signals"][0]["item_key"] == "ITEM0001"

    res2 = check_duplicate(
        zotero.store(),
        title="Mononym Work",
        creators=[{"creatorType": "author", "firstName": "Plato", "lastName": ""}],
    )
    assert res2["verdict"] == "warn"
    assert res2["signals"][0]["item_key"] == "ITEM0002"


def test_search_for_library_preserves_storage_dir_and_returns_read_mode_none(zotero, tmp_path):
    custom_storage = tmp_path / "custom_storage"
    store = ZoteroSearchStore(zotero.path, library_id=1, storage_dir=custom_storage)
    sibling = store.for_library(2)
    assert sibling.storage_dir == custom_storage
    assert sibling.library_id == 2

    hits, mode = store.items("   ")
    assert hits == ()
    assert mode is ReadMode.NONE
    ft_hits, ft_mode = store.fulltext("   ")
    assert ft_hits == ()
    assert ft_mode is ReadMode.NONE


def test_scoping_excludes_trashed_and_other_library_rows(zotero):
    zotero.add("LIVE0001", title="Live Paper", tags=["shared"], library_id=1)
    zotero.add(
        "TRASH001", title="Trashed Paper", tags=["shared", "gone"], trashed=True, library_id=1
    )
    zotero.add("GRP00001", title="Group Paper", tags=["group"], library_id=2)
    zotero.add("LPDF0001", item_type="attachment", parent="LIVE0001", library_id=1)
    zotero.add("TPDF0001", item_type="attachment", parent="LIVE0001", trashed=True, library_id=1)
    zotero.add("GPDF0001", item_type="attachment", parent="GRP00001", library_id=2)
    zotero.add("LANN0001", item_type="annotation", parent="LPDF0001", library_id=1)
    zotero.add("TANN0001", item_type="annotation", parent="LPDF0001", trashed=True, library_id=1)
    zotero.add("GANN0001", item_type="annotation", parent="GPDF0001", library_id=2)
    zotero.index_fulltext("LPDF0001", "quantum coherence")
    zotero.index_fulltext("TPDF0001", "quantum coherence")
    zotero.index_fulltext("GPDF0001", "quantum coherence")

    item_store = zotero.store()
    tags, _ = item_store.all_tags()
    assert [(t.name, t.item_count) for t in tags] == [("shared", 1)]
    keys, _ = item_store.items_with_tag("shared")
    assert keys == ("LIVE0001",)
    gone_keys, _ = item_store.items_with_tag("gone")
    assert gone_keys == ()

    ann_store = ZoteroAnnotationStore(zotero.path, library_id=1)
    assert ann_store.get_pdf_attachment_key("LIVE0001") == "LPDF0001"
    assert [a.key for a in ann_store.get_annotations("LPDF0001")] == ["LANN0001"]
    assert [s.attachment_key for s in ann_store.get_sources_with_annotations()] == ["LPDF0001"]

    search_store = ZoteroSearchStore(zotero.path, library_id=1)
    ann_hits, _ = search_store.annotations()
    assert [h.annotation_key for h in ann_hits] == ["LANN0001"]
    ft_hits, _ = search_store.fulltext("quantum coherence")
    assert [h.attachment_key for h in ft_hits] == ["LPDF0001"]


def test_journal_permissions_atomic_create_and_unique_db_backups(zotero, tmp_path):
    jdir = tmp_path / "private-journal"
    path = journal_mod.write_manifest("trash_items", before={"k": 1}, journal_dir=str(jdir))
    assert stat.S_IMODE(os.stat(jdir).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600

    b1 = journal_mod.copy_database(str(jdir), zotero.path)
    b2 = journal_mod.copy_database(str(jdir), zotero.path)
    assert b1["database"] != b2["database"]
    assert Path(b1["database"]).exists()
    assert Path(b2["database"]).exists()


def test_failed_and_rolled_back_manifests_are_not_replayed(zotero, cookjohn, session):
    src = zotero.add_collection("Source")
    dst = zotero.add_collection("Target")
    zotero.add("ITEM0001", title="Original")
    zotero.add_to_collection("ITEM0001", src)

    # 1. Failed cookjohn transport marks manifest aborted -> undo() skips it.
    failing = FakeCookjohn(zotero)
    failing.call = lambda tool, args: (_ for _ in ()).throw(RuntimeError("boom"))  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="boom"):
        verbs.update_metadata(
            "ITEM0001", {"title": "Never Landed"}, session=replace(session, cookjohn=failing)
        )
    entries = replay.list_entries(journal=session.journal)
    assert len(entries) == 1
    assert entries[0].replayable is False
    assert "aborted" in (entries[0].blocked_reason or "")

    # 2. ROLLED_BACK move marks manifest rolled_back -> undo() still sees nothing replayable.
    real_call = cookjohn.call

    def fail_src_remove(tool, args):
        if tool == "remove_items_from_collection" and args["collectionKey"] == src:
            raise RuntimeError("remove failed")
        return real_call(tool, args)

    cookjohn.call = fail_src_remove  # type: ignore[method-assign]
    with pytest.raises(WriteBlocked) as exc:
        coll.move_items_between_collections(src, dst, ["ITEM0001"], session=session)
    assert exc.value.code == Reason.ROLLED_BACK

    with pytest.raises(WriteBlocked) as undo_exc:
        replay.undo(session=session)
    assert undo_exc.value.code == Reason.NOTHING_TO_DO


def test_undo_forwards_journal_dir_tightens_match_and_paginates(zotero, session, tmp_path):
    custom_dir = tmp_path / "custom-journal"
    zotero.add("ITEM0001", title="Paper")
    result = verbs.trash_items(["ITEM0001"], journal_dir=str(custom_dir), session=session)
    manifest = Path(result["undo_manifest"])

    # Loose suffix "json" must NOT match!
    with pytest.raises(WriteBlocked) as exc:
        replay.undo("json", journal_dir=str(custom_dir), session=session)
    assert exc.value.code == Reason.MISSING_REQUIRED_FIELD

    # Undo writes BOTH replay manifest and undo record inside custom_dir (not default_dir).
    undo_res = replay.undo(manifest.name, journal_dir=str(custom_dir), session=session)
    assert Path(undo_res["result"]["undo_manifest"]).parent == custom_dir
    assert Path(undo_res["undo_record"]).parent == custom_dir
    assert not list(Path(session.journal.default_dir).glob("*.json"))

    # >205 entries: oldest entry is still addressable by exact filename.
    pag_dir = tmp_path / "many"
    oldest = session.journal.write_manifest(
        "trash_items", before={}, inverse="restore_items(['ITEM0001'])", journal_dir=str(pag_dir)
    )
    for n in range(210):
        session.journal.write_manifest(
            "write_note", before={"n": n}, inverse=None, journal_dir=str(pag_dir)
        )
    plan = replay.undo(Path(oldest).name, journal_dir=str(pag_dir), dry_run=True, session=session)
    assert plan["would_call"]["manifest"] == oldest


def test_remove_items_from_collection_inverse_excludes_not_in_collection(zotero, session):
    c = zotero.add_collection("Papers")
    zotero.add("IN000001", title="In")
    zotero.add("OUT00001", title="Out")
    zotero.add_to_collection("IN000001", c)

    out = coll.remove_items_from_collection(c, ["IN000001", "OUT00001"], session=session)
    assert out["not_in_collection"] == ["OUT00001"]
    assert "OUT00001" not in out["undo_call"]
    assert "IN000001" in out["undo_call"]
    replay.undo(session=session)
    assert zotero.collection_members(c) == ["IN000001"]


def test_create_item_validates_collection_before_creating_item(zotero, cookjohn, session):
    with pytest.raises(WriteBlocked) as exc:
        verbs.create_item(
            "journalArticle", {"title": "No Orphan"}, collection_key="NOSUCH00", session=session
        )
    assert exc.value.code == Reason.UNKNOWN_COLLECTION_KEY
    assert not any(tool == "write_item" for tool, _ in cookjohn.calls)
    assert not zotero.ids


def test_update_collection_blocks_blank_name_siblings_and_cycles(zotero, session):
    parent = zotero.add_collection("Parent", key="PARENT01")
    child = zotero.add_collection("Child", key="CHILD001", parent=parent)
    grand = zotero.add_collection("Grand", key="GRAND001", parent=child)
    zotero.add_collection("Sibling", key="SIBL0001", parent=parent)

    with pytest.raises(WriteBlocked) as blank:
        coll.update_collection(child, name="   ", session=session)
    assert blank.value.code == Reason.MISSING_REQUIRED_FIELD

    with pytest.raises(WriteBlocked) as bad_parent:
        coll.update_collection(child, parent_collection="not-a-key", session=session)
    assert bad_parent.value.code == Reason.MALFORMED_ITEM_KEY

    with pytest.raises(WriteBlocked) as self_cycle:
        coll.update_collection(parent, parent_collection=parent, session=session)
    assert self_cycle.value.code == Reason.COLLECTION_CYCLE

    with pytest.raises(WriteBlocked) as desc_cycle:
        coll.update_collection(parent, parent_collection=grand, session=session)
    assert desc_cycle.value.code == Reason.COLLECTION_CYCLE

    with pytest.raises(WriteBlocked) as dup_sib:
        coll.update_collection(child, name="sibling", session=session)
    assert dup_sib.value.code == Reason.DUPLICATE_ITEM


def test_attachment_verbs_reject_directories_and_handle_undo_call(zotero, tmp_path, session):
    zotero.add("ITEM0001", title="Paper")
    folder = tmp_path / "a_dir"
    folder.mkdir()

    with pytest.raises(WriteBlocked) as e1:
        verbs.link_attachment("ITEM0001", str(folder), session=session)
    assert e1.value.code == Reason.FILE_NOT_FOUND
    with pytest.raises(WriteBlocked) as e2:
        verbs.import_attachment("ITEM0001", str(folder), session=session)
    assert e2.value.code == Reason.FILE_NOT_FOUND

    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")
    imported = verbs.import_attachment("ITEM0001", str(pdf), session=session)
    assert imported["undo_call"] == f"trash_items(['{imported['attachment_key']}'])"

    class _NoKeyLinker(FakeLinker):
        def post(self, path: str, payload: dict) -> dict:
            return {"ok": True}

    linked = verbs.link_attachment(
        "ITEM0001", str(pdf), session=replace(session, linker=_NoKeyLinker(zotero))
    )
    assert linked["undo_call"] is None


def test_annotation_preflight_validates_hex_color_and_numeric_coords(zotero, session):
    zotero.add("ITEM0001", title="Paper")
    zotero.add("PDF00001", item_type="attachment", parent="ITEM0001")

    with pytest.raises(WriteBlocked):
        verbs.create_annotation(
            "PDF00001",
            {"pageIndex": 0, "rects": [[10, 20, 30, 40]]},
            annotation_text="hi",
            annotation_color="#zzzzzz",
            session=session,
        )
    with pytest.raises(WriteBlocked):
        verbs.create_annotation(
            "PDF00001",
            {"pageIndex": -1, "rects": [[10, 20, 30, 40]]},
            annotation_text="hi",
            session=session,
        )
    with pytest.raises(WriteBlocked):
        verbs.create_annotation(
            "PDF00001",
            {"pageIndex": True, "rects": [[10, 20, 30, 40]]},
            annotation_text="hi",
            session=session,
        )
    with pytest.raises(WriteBlocked):
        verbs.create_annotation(
            "PDF00001",
            {"pageIndex": 0, "rects": [["bad", 20, 30, 40]]},
            annotation_text="hi",
            session=session,
        )
    # PDF y increases upward, so higher y maps to a smaller top segment (matching linker).
    assert verbs._sort_index({"pageIndex": 0, "rects": [[10, -5, 20, 30]]}) == "00000|000000|99969"
    assert verbs._sort_index({"pageIndex": 0, "rects": [[10, -50, 20, -5]]}) == "00000|000000|99999"
    assert (
        verbs._sort_index({"pageIndex": 150000, "rects": [[0, 120000, 10, 130000]]})
        == "99999|000000|00000"
    )
    high = verbs._sort_index({"pageIndex": 2, "rects": [[10, 700, 200, 720]]})
    low = verbs._sort_index({"pageIndex": 2, "rects": [[10, 100, 200, 120]]})
    assert high < low


def test_verify_fields_rejects_arbitrary_substring_false_positive(zotero, session):
    zotero.add("ITEM0001", title="A Paper", fields={"date": "2019"})
    with pytest.raises(WriteBlocked) as exc:
        verbs.update_metadata(
            "ITEM0001",
            {"date": "1"},
            session=replace(session, cookjohn=FakeCookjohn(zotero, apply=False)),
        )
    assert exc.value.code == Reason.VERIFICATION_FAILED
    assert exc.value.detail["disagreed"] == ["date"]
    # Manifest was marked aborted because nothing landed.
    entries = replay.list_entries(journal=session.journal)
    assert entries[0].replayable is False
    # Double check JSON payload recorded status=aborted.
    payload = json.loads(Path(entries[0].path).read_text())
    assert payload["status"] == "aborted"
