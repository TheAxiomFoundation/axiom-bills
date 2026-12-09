"""A diff section says when its current-law text came from the corpus.

`hydrate-diffs` dates kept text with that time. It has to be the corpus
fetch, not the run: a local SQLite caches corpus rows, so a later run can
reuse text it never re-checked.
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from axiom_bills._common import corpus_client, diff_precompute
from axiom_bills._common.amendment_blocks import apply_op, parse_bill_amendments
from axiom_bills._common.amendments import normalize_legal_text
from axiom_bills._common.corpus_client import CorpusProvision, _iso_utc, fetch
from axiom_bills._common.diff_precompute import _op_dict, _section_payload
from axiom_bills._common.reconcile_llm import _resolve_provision

MIGRATIONS = Path(__file__).resolve().parents[3] / "db" / "migrations"


def _db(tmp_path) -> str:
    path = tmp_path / "bills.sqlite"
    conn = sqlite3.connect(path)
    conn.executescript((MIGRATIONS / "005_corpus_provisions.sql").read_text())
    conn.commit()
    conn.close()
    return str(path)


def _provision(**overrides) -> CorpusProvision:
    fields = dict(
        citation_path="us/statute/29/655", citation="", jurisdiction="us",
        doc_type="statute", heading="Standards", body="within 30 days",
        effective_date=None, source_url="https://example.gov", has_rulespec=False)
    fields.update(overrides)
    return CorpusProvision(**fields)


def test_iso_utc():
    assert _iso_utc("2026-07-02 13:58:48") == "2026-07-02T13:58:48+00:00"
    assert _iso_utc("2026-07-02T13:58:48+00:00") == "2026-07-02T13:58:48+00:00"
    assert _iso_utc(None) is None


def test_cache_hit_keeps_the_original_fetch_time(tmp_path, monkeypatch):
    db_path = _db(tmp_path)
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO corpus_provisions (citation_path, citation, jurisdiction,"
        " doc_type, heading, body, effective_date, source_url, has_rulespec,"
        " fetched_at) VALUES ('us/statute/29/655', '29 USC 655', 'us',"
        " 'statute', 'Standards', 'within 30 days', NULL, 'u', 0,"
        " '2026-07-02 13:58:48')")
    conn.commit()
    conn.close()

    def no_network(path):
        raise AssertionError("a cache hit must not contact the corpus")

    monkeypatch.setattr(corpus_client, "_fetch_supabase", no_network)
    monkeypatch.setattr(corpus_client, "_MISS_CACHE", set())

    prov = fetch("29 USC 655", db_path=db_path)

    assert prov.fetched_at == "2026-07-02T13:58:48+00:00"


def test_ancestor_cache_hit_keeps_its_own_fetch_time(tmp_path, monkeypatch):
    db_path = _db(tmp_path)
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO corpus_provisions (citation_path, citation, jurisdiction,"
        " doc_type, heading, body, effective_date, source_url, has_rulespec,"
        " fetched_at) VALUES ('us/statute/29/655', '29 USC 655', 'us',"
        " 'statute', 'Standards', 'within 30 days', NULL, 'u', 0,"
        " '2026-07-02 13:58:48')")
    conn.commit()
    conn.close()
    asked: list[str] = []

    def miss(path):
        asked.append(path)
        return None

    monkeypatch.setattr(corpus_client, "_fetch_supabase", miss)
    monkeypatch.setattr(corpus_client, "_MISS_CACHE", set())

    prov = fetch("29 USC 655(b)", db_path=db_path)

    assert asked == ["us/statute/29/655/b"]
    assert prov.is_exact_match is False
    assert prov.fetched_at == "2026-07-02T13:58:48+00:00"


def test_fetch_falls_back_only_within_the_note(tmp_path, monkeypatch):
    db_path = _db(tmp_path)
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executemany(
            "INSERT INTO corpus_provisions (citation_path, citation, jurisdiction, doc_type) "
            "VALUES (?, ?, 'us', 'statute')",
            [("us/statute/26/32", "26 USC 32 note"),
             ("us/statute/26/32/note", "26 USC 32(note)")],
        )
        conn.commit()
    asked = []

    def miss(path):
        asked.append(path)
        return None

    monkeypatch.setattr(corpus_client, "_fetch_supabase", miss)
    monkeypatch.setattr(corpus_client, "_MISS_CACHE", set())

    exact = fetch("26 USC 32(note)", db_path=db_path)
    assert exact.citation_path == "us/statute/26/32/note"
    assert exact.is_exact_match is True
    child = fetch("26 USC 32 note(b)", db_path=db_path)
    assert child.citation_path == "us/statute/26/32/note"
    assert child.is_exact_match is False
    assert fetch("26 USC 32(a)(note)", db_path=db_path) is None
    assert asked == ["us/statute/26/32/note/b", "us/statute/26/32/a/note"]


@pytest.mark.parametrize("marker", ["NOTE", "NoTe"])
def test_fetch_matches_note_marker_case_only(tmp_path, monkeypatch, marker):
    db_path = _db(tmp_path)
    root = f"us/statute/26/33/{marker}"
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executemany(
            "INSERT INTO corpus_provisions (citation_path, citation, jurisdiction, doc_type) "
            "VALUES (?, ?, 'us', 'statute')",
            [(root, "26 USC 33 note"), (f"{root}/A", "26 USC 33 note(A)")],
        )
        conn.commit()
    asked = []

    def miss(path):
        asked.append(path)
        return None

    monkeypatch.setattr(corpus_client, "_fetch_supabase", miss)
    monkeypatch.setattr(corpus_client, "_MISS_CACHE", set())

    exact = fetch("26 USC 33 note", db_path=db_path)
    upper = fetch("26 USC 33 note(A)", db_path=db_path)
    lower = fetch("26 USC 33 note(a)", db_path=db_path)

    assert exact.citation_path == root and exact.is_exact_match
    assert upper.citation_path == f"{root}/A" and upper.is_exact_match
    assert lower.citation_path == root and not lower.is_exact_match
    assert asked == ["us/statute/26/33/note/a"]


def test_returned_and_cached_fetch_times_are_the_same(tmp_path, monkeypatch):
    """One clock: the object handed back and the cache row agree, so the
    same text never gets two dates."""
    db_path = _db(tmp_path)
    monkeypatch.setattr(corpus_client, "_fetch_supabase",
                        lambda path: _provision(citation_path=path))
    monkeypatch.setattr(corpus_client, "_MISS_CACHE", set())

    live = fetch("29 USC 655", db_path=db_path)
    conn = sqlite3.connect(db_path)
    row = conn.execute("SELECT fetched_at FROM corpus_provisions").fetchone()
    conn.close()
    cached = fetch("29 USC 655", db_path=db_path)

    assert row[0] == live.fetched_at
    assert cached.fetched_at == live.fetched_at


def test_live_fetch_is_stamped_now(tmp_path, monkeypatch):
    db_path = _db(tmp_path)
    monkeypatch.setattr(corpus_client, "_fetch_supabase",
                        lambda path: _provision(citation_path=path))
    monkeypatch.setattr(corpus_client, "_MISS_CACHE", set())
    before = datetime.now(timezone.utc).replace(microsecond=0)

    prov = fetch("29 USC 655", db_path=db_path)

    assert datetime.fromisoformat(prov.fetched_at) >= before


def test_section_payload_carries_the_fetch_time():
    prov = _provision(fetched_at="2026-07-02T13:58:48+00:00")

    section = _section_payload(
        "29 USC 655", None, prov, before="a", after="a", applied=[],
        unapplied=[], block_warnings=[], block_raw="", sliced=False)

    assert section["corpus_fetched_at"] == "2026-07-02T13:58:48+00:00"


def test_op_dict_serializes_at_end():
    op = SimpleNamespace(kind="strike-insert", target="29 USC 655",
                         needle="x", payload="y", anchor="",
                         redesignate_to="", at_end=True, raw="r")

    assert _op_dict(op)["at_end"] is True
    assert _op_dict(SimpleNamespace(kind="strike"))["at_end"] is False


def test_session_law_note_amendment_never_uses_unrelated_codified_section(monkeypatch):
    bill_id = "hr1-119"
    codified_citation = "42 USC 1396u–1"
    bill_text = (
        "Section 4 of the Example Assistance Act (42 U.S.C. 1396u–1 note) "
        "is amended by striking ``eligibility'' and inserting ``coverage''."
    )
    codified_provision = _provision(
        citation_path="us/statute/42/1396u–1",
        citation=codified_citation,
        body="The eligibility requirement applies.",
    )

    def fetch(citation, *, db_path):
        return codified_provision if citation == codified_citation else None

    monkeypatch.setattr(diff_precompute, "fetch_corpus", fetch)
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript((MIGRATIONS / "004_encodings_and_citations.sql").read_text())
        conn.execute(
            """INSERT INTO bill_texts (
                id, bill_id, version_label, source_url, format, text, text_sha256
            ) VALUES ('t1', ?, 'introduced-txt', 'u', 'txt', ?, 'sha')""",
            (bill_id, bill_text),
        )
        conn.execute(
            """INSERT INTO axiom_encodings (
                id, jurisdiction, repo, kind, citation, file_path
            ) VALUES ('e1', 'us', 'rulespec-us', 'statute', ?, 'statutes/42/1396u–1.yaml')""",
            (codified_citation,),
        )
        (section,) = diff_precompute.compute_one_bill(conn, bill_id)["sections"]

    assert section["applied_ops"] == []
    assert section["has_rulespec"] is False
    assert section["current_text"] is None
    assert section["applied_text"] is None
    assert section["citation"] == "unscoped:4"
    assert section["review_target"] == f"{codified_citation} note"
    assert "review_corpus" not in section
    (op,) = section["unapplied_ops"]
    assert op["target"] == section["citation"]
    assert op["note"] == _NOTE_REVIEW_REASON


def _compute_note(monkeypatch, bill_text, fetch):
    monkeypatch.setattr(diff_precompute, "fetch_corpus", fetch)
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript((MIGRATIONS / "004_encodings_and_citations.sql").read_text())
        conn.execute(
            """INSERT INTO bill_texts (
                id, bill_id, version_label, source_url, format, text, text_sha256
            ) VALUES ('t1', 'b1', 'introduced-txt', 'u', 'txt', ?, 'sha')""",
            (bill_text,),
        )
        (section,) = diff_precompute.compute_one_bill(conn, "b1")["sections"]
    return section


_NOTE_STRIKE = (
    "Section 101 of the Example Act (26 U.S.C. 32 note(a)) "
    "is amended by striking ``old rate'' and inserting ``new rate''."
)

_NOTE_REVIEW_REASON = "note edits are review-only until note scope is grammar-proven"


def _assert_note_review(section, target):
    assert section["review_target"] == target
    assert section["scope_review"] == _NOTE_REVIEW_REASON
    assert section["current_text"] == section["applied_text"]
    assert section["applied_ops"] == section["diff"] == []
    assert section["unapplied_ops"]
    assert all(op["note"] == _NOTE_REVIEW_REASON for op in section["unapplied_ops"])


@pytest.mark.parametrize(
    "header,amendment,label,body",
    [
        (
            "Section 101 of the Example Act (26 U.S.C. 32 note)",
            " by adding at the end of subsection (a) the following: ``New sentence.''",
            "a",
            "(a) First sentence.\n\n(b) Sibling sentence.",
        ),
        (
            "Section 101 of the Example Act (26 U.S.C. 32 note) "
            "(relating to the special credit) (a b)",
            " by striking ``old rate'' and inserting ``new rate''.",
            "a",
            "The old rate applies.",
        ),
        (
            "Section 101 of the Example Act (26 U.S.C. 32 note)",
            "--\n    (1) in subsection (i), by striking ``old rate'' and inserting ``new rate''.",
            "i",
            "(h) Other provision.\n\n(1) Other issue.\n\n(A) Special case.\n\n"
            "(i) The old rate applies.\n\n(i) Another provision.",
        ),
        (
            "Section 101 of the Example Act (26 U.S.C. 32 note)",
            "--\n    (1) in subsection (a), by striking ``old rate'' and inserting ``new rate''.",
            "a",
            "(a) Actual provision.\n\n(b) The notice states ``The example follows.\n\n"
            "(a) The old rate applies.\n\n(c) The notice continues.''",
        ),
    ],
    ids=["add-end-subsection", "trailing-after-editorial", "repeated-label", "quoted-label"],
)
def test_review_note_edits_do_not_change_corpus_text(monkeypatch, header, amendment, label, body):
    root = _provision(citation="26 USC 32 note", citation_path="us/statute/26/32/note", body=body)
    child = _provision(
        citation=f"26 USC 32 note({label})",
        citation_path=f"us/statute/26/32/note/{label}",
        body="The old rate applies.",
    )
    rows = {root.citation: root, child.citation: child}
    section = _compute_note(
        monkeypatch, f"{header} is amended{amendment}", lambda citation, **_: rows.get(citation),
    )

    assert section["citation"] == "26 USC 32"
    assert section["current_text"] is None
    _assert_note_review(section, root.citation)
    assert section["review_corpus"]["current_text"] == normalize_legal_text(body)
    assert section["review_corpus"]["matched_corpus_path"] == root.citation_path


@given(
    amount=st.integers(min_value=1, max_value=999),
    marker=st.sampled_from([" note", " NOTE", " (note)", ", note"]),
    qualifiers=st.lists(
        st.sampled_from(["(a)", "(1)", "(a b)", "(relating to the rate)", "()"]), max_size=3,
    ),
    route=st.sampled_from(["root", "prefixed", "child", "nested"]),
    layout=st.sampled_from(["own-label", "sibling", "duplicate", "repeated-label", "quoted"]),
    has_root=st.booleans(),
    has_child=st.booleans(),
    verb=st.sampled_from(["strike", "strike-insert", "add-end", "insert-after", "amend-to-read", "repeal", "redesignate"]),
)
def test_generated_note_amendments_are_review_only(
    amount, marker, qualifiers, route, layout, has_root, has_child, verb,
):
    needle = f"${amount}"
    row = f"The old rate is {needle}."
    corpus = {
        "own-label": f"(a) {row}\n\n(b) Another provision.",
        "sibling": f"(a) Another provision.\n\n(b) {row}",
        "duplicate": f"(a) {row}\n\n(b) {row}",
        "repeated-label": f"(b) A special case follows.\n\n(a) {row}\n\n(a) Actual provision.",
        "quoted": f"(a) Actual provision.\n\n(b) The public notice states ``Example.\n\n(a) {row}''",
    }[layout]
    citation = f"26 U.S.C. 32{marker}"
    qualifier_text = " ".join(qualifiers)
    section = "Section 101 of the Example Act"
    if route == "prefixed":
        section = f"Subsection (a) of {section}"
    if route == "child":
        citation += "(a)"
    header = f"{section} ({citation}) {qualifier_text} is amended"
    action = {
        "strike": f"by striking ``{needle}''.",
        "strike-insert": f"by striking ``{needle}'' and inserting ``${amount + 1}''.",
        "add-end": "by adding at the end of subsection (a) the following: ``New sentence.''",
        "insert-after": f"by inserting `` revised'' after ``{needle}''.",
        "amend-to-read": "by amending subsection (a) to read as follows: ``New sentence.''",
        "repeal": "by striking subsection (a).",
        "redesignate": "by redesignating subsection (a) as subsection (c).",
    }[verb]
    if route == "nested":
        bill = f"{header}--\n    (1) in subsection (a), {action}"
    else:
        bill = f"{header} {action}"
    (block,) = parse_bill_amendments(bill)
    assert block.operations

    note_root = "26 USC 32 note"
    note_path = "us/statute/26/32/note"
    root = _provision(citation=note_root, citation_path=note_path, body=corpus) if has_root else None
    child = _provision(citation=note_root + "(a)", citation_path=note_path + "/a", body=row) if has_child else None
    resolved = []

    def fetch_note(citation, **_):
        resolved.append(citation)
        if citation == block.target:
            return None
        if citation == note_root + "(a)" and child:
            return child
        return root

    for op in block.operations:
        assert apply_op(op, corpus, block.target, resolve_scope=lambda _: row) == (
            corpus, False, _NOTE_REVIEW_REASON,
        )

    with pytest.MonkeyPatch.context() as patch:
        result = _compute_note(patch, bill, fetch_note)

    expected = child if child and block.review_target == child.citation else root
    assert result["citation"] == block.target
    assert result["current_text"] is None
    _assert_note_review(result, block.review_target)
    if expected is None:
        assert "review_corpus" not in result
    else:
        assert result["review_corpus"]["current_text"] == normalize_legal_text(expected.body)
        assert result["review_corpus"]["matched_corpus_path"] == expected.citation_path
    assert result["sliced_subsection"] is False
    assert [(op["target"], op["kind"], op["raw"]) for op in result["unapplied_ops"]] == [
        (op.target, op.kind, op.raw) for op in block.operations
    ]
    assert resolved == [block.target, block.review_target]


def _compute_note_strike(monkeypatch, provision):
    return _compute_note(
        monkeypatch, _NOTE_STRIKE,
        lambda citation, **_: provision if citation == "26 USC 32 note(a)" else None,
    )


@pytest.mark.parametrize("marker", ["note", "NOTE", "NoTe"])
def test_exact_note_block_records_verified_corpus_facts(monkeypatch, marker):
    path = f"us/statute/26/32/{marker}/a"
    provision = _provision(
        citation_path=path, citation="26 USC 32 note(a)", body="The old rate applies.",
    )
    section = _compute_note_strike(monkeypatch, provision)

    assert section["citation"] == "unscoped:101"
    assert section["current_text"] is None
    _assert_note_review(section, provision.citation)
    review = section["review_corpus"]
    assert review["current_text"] == provision.body
    assert review["exact_corpus_match"] is True
    assert review["matched_corpus_path"] == path
    assert section["sliced_subsection"] is False
    assert review["corpus_fetched_at"] == provision.fetched_at
    (op,) = section["unapplied_ops"]
    assert op["scope_source"] == ""
    assert op["scope_path"] is None


@pytest.mark.parametrize("body", [None, ""], ids=["absent", "empty"])
def test_note_review_keeps_corpus_facts_even_if_the_row_has_no_text(monkeypatch, body):
    provision = _provision(
        citation_path="us/statute/26/32/note/a", citation="26 USC 32 note(a)", body=body,
        fetched_at="2026-12-01T00:00:00+00:00",
    )
    section = _compute_note_strike(monkeypatch, provision)

    _assert_note_review(section, provision.citation)
    review = section["review_corpus"]
    assert review["exact_corpus_match"]
    assert review["matched_corpus_path"] == provision.citation_path
    assert review["corpus_fetched_at"] == provision.fetched_at
    assert review["current_text"] == body


@pytest.mark.parametrize("wrong_path", [
    "us/statute/26/32",
    "us/statute/26/32/note/2",
    "us/statute/26/32/note/A",
    "us/session-law/unknown",
])
def test_wrong_exact_returned_note_path_cannot_authorize_block_edit(monkeypatch, wrong_path):
    provision = _provision(
        citation_path=wrong_path, citation="26 USC 32 note(a)", body="The old rate applies.",
    )
    section = _compute_note_strike(monkeypatch, provision)

    _assert_note_review(section, provision.citation)
    assert "review_corpus" not in section
    assert section["parse_warnings"]
    assert section["current_text"] is None


@pytest.mark.parametrize("path,claimed_exact", [
    ("us/statute/26/32/note", True),
    ("us/statute/26/32/note/a", False),
])
def test_exact_note_edit_requires_compatible_path_and_exact_flag(monkeypatch, path, claimed_exact):
    provision = _provision(
        citation_path=path, citation="26 USC 32 note(a)", body="The old rate applies.",
        is_exact_match=claimed_exact,
    )
    section = _compute_note_strike(monkeypatch, provision)

    _assert_note_review(section, provision.citation)
    review = section["review_corpus"]
    assert review["exact_corpus_match"] is False
    assert section["parse_warnings"]
    assert review["current_text"] == "The old rate applies."
    assert review["matched_corpus_path"] == path
    assert section["sliced_subsection"] is False


def test_child_text_in_wrong_sibling(monkeypatch):
    parent = _provision(
        citation_path="us/statute/26/32/note", citation="26 USC 32 note",
        body="(a) Another provision.\n\n(b) The old rate applies.",
        fetched_at="2026-12-01T00:00:00+00:00",
    )
    child = _provision(
        citation_path="us/statute/26/32/note/a", citation="26 USC 32 note(a)",
        body="The old rate applies.", fetched_at="2026-12-08T00:00:00+00:00",
    )
    bill = (
        "Section 101 of the Example Act (26 U.S.C. 32 note) is amended--\n"
        "    (1) in subsection (a), by striking ``old rate'' and inserting ``new rate''."
    )
    rows = {parent.citation: parent, child.citation: child}

    section = _compute_note(monkeypatch, bill, lambda target, **_: rows.get(target))

    _assert_note_review(section, parent.citation)
    assert section["review_corpus"]["current_text"] == parent.body
    assert section["review_corpus"]["corpus_fetched_at"] == parent.fetched_at
    (op,) = section["unapplied_ops"]
    assert (section["citation"], op["target"]) == ("26 USC 32", "26 USC 32(a)")
    assert op["scope_path"] is None
    assert section["parse_warnings"]


@pytest.mark.parametrize(
    "fetch_stamp",
    ("datetime('now')", "'2026-07-02T13:58:48+00:00'", "'2026-07-02T13:58:48Z'"),
    ids=("sqlite-loader", "iso-offset", "iso-z"),
)
@given(
    title=st.integers(min_value=1, max_value=54),
    section=st.sampled_from(("32", "168a", "300hh-14", "1396u–1")),
    labels=st.lists(st.sampled_from(("a", "1", "A", "ii")), max_size=3),
    note_parent=st.sampled_from(("", "(b)")),
)
@example(title=26, section="32", labels=["a"], note_parent="")
@settings(deadline=None)
def test_reconciliation_recovers_old_loader_codified_body(
    fetch_stamp, title, section, labels, note_parent,
):
    citation = f"{title} USC {section}" + "".join(f"({label})" for label in labels)
    path = "/".join(("us", "statute", str(title), section, *labels))
    note = f"{citation}{note_parent}(note)"
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript((MIGRATIONS / "005_corpus_provisions.sql").read_text())
        # 178dd8a's fetch() wrote SQLite's datetime('now') here when it
        # found a codified parent for the requested note citation.
        conn.execute(
            f"""
            INSERT OR REPLACE INTO corpus_provisions
            (citation_path, citation, jurisdiction, doc_type, heading,
             body, effective_date, source_url, has_rulespec, fetched_at)
            VALUES (?, ?, 'us', 'statute', 'Codified provision',
                    'Codified subsection body', NULL, NULL, 0, {fetch_stamp})
            """,
            (path, note),
        )
        for query in (citation, f"{citation}(2)", path):
            result = _resolve_provision(conn, query)
            assert result.startswith(f"{citation} — ")
            assert "Codified subsection body" in result
        assert _resolve_provision(conn, note).startswith("No provision matching")

        note_path = f"{path}{'/b' if note_parent else ''}/note"
        conn.execute(
            """
            INSERT INTO corpus_provisions
            (citation_path, citation, jurisdiction, doc_type, body, fetched_at)
            VALUES (?, ?, 'us', 'statute', 'Session law body',
                    '2026-07-02T13:58:48+00:00')
            """,
            (note_path, note),
        )
        assert "Session law body" in _resolve_provision(conn, note)
        assert "Session law body" in _resolve_provision(conn, note_path)
