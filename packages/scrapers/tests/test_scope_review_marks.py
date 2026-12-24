"""Instructions whose target is in doubt are marked, never applied (#120).

The bills are made up. `_unmarked` is the parse without the marking step, which
is main's parse from before it: a mark may only add a reason to an op.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, replace

import pytest

from axiom_bills._common import amendment_blocks, diff_precompute, supabase_sync, variants_llm
from axiom_bills._common.amendment_blocks import (
    CONTEXT_REVIEW, LABEL_REVIEW, NOTE_REVIEW, parse_bill_amendments,
)
from axiom_bills._common.corpus_client import CorpusProvision
from axiom_bills._common.section_preservation import preserve_stored_sections
from axiom_bills._common.variants import (
    REVIEW_NOTE_PREFIX, SUPERSEDED_MARKER, compute_for_bill,
)

from .test_hydrate_llm_proposals import _remote
from .test_hydrate_reconciliations import _patch_remote
from .test_variants import _variant, conn  # noqa: F401

EDIT = " is amended by striking ``$600'' and inserting ``$750''.\n"
IRC = " of the Internal Revenue Code of 1986"


def _unmarked(text: str, monkeypatch) -> list:
    with monkeypatch.context() as patched:
        patched.setattr(amendment_blocks, "_mark_for_review", lambda *_: None)
        return parse_bill_amendments(text)


def _reasons(text: str) -> list[str]:
    return [op.scope_review for b in parse_bill_amendments(text) for op in b.operations]


@pytest.mark.parametrize(("header", "reason"), [
    ("Section 5 of the Foo Act (26 U.S.C. 32 note)", NOTE_REVIEW),
    ("Section 5 of the Foo Act (26 U.S.C. 32(a) note)", NOTE_REVIEW),
    ("Section 5 of the Foo Act (42 U.S.C. 300j-12 note)", NOTE_REVIEW),
    ("Section 5 of the Foo Act (26 U.S.C. 32(Note))", NOTE_REVIEW),
    ("Section 5 of the Foo Act (26 U.S.C. 32\n        note; 110 Stat. 5)", NOTE_REVIEW),
    ("Section 5 of the Foo Act (10 U.S.C. note prec. 101)", NOTE_REVIEW),
    (f"Section 32(note){IRC}", NOTE_REVIEW),
    ("Section 5 of the Foo Act (set out as a note under section 32 of title 26,"
     " United States Code)", NOTE_REVIEW),
    ("Paragraph (1) of section 5 of the Foo Act (26 U.S.C. 32 note)", NOTE_REVIEW),
    ("Section 32 of the Foo Act (codified as a note at section 1 of title 26,"
     " United States Code)", NOTE_REVIEW),
    ("Section 32 of the Foo Act (set out as a note under subchapter A of chapter 1"
     " of title 26, United States Code)", NOTE_REVIEW),
    ("Section 32 of title 26, United States Code, note,", NOTE_REVIEW),
    *((f"Section 5 of the Foo Act (set out as a note {where} title 26, United States Code)",
       NOTE_REVIEW) for where in ("after section 32 of", "on section 32 of",
       "beneath section 32 of", "preceding the table of sections for chapter 1 of",
       "under the heading of", "under Appendix A of")),
    *((f"Section 32(a) of title 26, United States Code{note}", NOTE_REVIEW) for note in (
        " (statutory note),", " (as a note),", ", in the note,", "--note")),
    ("Section 5 of the Foo Act (26 U.S.C. 32, note)", NOTE_REVIEW),
    ("Section 5 of the Foo Act (26 U.S.C. 32 et seq. note)", NOTE_REVIEW),
    (f"Section 32, note,{IRC}", NOTE_REVIEW),
    # Main reads its target from inside this description, so the note counts.
    ("Section 32 (as amended by section 3 of the Foo Act (26 U.S.C. 24 note))", NOTE_REVIEW),
    (f"Section 32(a)){IRC}", LABEL_REVIEW),
    (f"Section 32 a){IRC}", LABEL_REVIEW),
    (f"Section 32[a]{IRC}", LABEL_REVIEW),
    (f"Section 32(){IRC}", LABEL_REVIEW),
    (f"Section 32( ){IRC}", LABEL_REVIEW),
    (f"Section 32(a{IRC} (26 U.S.C. 32)", LABEL_REVIEW),
    (f"Section 32(a b){IRC}", LABEL_REVIEW),
    (f"Section 32(a)(1, 2){IRC}", LABEL_REVIEW),
    (f"Section 32(a and b){IRC}", LABEL_REVIEW),
    ("Section 5 of the Foo Act (26 U.S.C. 32(a b))", LABEL_REVIEW),
    (f"Section 32{IRC}", ""),
    (f"Section 32(a)(1)(A){IRC}", ""),
    (f"Section 32(c)(3)(D)(iii){IRC} (26 U.S.C. 32(c)(3)(D)(iii))", ""),
    (f"Section 32(a) (relating to notes and bonds){IRC}", ""),
    (f"Section 32(a) (relating to notes under section 103){IRC}", ""),
    (f"Section 32(a) (relating to promissory notes under section 432(m)(1)(D)){IRC}", ""),
    (f"Section 32(a){IRC} (as amended by section 3 of the Foo Act (Public Law 117-2;"
     " 26 U.S.C. 24 note))", ""),
    ("Section 27(a)(2) of the Foo Act (7 U.S.C. 2036(a)(2)))", ""),
    (f"(Section 32(a){IRC})", ""),
    ("Section 5 of the Treasury Note Act (26 U.S.C. 32)", ""),
    (f"Section 32 (as amended by this Act){IRC}", ""),
    ("Section 5 of the Foo Act (26 U.S.C. 32 et seq.)", ""),
    ("Subsection (a) of section 32 of title 26, United States Code,", ""),
])
def test_a_header_is_marked_and_nothing_else_changes(header, reason, monkeypatch):
    marked, plain = parse_bill_amendments(header + EDIT), _unmarked(header + EDIT, monkeypatch)
    assert [op.scope_review for b in marked for op in b.operations] == [reason]
    for block in marked:
        block.operations = [replace(op, scope_review="") for op in block.operations]
    assert [asdict(b) for b in marked] == [asdict(b) for b in plain]


def test_only_a_title_from_context_after_a_note_is_marked():
    note = "Section 5 of the Foo Act (26 U.S.C. 32 note)" + EDIT
    chained, context = "Section 24 of such title" + EDIT, "Section 24" + EDIT
    direct = "Section 24 of title 26, United States Code," + EDIT
    top = "Amendment of 1986 Code.\n"
    assert _reasons(top + context + note + context + direct) == \
        ["", NOTE_REVIEW, CONTEXT_REVIEW, ""]
    assert _reasons(note + chained) == [NOTE_REVIEW, CONTEXT_REVIEW]
    # Prefixed headers are read first, so this title comes from a later note.
    prefixed = "Subsection (a) of section 5 of the Foo Act (26 U.S.C. 32 note)" + EDIT
    assert _reasons(chained + prefixed) == [NOTE_REVIEW, CONTEXT_REVIEW]
    # The bill's own clause doesn't, so only what follows the note is in doubt.
    assert _reasons(top + context + prefixed) == [NOTE_REVIEW, ""]
    # A header with its own title settles "such title" again.
    assert _reasons(note + direct + chained + chained) == [NOTE_REVIEW, "", "", ""]
    # Prefixed, but the header before it in the bill takes its title from a note.
    assert _reasons("Subsection (a) of section 32 of title 26, United States Code," + EDIT
                    + "Apart from the header.\n" * 15 + note + chained + "Subsection (b) of section 25 of such title" + EDIT) \
        == ["", CONTEXT_REVIEW, NOTE_REVIEW, CONTEXT_REVIEW]
    for unread in ("(42 U.S.C. 1395 note) is repealed.\n",
                   "(42 U.S.C. 1395 note; Public Law 108-173) is repealed.\n",
                   "(42 U.S.C. 1395 note) is further amended by striking ``x''.\n"):
        unread = "Section 101 of the Foo Act " + unread
        assert _reasons(direct + unread + chained) == ["", CONTEXT_REVIEW]
    described = "Section 32(b) (relating to notes under section 103) of title 26, " \
        "United States Code," + EDIT
    assert _reasons(top + described + context + chained) == ["", "", ""]


@pytest.mark.parametrize(("level", "heading"), [
    ("title", "TITLE VIII--OTHER"), ("subtitle", "Subtitle B--Other"),
    ("subtitle", "TITLE VIII--OTHER"), ("section", "SEC. 9. OTHER."), ("Act", None),
])
def test_the_bills_own_clause_settles_the_headers_under_it(level, heading):
    note = "Section 5 of the Foo Act (7 U.S.C. 8351 note; Public Law 115-334)" + EDIT
    clause = (
        f"TITLE VII--FINANCE\nSEC. 7. REFERENCES.\nExcept as otherwise expressly provided,"
        f" whenever in this {level}, an amendment or repeal is expressed in terms of an"
        " amendment to, or repeal of, a section or other provision, the reference shall be\n"
        "considered to be made to a section or other provision of the Internal Revenue Code"
        " of 1986.\n")
    tax = "Section 24(h)" + EDIT
    assert _reasons(note + tax + clause + tax + note + tax) == \
        [NOTE_REVIEW, CONTEXT_REVIEW, "", NOTE_REVIEW, ""]
    # The clause speaks for the Code, not for a header that names something else.
    assert _reasons(note + clause + "Section 11026 of Public Law 115-97" + EDIT) == \
        [NOTE_REVIEW, CONTEXT_REVIEW]
    if heading:
        assert _reasons(note + clause + tax + heading + "\n" + tax) == \
            [NOTE_REVIEW, "", CONTEXT_REVIEW]


NOTED = "Section 5 of the Foo Act (26 U.S.C. 32(a) note)" + EDIT
PLAIN = f"Section 32(a){IRC}" + EDIT


@pytest.fixture
def store(conn, monkeypatch):  # noqa: F811
    """Store a bill's diffs as precompute-diffs does, then compute variants."""
    monkeypatch.setattr(diff_precompute, "fetch_corpus", lambda citation, **_: CorpusProvision(
        citation_path="us/statute/26/32/a", citation=citation, jurisdiction="us",
        doc_type="statute", heading="Credit", body="The credit is $600.",
        effective_date=None, source_url=None, has_rulespec=True))

    def run(text: str) -> dict:
        payload = diff_precompute.compute_one_bill(
            conn, "b1", stored_text={"text": text, "text_sha256": "sha"})
        conn.execute("UPDATE bills SET diffs = ? WHERE id = 'b1'", (json.dumps(payload),))
        compute_for_bill(conn, "b1")
        return payload
    return run


