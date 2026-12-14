"""Hypothesis property fuzzing over parsers, normalizers, replay AST, and URI/path guards."""

from __future__ import annotations

import re
import string
import urllib.parse

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from zotero_core.application.services import replay, verbs
from zotero_core.domain.errors import WriteBlocked
from zotero_core.domain.services.identifiers import clean_doi, clean_isbn
from zotero_core.domain.services.identity import is_key
from zotero_core.domain.services.policy import normalize_title, score_tokens, surname_of
from zotero_core.infrastructure.http import papers as web
from zotero_core.infrastructure.http.urls import validate_http_url
from zotero_core.infrastructure.sqlite.connect import sqlite_readonly_uri
from zotero_core.infrastructure.sqlite.search import ZoteroSearchStore

_SAFE_TEXT = st.text(
    alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters="\x00"),
    max_size=60,
)
_REPLAYABLE_VERBS = st.sampled_from(sorted(replay._replayable_verbs()))


# ---------------------------------------------------------------------------
# 1. replay.parse_inverse & _classify
# ---------------------------------------------------------------------------


@given(
    verb=_REPLAYABLE_VERBS,
    item_key=st.text(alphabet=string.ascii_uppercase + string.digits, min_size=8, max_size=8),
    title=_SAFE_TEXT,
    flag=st.booleans(),
)
def test_parse_inverse_roundtrips_arbitrary_literal_strings_including_angle_brackets(
    verb, item_key, title, flag
):
    """Titles containing `<`, `>`, quotes, or unicode must round-trip cleanly as replayable."""
    literal = f"{verb}({item_key!r}, {{'title': {title!r}}}, force={flag!r})"
    parsed_verb, parsed_args, parsed_kwargs = replay.parse_inverse(literal)
    assert parsed_verb == verb
    assert parsed_args == [item_key, {"title": title}]
    assert parsed_kwargs == {"force": flag}
    ok, reason = replay._classify(literal)
    assert ok is True
    assert reason is None


@given(payload=st.text(max_size=120))
def test_classify_never_crashes_on_arbitrary_strings(payload):
    ok, reason = replay._classify(payload)
    assert isinstance(ok, bool)
    if not ok:
        assert isinstance(reason, str) and reason


@given(
    verb=_REPLAYABLE_VERBS,
    expr=st.sampled_from(
        [
            "__import__('os').system('id')",
            "open('/etc/passwd')",
            "1 + 2",
            "lambda: 1",
            "(x for x in [1])",
        ]
    ),
)
def test_parse_inverse_rejects_kwargs_unpacking_and_non_literals(verb, expr):
    for hostile in (
        f"{verb}('AAAA1111', **{expr})",
        f"{verb}(*{expr})",
        f"{verb}({expr})",
        f"mod.{verb}('AAAA1111')",
    ):
        with pytest.raises(ValueError):
            replay.parse_inverse(hostile)
        ok, _ = replay._classify(hostile)
        assert ok is False


# ---------------------------------------------------------------------------
# 2. Domain normalizers & fuzzy scorer
# ---------------------------------------------------------------------------


@given(raw=_SAFE_TEXT)
def test_normalizers_are_idempotent(raw):
    d1 = clean_doi(raw)
    assert clean_doi(d1) == d1
    i1 = clean_isbn(raw)
    assert clean_isbn(i1) == i1
    t1 = normalize_title(raw)
    assert normalize_title(t1) == t1


@given(
    last=_SAFE_TEXT,
    first=_SAFE_TEXT,
    suffix=st.sampled_from(["", ", Jr.", ", Sr.", ", PhD", ", III"]),
)
def test_surname_of_is_symmetric_between_db_and_query_creator_shapes(last, first, suffix):
    full_last = f"{last}{suffix}" if last else ""
    query_creator = {"creatorType": "author", "firstName": first, "lastName": full_last}
    db_creator = {"lastName": full_last, "firstName": first, "name": ""}
    assert surname_of(query_creator) == surname_of(db_creator)


@given(query=_SAFE_TEXT, candidate=_SAFE_TEXT)
def test_score_tokens_is_always_bounded_in_unit_interval(query, candidate):
    q_tokens = normalize_title(query).split()
    c_norm = normalize_title(candidate)
    score = score_tokens(q_tokens, c_norm)
    assert 0.0 <= score <= 1.0
    if q_tokens and " ".join(q_tokens) == c_norm:
        assert score == 1.0
    if not q_tokens or not c_norm:
        assert score == 0.0


@given(candidate=st.text(max_size=24))
def test_is_key_strict_8_char_uppercase_alnum(candidate):
    expected = len(candidate) == 8 and all(
        c in (string.ascii_uppercase + string.digits) for c in candidate
    )
    assert is_key(candidate) is expected


# ---------------------------------------------------------------------------
# 3. papers.py pure parsers (no uncaught ParseError/TypeError/KeyError)
# ---------------------------------------------------------------------------


@given(xml=st.text(max_size=200))
def test_parse_arxiv_atom_never_leaks_parse_or_type_errors(xml):
    try:
        paper = web.parse_arxiv_atom(xml, "2401.00001")
    except WriteBlocked:
        return
    assert paper.source == "arxiv"
    assert paper.fields.get("title")


_JSON_LEAF = st.none() | st.booleans() | st.integers(-1000, 3000) | st.text(max_size=25)
_JSON_VAL = st.recursive(
    _JSON_LEAF,
    lambda children: (
        st.lists(children, max_size=4) | st.dictionaries(st.text(max_size=15), children, max_size=4)
    ),
    max_leaves=12,
)


