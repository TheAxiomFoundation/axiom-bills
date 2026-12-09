"""Regression tests for the round-3 review of the exact-scope PR (#119).

Each test reproduces a review finding with synthetic text. The parser is
main's and three gates mark operations for review (see amendment_blocks.py,
"Scope gates over main's parse"). Payloads written by main's
``compute_one_bill`` are frozen in the web fixture so the web tests and
the stored-payload checks here read main's real output; when the
reviewed main commit is available, a test recomputes them and compares.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from axiom_bills._common import (
    amendment_blocks,
    corpus_client,
    diff_precompute,
    variants,
)
from axiom_bills._common.amendment_blocks import (
    MALFORMED_SUBDIVISION,
    TITLE_CONTEXT_AFTER_NOTE,
    parse_bill_amendments,
)
from axiom_bills._common.citation_scope import (
    NOTE_EDIT_REVIEW_REASON,
    is_session_law_note,
)
from axiom_bills._common.section_preservation import verify_stored_section_scope

from .main_reference import (
    ROOT,
    add_bill_text,
    add_encoding,
    compute_payload,
    load_main_common,
    schema_db,
    unload,
)

HERE = SimpleNamespace(
    amendment_blocks=amendment_blocks,
    corpus_client=corpus_client,
    diff_precompute=diff_precompute,
    variants=variants,
)
FIXTURE = (
    ROOT
    / "packages"
    / "web"
    / "src"
    / "lib"
    / "__fixtures__"
    / "main-era-payloads.json"
)
IRC_CONTEXT = (
    "SEC. 1. AMENDMENT OF 1986 CODE.\n"
    "Except as otherwise provided, references are to the Internal Revenue Code of 1986.\n"
)
BASELINE_YAML = "rules:\n  - name: credit\n    formula: 1\n"

# Bills and corpora whose main-era payloads the web and stored-scope tests use.
SCENARIOS = {
    # review-r3 finding 1: a bare header before a prefixed one, both Code.
    "code_order": {
        "text": (
            "SEC. 2. FIRST.\nSection 32(a) of the Internal Revenue Code of 1986 is amended by "
            'striking "X" and inserting "Y".\nSEC. 3. SECOND.\nSubsection (b) of section 32 of '
            'the Internal Revenue Code of 1986 is amended by striking "P" and inserting "Q".\n'
        ),
        "corpus": {
            "us/statute/26/32": "(a) Rate X applies.\n(b) Limit P applies.",
            "us/statute/26/32/a": "(a) Rate X applies.",
            "us/statute/26/32/b": "(b) Limit P applies.",
        },
        "encodings": ["26 USC 32"],
    },
    # review-r3 finding 5: a cited section the corpus does not have.
    "not_in_corpus": {
        "text": (
            "SEC. 2. A.\nSection 9001 of the Internal Revenue Code of 1986 is amended by "
            'striking "$1" and inserting "$2".\n'
        ),
        "corpus": {},
        "encodings": [],
    },
    "not_in_corpus_encoded": {
        "text": (
            "SEC. 2. A.\nSection 9001 of the Internal Revenue Code of 1986 is amended by "
            'striking "$1" and inserting "$2".\n'
        ),
        "corpus": {},
        "encodings": ["26 USC 9001"],
    },
    # review-r3 finding 3 (C1): "such Code" after a note amendment.
    "context_after_note": {
        "text": (
            "SEC. 2. CREDIT.\nSection 24 of the Internal Revenue Code of 1986 is amended by "
            'striking "$1,000" and inserting "$2,000".\nSEC. 3. NOTE.\nSection 101 of Public '
            'Law 110-1 (26 U.S.C. 32 note) is amended by striking "$600" and inserting "$750".\n'
            "(c) Coordination with title 38, United States Code.--\nSection 33 of such Code is "
            'amended by striking "$5" and inserting "$6".\n'
        ),
        "corpus": {
            "us/statute/26/24": "The credit is $1,000.",
            "us/statute/26/32": "The amount is $600.",
            "us/statute/26/33": "The fee is $5.",
            "us/statute/38/33": "The fee is $5.",
        },
        "encodings": ["26 USC 33"],
    },
    # review-r3 finding 4: a note citation that does not lead its parenthetical.
    "misdirected_note": {
        "text": (
            IRC_CONTEXT
            + "SEC. 2. CREDIT.\nSection 101 of Public Law 110-1 (123 Stat. 45; "
            '26 U.S.C. 32 note) is amended by striking "$600" and inserting "$750".\n'
        ),
        "corpus": {"us/statute/26/101": "The amount is $600."},
        "encodings": [],
    },
}


def scenario_db(name: str):
    scenario = SCENARIOS[name]
    db = schema_db()
    add_bill_text(db, scenario["text"])
    for index, citation in enumerate(scenario["encodings"]):
        title, _, section = citation.split(" ", 2)
        add_encoding(db, index, citation, f"statutes/{title}/{section}.yaml")
    return db


def _bill_text(name):
    return lambda sha: SCENARIOS[name]["text"]


@pytest.fixture(scope="module")
def main(tmp_path_factory):
    namespace = load_main_common(tmp_path_factory.mktemp("main-package"))
    if namespace is None:
        pytest.skip("requires the reviewed main commit locally")
    yield namespace
    unload(namespace)


@pytest.fixture(scope="module")
def main_era():
    return json.loads(FIXTURE.read_text())


@pytest.fixture
def rulespec(tmp_path, monkeypatch):
    path = tmp_path / "rulespec-us" / "statutes" / "26" / "32.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(BASELINE_YAML)
    monkeypatch.setenv("RULESPEC_US_ROOT", str(tmp_path / "rulespec-us"))
    return tmp_path / "rulespec-us"


# ── The web fixture is main's real output ─────────────────────────────


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_main_era_fixture_is_main_compute_output(main, main_era, monkeypatch, name):
    db = scenario_db(name)
    payload = compute_payload(main, db, SCENARIOS[name]["corpus"], monkeypatch)
    assert main_era[name] == {"text": SCENARIOS[name]["text"], "payload": payload}


# ── Finding 1: unchanged Code bills keep main's order and fingerprint ──

# Main's v2 fingerprint for statutes/26/32.yaml in the code_order scenario.
MAIN_CODE_ORDER_FINGERPRINT = (
    "v2:97b1a25429e64121ca8b6cc4d2c47c90698b1ff6c00b046b9a8d0a246f33024a"
)


def test_code_bill_keeps_main_block_order():
    blocks = parse_bill_amendments(SCENARIOS["code_order"]["text"])
    assert [block.target for block in blocks] == ["26 USC 32(b)", "26 USC 32(a)"]


def test_bare_header_near_a_prefixed_one_keeps_main_suppression():
    text = (
        "Subsection (b) of section 32 of the Internal Revenue Code of 1986 is amended by "
        'striking "P" and inserting "Q".\nSection 32(a) of the Internal Revenue Code of 1986 '
        'is amended by striking "X" and inserting "Y".\n'
    )
    # Main drops a bare header within 300 characters of a prefixed one.
    assert [block.target for block in parse_bill_amendments(text)] == ["26 USC 32(b)"]


def test_unchanged_code_bill_keeps_main_fingerprint(rulespec, monkeypatch):
    db = scenario_db("code_order")
    payload = compute_payload(HERE, db, SCENARIOS["code_order"]["corpus"], monkeypatch)
    assert [section["citation"] for section in payload["sections"]] == [
        "26 USC 32(b)",
        "26 USC 32(a)",
    ]
    variants.compute_for_bill(db, "b1")
    (fingerprint,) = db.execute(
        "SELECT source_ops_fingerprint FROM rule_variants"
    ).fetchone()
    assert fingerprint == MAIN_CODE_ORDER_FINGERPRINT


def test_main_fingerprint_constant_is_main_output(main, rulespec, monkeypatch):
    db = scenario_db("code_order")
    compute_payload(main, db, SCENARIOS["code_order"]["corpus"], monkeypatch)
    main.variants.compute_for_bill(db, "b1")
    (fingerprint,) = db.execute(
        "SELECT source_ops_fingerprint FROM rule_variants"
    ).fetchone()
    assert fingerprint == MAIN_CODE_ORDER_FINGERPRINT


def test_main_era_llm_draft_is_not_superseded_by_a_parser_change(
    main, rulespec, monkeypatch
):
    """Main computes diffs and variants and an LLM draft lands; this branch recomputes."""
    db = scenario_db("code_order")
    corpus = SCENARIOS["code_order"]["corpus"]
    compute_payload(main, db, corpus, monkeypatch)
    main.variants.compute_for_bill(db, "b1")
    db.execute(
        "UPDATE rule_variants SET proposed_by='llm', proposed_model='synthetic-model', "
        "patched_yaml='rules: []\n', note=NULL"
    )
    before = dict(db.execute("SELECT * FROM rule_variants").fetchone())

    compute_payload(HERE, db, corpus, monkeypatch)
    counts = variants.compute_for_bill(db, "b1")

    after = dict(db.execute("SELECT * FROM rule_variants").fetchone())
    assert counts["unchanged"] == 1
    assert after["proposed_by"] == "llm"
    assert after["note"] is None
    assert after["source_ops_fingerprint"] == before["source_ops_fingerprint"]


# ── Finding 2: labels of three or more letters keep main's target ─────


@pytest.mark.parametrize(
    ("text", "target"),
    [
        (
            "Section 1395x(aaa)(2) of title 42, United States Code,",
            "42 USC 1395x(aaa)(2)",
        ),
        (
            "Section 1395x(bbb)(2) of title 42, United States Code,",
            "42 USC 1395x(bbb)(2)",
        ),
        ("Section 1395x(lll) of title 42, United States Code,", "42 USC 1395x(lll)"),
        (
            "Subsection (b) of section 101(aaa) of the Internal Revenue Code of 1986",
            "26 USC 101(aaa)(b)",
        ),
        (IRC_CONTEXT + "Section 101(fff)", "26 USC 101(fff)"),
    ],
)
def test_three_letter_labels_keep_main_targets(text, target):
    (block,) = parse_bill_amendments(
        f'{text} is amended by striking "60 days" and inserting "90 days".'
    )
    assert block.target == target
    assert [op.target for op in block.operations] == [target]
    assert block.parse_warnings == []


# ── Finding 3: context that passes a note amendment fails closed ──────

NOTE_HEADER = 'Section 101 of Public Law 110-1 (26 U.S.C. 32 note) is amended by striking "$600" and inserting "$750".\n'


@pytest.mark.parametrize(
    ("text", "chained", "code_targets"),
    [
        (SCENARIOS["context_after_note"]["text"], "26 USC 33", ["26 USC 24"]),
        (
            'Section 24 of the Internal Revenue Code of 1986 is amended by striking "$1,000" and '
            'inserting "$2,000".\nSEC. 3. NOTE.\n'
            + NOTE_HEADER
            + 'SEC. 4. OTHER.\nSection 33 of such Code is amended by striking "$5" and inserting "$6".\n',
            "26 USC 33",
            ["26 USC 24"],
        ),
        (
            IRC_CONTEXT
            + "SEC. 3. NOTE.\n"
            + NOTE_HEADER
            + 'SEC. 4. OTHER.\nSection 24 of such Code is amended by striking "$5" and inserting "$6".\n',
            "26 USC 24",
            [],
        ),
        (
            IRC_CONTEXT
            + "SEC. 3. NOTE.\n"
            + NOTE_HEADER
            + 'SEC. 4. OTHER.\nSection 24 is amended by striking "$5" and inserting "$6".\n',
            "26 USC 24",
            [],
        ),
    ],
    ids=[
        "such-code-title-38-prose",
        "such-code-no-prose",
        "such-code-1986-context",
        "bill-context",
    ],
)
def test_title_context_after_a_note_header_fails_closed(text, chained, code_targets):
    blocks = parse_bill_amendments(text)
    (block,) = [b for b in blocks if b.scope_review == TITLE_CONTEXT_AFTER_NOTE]
    assert block.target == chained
    assert [(op.target, op.needle, op.payload) for op in block.operations] == [
        (chained, "$5", "$6"),
    ]
    # Only a header that names its own title remains eligible to apply.
    assert [
        op.target for b in blocks if not b.scope_review for op in b.operations
    ] == code_targets


def test_chain_read_from_a_note_in_main_processing_order_fails_closed():
    # Main resolves prefixed headers before bare ones, so this chain reads
    # the note's title even though the note comes later in the text.
    text = (
        'SEC. 2. A.\nSection 33 of such title is amended by striking "$5" and inserting "$6".\n'
        "SEC. 3. B.\nSubsection (a) of section 101 of the Example Act (26 U.S.C. 32 note) is "
        'amended by striking "$600" and inserting "$750".\n'
    )
    blocks = parse_bill_amendments(text)
    assert [block.target for block in blocks] == ["26 USC 32", "26 USC 33"]
    assert blocks[0].review_target == "26 USC 32 note(a)"
    assert [(op.target, op.needle) for op in blocks[1].operations] == [
        ("26 USC 33", "$5")
    ]
    assert blocks[1].scope_review == TITLE_CONTEXT_AFTER_NOTE


def test_named_title_after_a_note_keeps_main_target():
    text = (
        NOTE_HEADER
        + "SEC. 4. OTHER.\nSection 33 of title 38, United States Code, is amended by "
        'striking "$5" and inserting "$6".\n'
    )
    _, code = parse_bill_amendments(text)
    assert code.target == "38 USC 33"
    assert [op.target for op in code.operations] == ["38 USC 33"]


# ── Finding 4: a note cited anywhere in the header is review-only ─────


@pytest.mark.parametrize(
    "parenthetical",
    [
        "(123 Stat. 45; 26 U.S.C. 32 note)",
        "(set out as a note under section 32 of title 26, United States Code)",
        "(as amended by section 5 of Public Law 111-2 (26 U.S.C. 32 note))",
        "(Public Law 110-1; 26 U.S.C. 32 note)",
        "(see 26 U.S.C. 32(a)(note))",
    ],
)
@pytest.mark.parametrize("act", ["Public Law 110-1", "the Example Act"])
def test_note_citation_anywhere_in_the_header_is_review_only(main, parenthetical, act):
    text = (
        IRC_CONTEXT
        + f"SEC. 2. CREDIT.\nSection 101 of {act} {parenthetical} is amended by "
        'striking "$600" and inserting "$750".\n'
    )
    (block,) = parse_bill_amendments(text)
    (original,) = main.amendment_blocks.parse_bill_amendments(text)
    assert NOTE_EDIT_REVIEW_REASON in block.scope_review
    assert not block.review_target or is_session_law_note(block.review_target)
    assert block.target == original.target
    assert [(op.target, op.needle, op.payload) for op in block.operations] == [
        (op.target, op.needle, op.payload) for op in original.operations
    ]


def test_misdirected_note_amendment_is_never_applied(monkeypatch):
    db = scenario_db("misdirected_note")
    payload = compute_payload(
        HERE, db, SCENARIOS["misdirected_note"]["corpus"], monkeypatch
    )
    assert [
        op for section in payload["sections"] for op in section["applied_ops"]
    ] == []
    (section,) = payload["sections"]
    assert section["citation"] == "26 USC 101"
    (op,) = section["unapplied_ops"]
    assert (op["target"], op["needle"], op["payload"]) == ("26 USC 101", "$600", "$750")
    assert NOTE_EDIT_REVIEW_REASON in op["note"]


def test_main_era_misdirected_payload_is_review_only(main_era):
    stored = main_era["misdirected_note"]["payload"]
    assert [s["citation"] for s in stored["sections"]] == ["26 USC 101"]
    assert stored["sections"][0]["applied_ops"]
    checked = verify_stored_section_scope(
        stored,
        bill_text_for_sha=_bill_text("misdirected_note"),
        mark_checked=True,
    )
    (section,) = checked["sections"]
    assert section["scope_review"]
    assert section["applied_ops"] == section["diff"] == []
    assert section["applied_text"] == section["current_text"]


def test_main_era_context_payload_keeps_only_the_named_code_edit(main_era):
    stored = main_era["context_after_note"]["payload"]
    assert [s["citation"] for s in stored["sections"]] == [
        "26 USC 24",
        "26 USC 32",
        "26 USC 33",
    ]
    checked = verify_stored_section_scope(
        stored,
        bill_text_for_sha=_bill_text("context_after_note"),
        mark_checked=True,
    )
    named, note, chained = checked["sections"]
    assert (
        not named.get("scope_review")
        and named["applied_ops"] == stored["sections"][0]["applied_ops"]
    )
    assert note["scope_review"] == NOTE_EDIT_REVIEW_REASON and note["applied_ops"] == []
    assert chained["scope_review"] and chained["applied_ops"] == []


def test_main_era_code_payload_verifies_unchanged(main_era):
    stored = main_era["code_order"]["payload"]
    checked = verify_stored_section_scope(
        stored,
        bill_text_for_sha=_bill_text("code_order"),
        mark_checked=True,
    )
    assert checked["sections"] == stored["sections"]
    assert checked["scope_checked"] is True


# ── Finding 7: parser changes the body did not disclose ───────────────


def test_curly_quoted_parentheses_keep_main_blocks():
    text = (
        "SEC. 2. A.\nSection 32 of the Internal Revenue Code of 1986 is amended by striking "
        "\u2018\u2018(other than section 5\u2019\u2019 and inserting \u2018\u2018(except section 6\u2019\u2019.\n"
        "SEC. 3. B.\nSection 33 of the Internal Revenue Code of 1986 is amended by striking "
        '"$1" and inserting "$2".\n'
        "SEC. 4. C.\nSection 34 of the Internal Revenue Code of 1986 is amended by striking "
        "\u2018\u2018section 7)\u2019\u2019 and inserting \u2018\u2018section 8)\u2019\u2019.\n"
    )
    blocks = parse_bill_amendments(text)
    assert [block.target for block in blocks] == ["26 USC 32", "26 USC 33", "26 USC 34"]
    assert [(op.target, op.needle) for op in blocks[1].operations] == [
        ("26 USC 33", "$1")
    ]


def test_code_header_amended_by_a_note_is_review_only():
    # Main targets 26 USC 32 and drops "(a)". The header cites a note, so
    # the Code amendment waits for review.
    text = (
        "SEC. 2. CREDIT.\nSection 32(a) of the Internal Revenue Code of 1986, as amended by "
        'section 101 of the Example Act (26 U.S.C. 32 note), is amended by striking "$600" '
        'and inserting "$750".\n'
    )
    (block,) = parse_bill_amendments(text)
    assert block.target == "26 USC 32"
    assert [op.target for op in block.operations] == [block.target]
    assert block.review_target == "26 USC 32 note"
    assert block.scope_review == NOTE_EDIT_REVIEW_REASON


@pytest.mark.parametrize(
    ("qualifier", "target"),
    [
        (" (a b)", "26 USC 32"),
        (" ()", "26 USC 32"),
        (" (unfinished", "26 USC 32"),
        ("(IV 2A)", "26 USC 32(IV 2A)"),
    ],
)
def test_malformed_subdivision_is_marked_for_review(qualifier, target):
    text = f'Section 32{qualifier} of the Internal Revenue Code of 1986 is amended by striking "$1".'
    (block,) = parse_bill_amendments(text)
    assert block.target == target
    assert [(op.target, op.kind, op.needle) for op in block.operations] == [
        (target, "strike", "$1")
    ]
    assert block.scope_review == MALFORMED_SUBDIVISION


@pytest.mark.parametrize(
    "caption", ["(earned income credit)", "(bad label)", "(relating to the credit)"]
)
def test_editorial_caption_keeps_main_section_target(caption):
    text = f'Section 32 {caption} of the Internal Revenue Code of 1986 is amended by striking "$1".'
    (block,) = parse_bill_amendments(text)
    assert block.target == "26 USC 32"
    assert [op.target for op in block.operations] == ["26 USC 32"]


# ── Applier display: main's before/after and sliced flag ─────────────


def test_whole_scope_strike_keeps_main_display(monkeypatch):
    db = schema_db()
    text = 'Section 32(b) of the Internal Revenue Code of 1986 is amended by striking "$5 limit".\n'
    add_bill_text(db, text)
    payload = compute_payload(HERE, db, {"us/statute/26/32/b": "$5 limit"}, monkeypatch)
    (section,) = payload["sections"]
    # Main falls back to the unchanged text when an edit empties the scope.
    assert [op["needle"] for op in section["applied_ops"]] == ["$5 limit"]
    assert section["applied_text"] == section["current_text"] == "$5 limit"
    assert {part["kind"] for part in section["diff"]} == {"equal"}


def test_codified_display_fields_match_main(monkeypatch):
    db = schema_db()
    text = 'Section 32(b) of the Internal Revenue Code of 1986 is amended by striking "P".\n'
    add_bill_text(db, text)
    payload = compute_payload(
        HERE,
        db,
        {"us/statute/26/32": "(a) Rate X applies.\n(c) Limit P applies."},
        monkeypatch,
    )
    (section,) = payload["sections"]
    # The corpus has no (b) row and neither the corpus nor the marker
    # heuristics locate (b), so the scope is the enclosing section: main
    # flags that as a sliced subsection and shows no applied text change.
    assert section["sliced_subsection"] is True
    assert section["exact_corpus_match"] is False
    assert section["applied_ops"] == []
    assert section["applied_text"] == section["current_text"]
