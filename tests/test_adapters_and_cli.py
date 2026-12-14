"""Coverage tests for HTTP adapters, GUI entities, context facade, arguments, and CLI."""

from __future__ import annotations

import email.message
import io
import json
import urllib.error

import pytest

from zotero_core.domain.entities.gui import (
    ReaderPosition,
    ReaderState,
    TabState,
    WindowState,
    ZoteroCollection,
    ZoteroItem,
)
from zotero_core.domain.errors import Reason, WriteBlocked
from zotero_core.infrastructure.http.bbt import BetterBibTeXClient
from zotero_core.infrastructure.http.bridge import ZoteroBridgeClient, ZoteroBridgeError
from zotero_core.infrastructure.transports.cookjohn import CookjohnClient
from zotero_core.infrastructure.transports.linker import LinkerClient
from zotero_core.interfaces import arguments, cli
from zotero_core.interfaces.factory import build_context


class _FakeHTTPResponse:
    def __init__(self, payload: bytes | str):
        self._data = payload.encode("utf-8") if isinstance(payload, str) else payload

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False

    def read(self, n: int = -1) -> bytes:
        return self._data if n < 0 else self._data[:n]


# ---------------------------------------------------------------------------
# interfaces/arguments.py
# ---------------------------------------------------------------------------


def test_parse_types_handles_csv_list_empty_and_unknown():
    assert arguments.parse_types(None) is None
    assert arguments.parse_types("") is None
    assert arguments.parse_types([]) is None
    assert arguments.parse_types("highlight, note , ") == {"highlight", "note"}
    assert arguments.parse_types(["highlight", " ", "ink"]) == {"highlight", "ink"}
    assert arguments.parse_types(123) is None


# ---------------------------------------------------------------------------
# infrastructure/http/bbt.py
# ---------------------------------------------------------------------------


def test_bbt_client_citation_keys_search_and_error_handling(monkeypatch):
    client = BetterBibTeXClient("http://127.0.0.1:23119/better-bibtex/json-rpc")
    assert client.citation_keys([]) == {}

    responses = [
        {"jsonrpc": "2.0", "id": 1, "result": {"AAAA1111": "smith2024", "BBBB2222": 99}},
        {"jsonrpc": "2.0", "id": 1, "result": [{"id": "http://zotero.org/users/1/items/AAAA1111"}]},
        {"jsonrpc": "2.0", "id": 1, "result": "not-a-dict"},
        "not-even-an-object",
    ]
    it = iter(responses)
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda *a, **k: _FakeHTTPResponse(json.dumps(next(it)))
    )
    assert client.citation_keys(["AAAA1111", "BBBB2222"]) == {"AAAA1111": "smith2024"}
    assert client.search_item("smith2024") == {"id": "http://zotero.org/users/1/items/AAAA1111"}
    assert client.citation_keys(["AAAA1111"]) == {}
    assert client.search_item("smith2024") is None

    # HTTPError and URLError return None cleanly without leaking handles.
    def _http_err(*_a, **_k):
        raise urllib.error.HTTPError(
            client.url, 500, "Err", email.message.Message(), io.BytesIO(b"boom")
        )

    monkeypatch.setattr("urllib.request.urlopen", _http_err)
    assert client.search_item("smith2024") is None

    monkeypatch.setattr(
        "urllib.request.urlopen", lambda *a, **k: (_ for _ in ()).throw(urllib.error.URLError("no"))
    )
    assert client.citation_keys(["AAAA1111"]) == {}

    # Non-HTTP scheme returns None without touching urlopen.
    assert BetterBibTeXClient("file:///etc/passwd").search_item("x") is None


# ---------------------------------------------------------------------------
# infrastructure/http/bridge.py & domain/entities/gui.py
# ---------------------------------------------------------------------------