def test_a_marked_op_stays_listed_but_changes_nothing(store, monkeypatch):
    section = store(NOTED)["sections"][0]
    with monkeypatch.context() as patched:
        patched.setattr(amendment_blocks, "_mark_for_review", lambda *_: None)
        main = store(NOTED)["sections"][0]
    assert (len(main["applied_ops"]), len(section["applied_ops"])) == (1, 0)
    [op] = section["unapplied_ops"]
    assert op.pop("scope_review") == op.pop("note") == NOTE_REVIEW
    del main["applied_ops"][0]["scope_source"], op["scope_source"]
    assert op == main["applied_ops"][0]
    assert section["applied_text"] == section["current_text"] and section["diff"] == []
    for field in ("citation", "encoding", "encoding_backlog", "current_text", "citation_path"):
        assert section[field] == main[field], field


@pytest.mark.parametrize("text", [NOTED, NOTED + PLAIN, PLAIN + NOTED])
def test_one_marked_op_holds_the_whole_file(conn, store, text):  # noqa: F811
    store(PLAIN)
    assert _variant(conn)["patched_yaml"]
    store(text)
    row = _variant(conn)
    assert row["note"] == f"{REVIEW_NOTE_PREFIX} {NOTE_REVIEW}."
    assert (row["tier"], row["patched_yaml"], row["proposed_by"], row["patched_rule_names"]) == \
        ("structural", None, None, "[]")
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(variants_llm, "propose_via_anthropic", lambda **_: pytest.fail("asked"))
        counts = variants_llm.propose_for_bill(conn, "b1", retry_rejected=True)
    assert counts["skipped"] == 1