@given(
    date_parts=st.lists(
        st.lists(st.none() | st.integers(-50, 3000) | st.text(max_size=8), max_size=4),
        max_size=3,
    )
)
def test_csl_date_never_crashes_on_partial_or_none_date_parts(date_parts):
    res = web._csl_date({"issued": {"date-parts": date_parts}})
    assert isinstance(res, str)


@example(title="\r", date_parts=[], authors=[])
@example(title=["   "], date_parts=[], authors=[])
@given(
    title=st.none() | st.text(max_size=40) | st.lists(st.text(max_size=20), max_size=2),
    date_parts=st.lists(st.lists(st.none() | st.integers(1, 2050), max_size=3), max_size=2),
    authors=st.lists(
        st.fixed_dictionaries(
            {},
            optional={
                "given": st.text(max_size=15),
                "family": st.text(max_size=15),
                "literal": st.text(max_size=15),
            },
        ),
        max_size=3,
    ),
)
def test_from_csl_never_crashes_on_varied_shapes(title, date_parts, authors):
    csl = {
        "type": "article-journal",
        "title": title,
        "issued": {"date-parts": date_parts},
        "author": authors,
    }
    try:
        paper = web.from_csl(csl, doi="10.1234/test")
    except WriteBlocked:
        return
    assert paper.source == "doi"
    assert paper.fields["title"]


@given(html=st.text(max_size=300))
def test_parse_meta_tags_and_from_meta_tags_never_crash(html):
    tags = web.parse_meta_tags(html)
    assert "title_tag" in tags
    try:
        paper = web.from_meta_tags(tags, "https://example.org/paper/1")
    except WriteBlocked:
        return
    assert paper.fields["title"]


# ---------------------------------------------------------------------------
# 4. Path & URI sanitization
# ---------------------------------------------------------------------------


@given(
    scheme=st.sampled_from(["file", "ftp", "javascript", "data", "gopher", ""]),
    rest=st.text(alphabet=string.ascii_letters + "/._-:", min_size=1, max_size=40),
)
def test_validate_http_url_rejects_every_non_http_scheme(scheme, rest):
    url = f"{scheme}://{rest}" if scheme else f"/{rest}"
    with pytest.raises(ValueError):
        validate_http_url(url)


@given(
    scheme=st.sampled_from(["http", "https", "HTTP", "HTTPS"]),
    host=st.text(alphabet=string.ascii_lowercase + string.digits + ".-", min_size=1, max_size=20),
    path=st.text(alphabet=string.ascii_letters + "/_-.", max_size=30),
)
def test_validate_http_url_accepts_valid_http_and_https(scheme, host, path):
    url = f"{scheme}://{host}/{path}"
    assert validate_http_url(url) == url


@given(
    parts=st.lists(
        st.text(
            alphabet=string.ascii_letters + string.digits + "?#% _-.",
            min_size=1,
            max_size=12,
        ),
        min_size=1,
        max_size=4,
    ),
    immutable=st.booleans(),
)
def test_sqlite_readonly_uri_escapes_special_chars_and_roundtrips(parts, immutable):
    raw_path = "/" + "/".join(parts) + ".sqlite"
    uri = sqlite_readonly_uri(raw_path, immutable=immutable)
    assert uri.startswith("file:")
    path_part, query = uri.removeprefix("file:").split("?", 1)
    assert "?" not in path_part
    assert "#" not in path_part
    assert urllib.parse.unquote(path_part) == raw_path
    assert query == ("mode=ro&immutable=1" if immutable else "mode=ro")


@given(key=st.text(max_size=30))
def test_attachment_text_returns_none_for_every_non_key(tmp_path_factory, key):
    if is_key(key):
        return
    root = tmp_path_factory.mktemp("storage")
    store = ZoteroSearchStore(root / "zotero.sqlite", storage_dir=root)
    assert store.attachment_text(key) is None


# ---------------------------------------------------------------------------
# 5. Annotation sortIndex: format bounds & PDF top-to-bottom parity w/ linker
# ---------------------------------------------------------------------------

_SORT_INDEX_RE = re.compile(r"^\d{5}\|\d{6}\|\d{5}$")
_COORD = st.floats(min_value=-200_000, max_value=200_000, allow_nan=False, allow_infinity=False)


@given(
    page=st.integers(min_value=-1000, max_value=200_000),
    rects=st.lists(st.lists(_COORD, min_size=4, max_size=4), max_size=5),
)
def test_sort_index_always_emits_clamped_five_digit_segments(page, rects):
    idx = verbs._sort_index({"pageIndex": page, "rects": rects})
    assert _SORT_INDEX_RE.fullmatch(idx), idx


@given(
    page=st.integers(min_value=0, max_value=99_999),
    y_low=st.integers(min_value=0, max_value=99_998),
    delta=st.integers(min_value=1, max_value=500),
)
def test_sort_index_orders_higher_pdf_y_first_on_same_page(page, y_low, delta):
    """PDF y grows upward; an annotation higher on the page must sort lexicographically first."""
    y_high = min(99_999, y_low + delta)
    if y_high <= y_low:
        return
    top_idx = verbs._sort_index({"pageIndex": page, "rects": [[0, y_high - 1, 10, y_high]]})
    bot_idx = verbs._sort_index({"pageIndex": page, "rects": [[0, y_low, 10, y_low]]})
    assert top_idx < bot_idx