def test_bridge_client_and_gui_entities(monkeypatch):
    raw_window = {
        "ok": True,
        "zoteroVersion": "7.0",
        "collectedAt": "2026-01-01T00:00:00Z",
        "sections": {
            "selectedCollection": {"key": "COLL0001", "name": "ML", "id": 7},
            "selectedItems": [
                {
                    "key": "ITEM0001",
                    "itemType": "journalArticle",
                    "title": "Paper",
                    "isAttachment": False,
                }
            ],
            "tabs": {
                "selectedID": "tab-1",
                "selectedType": "reader",
                "all": [{"type": "reader", "title": "Paper", "itemID": 1, "selected": True}],
            },
            "readers": [
                {
                    "tabID": "tab-1",
                    "isActiveTab": True,
                    "attachmentKey": "PDF00001",
                    "contentType": "application/pdf",
                    "parentKey": "ITEM0001",
                    "title": "Paper",
                    "position": {"pageIndex": 0, "pageNumber": 1, "scrollYPercent": 25.0},
                }
            ],
        },
        "errors": {},
    }

    bridge = ZoteroBridgeClient("http://127.0.0.1:23119/zotero-bridge/window-state")
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda url, timeout=None: _FakeHTTPResponse(
            json.dumps({"ok": True} if "/ping" in str(url) else raw_window)
        ),
    )
    assert bridge.ping() == {"ok": True}
    state = bridge.get_window_state()
    assert isinstance(state, WindowState)
    assert state.selected_collection == ZoteroCollection(key="COLL0001", name="ML", id=7)
    assert state.selected_items == [
        ZoteroItem(key="ITEM0001", item_type="journalArticle", title="Paper", is_attachment=False)
    ]
    assert state.tabs == [TabState(type="reader", title="Paper", item_id=1, selected=True)]
    assert state.readers[0].position == ReaderPosition(
        page_index=0, page_number=1, scroll_y_percent=25.0, cfi=None
    )
    assert ZoteroCollection.from_bridge(None) is None
    assert ReaderPosition.from_bridge(None) is None

    # Non-dict JSON payload raises ZoteroBridgeError.
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _FakeHTTPResponse("[]"))
    with pytest.raises(ZoteroBridgeError, match="non-object"):
        bridge.get_window_state_raw()

    # HTTP error with JSON {"error": "..."} surfaces the detail and closes handle.
    def _http_err(*_a, **_k):
        raise urllib.error.HTTPError(
            bridge.url,
            503,
            "Unavailable",
            email.message.Message(),
            io.BytesIO(b'{"error": "window not ready"}'),
        )

    monkeypatch.setattr("urllib.request.urlopen", _http_err)
    with pytest.raises(ZoteroBridgeError, match="window not ready"):
        bridge.get_window_state_raw()
    with pytest.raises(ZoteroBridgeError, match="not reachable"):
        bridge.ping()

    # Non-HTTP scheme blocked.
    with pytest.raises(ZoteroBridgeError):
        ZoteroBridgeClient("file:///etc/passwd").ping()


# ---------------------------------------------------------------------------
# application/services/context.py (bridge, readers, resolve-pdf, CLI main)
# ---------------------------------------------------------------------------