def test_an_earlier_draft_is_withdrawn_without_a_superseded_stamp(
        conn, store, tmp_path, monkeypatch):  # noqa: F811
    # The unmarked op never applied, so only the mark tells the two apart.
    text = NOTED.replace("$600", "$601")
    with monkeypatch.context() as patched:
        patched.setattr(amendment_blocks, "_mark_for_review", lambda *_: None)
        store(text)
    before = _variant(conn)["source_ops_fingerprint"]
    conn.execute("UPDATE rule_variants SET patched_yaml = 'draft', proposed_by = 'llm'")
    store(text)
    row = _variant(conn)
    assert row["patched_yaml"] is None and SUPERSEDED_MARKER not in row["note"]

    # A fresh CI database meets the draft in Supabase.
    path = str(tmp_path / "ci.sqlite")
    conn.execute("VACUUM INTO ?", (path,))
    for fingerprint in (before, row["source_ops_fingerprint"]):
        _patch_remote(monkeypatch, _remote(fingerprint))
        assert supabase_sync.hydrate_llm_proposals(path)["hydrated"] == 0
    with sqlite3.connect(path) as ci:
        assert ci.execute("SELECT note, patched_yaml FROM rule_variants").fetchone() == \
            (row["note"], None)


@pytest.mark.parametrize("served", [True, False])
def test_a_stored_diff_that_applied_the_op_does_not_come_back(store, monkeypatch, served):
    with monkeypatch.context() as patched:
        patched.setattr(amendment_blocks, "_mark_for_review", lambda *_: None)
        stored = store(NOTED)
    if served:  # a stored diff made after the marks is kept whole
        stored = store(NOTED)
    monkeypatch.setattr(diff_precompute, "fetch_corpus", lambda *_, **__: None)
    fresh = store(NOTED)
    [op] = fresh["sections"][0]["unapplied_ops"]
    assert op["note"] == NOTE_REVIEW
    merged, kept = preserve_stored_sections(fresh, stored)
    section = merged["sections"][0]
    assert (kept, section["applied_ops"], section["diff"]) == (1, [], [])
    assert section["unapplied_ops"][0]["note"] == NOTE_REVIEW
    assert section.get("corpus_diff_dropped", False) is not served