def test_context_readers_resolve_pdf_and_cli_main(zotero, capsys):
    zotero.add("ITEM0001", title="Paper", tags=["ml"])
    zotero.add("PDF00001", item_type="attachment", parent="ITEM0001")
    zotero.add("ANN00001", item_type="annotation", parent="PDF00001")

    reader = ReaderState(
        tab_id="t1",
        is_active_tab=True,
        attachment_key="PDF00001",
        content_type="application/pdf",
        parent_key="ITEM0001",
        title="Paper",
        position=ReaderPosition(page_index=0, page_number=1),
    )
    win = WindowState(
        ok=True,
        zotero_version="7.0",
        collected_at="2026-01-01",
        selected_collection=None,
        selected_items=[],
        selected_tab_id="t1",
        selected_tab_type="reader",
        tabs=[],
        readers=[reader],
        errors={},
        raw={},
    )

    class _StubBridge:
        def ping(self) -> dict:
            return {"ok": True}

        def get_window_state(self) -> WindowState:
            return win

    class _StubBBT:
        def citation_keys(self, keys: list[str]) -> dict[str, str]:
            return dict.fromkeys(keys, "vaswani2017")

        def search_item(self, query: str) -> dict | None:
            if query == "vaswani2017":
                return {"id": "http://zotero.org/users/1/items/ITEM0001"}
            return None

    ctx = build_context(zotero_db_path=zotero.path, bridge=_StubBridge(), bbt=_StubBBT())
    assert ctx.ping() == {"ok": True}
    assert ctx.get_active_reader() == reader
    active = ctx.get_active_reader_context(include_annotations=True, include_citekeys=True)
    assert active is not None
    assert active.citekey == "vaswani2017"
    assert active.annotations and active.annotations[0].key == "ANN00001"
    assert ctx.resolve_pdf_attachment_key("PDF00001", is_attachment_key=True) == (None, "PDF00001")
    assert ctx.resolve_pdf_attachment_key("vaswani2017") == ("ITEM0001", "PDF00001")
    assert ctx.resolve_pdf_attachment_key("missing-citekey") == (None, None)

    # CLI main end-to-end on real fixture DB (both before and after subcommand).
    assert cli.main(["--db", str(zotero.path), "item", "ITEM0001"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["title"] == "Paper"

    assert cli.main(["item", "ITEM0001", "--db", str(zotero.path), "--pretty"]) == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["ok"] is True

    assert cli.main(["--db", str(zotero.path / "missing.sqlite"), "item", "ITEM0001"]) == 1
    err = json.loads(capsys.readouterr().out)
    assert err["ok"] is False


# ---------------------------------------------------------------------------
# infrastructure/transports/{cookjohn,linker}.py edge cases
# ---------------------------------------------------------------------------


def test_cookjohn_sse_unwrap_tool_error_and_redaction(monkeypatch):
    client = CookjohnClient("http://127.0.0.1:23121/mcp")
    sse_init = (
        'event: message\ndata: {"jsonrpc":"2.0","id":1,"result":{"serverInfo":{"name":"cj"}}}\n'
    )
    sse_ok = (
        'event: message\ndata: {"jsonrpc":"2.0","id":2,'
        '"result":{"content":[{"type":"text","text":"{\\"key\\":\\"ABCD1234\\"}"}]}}\n'
    )
    sse_err = (
        'event: message\ndata: {"jsonrpc":"2.0","id":3,'
        '"result":{"isError":true,"content":[{"type":"text","text":"denied"}]}}\n'
    )
    stream = iter([sse_init, sse_ok, sse_err])
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _FakeHTTPResponse(next(stream)))

    assert client.call("write_item", {"title": "Hi"}) == {"key": "ABCD1234"}
    with pytest.raises(WriteBlocked) as exc:
        client.call("write_note", {"content": "x" * 200})
    assert exc.value.code == Reason.COOKJOHN_REFUSED
    assert "200 chars" in exc.value.detail["arguments"]["content"]

    # Non-HTTP scheme refused.
    with pytest.raises(WriteBlocked) as bad_url:
        CookjohnClient("file:///etc/passwd").ping()
    assert bad_url.value.code == Reason.COOKJOHN_REFUSED


def test_linker_ping_and_post_edge_cases(monkeypatch):
    client = LinkerClient("http://127.0.0.1:23119/zotero-linker")

    # Non-HTTP scheme blocked.
    with pytest.raises(WriteBlocked) as bad_url:
        LinkerClient("file:///etc/passwd").ping()
    assert bad_url.value.code == Reason.NOT_THE_LINKER

    # Valid post returning {"ok": false, "error": "bad"}.
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda *a, **k: _FakeHTTPResponse('{"ok": false, "error": "bad"}'),
    )
    with pytest.raises(WriteBlocked) as refused:
        client.post("trash-items", {"itemKeys": ["AAAA1111"]})
    assert refused.value.code == Reason.LINKER_REFUSED

    # Non-JSON reply.
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _FakeHTTPResponse("<html>"))
    with pytest.raises(WriteBlocked) as not_json:
        client.post("trash-items", {"itemKeys": ["AAAA1111"]})
    assert not_json.value.code == Reason.NOT_THE_LINKER

    # Non-dict JSON reply.
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _FakeHTTPResponse("[]"))
    with pytest.raises(WriteBlocked) as not_obj:
        client.post("trash-items", {"itemKeys": ["AAAA1111"]})
    assert not_obj.value.code == Reason.NOT_THE_LINKER
