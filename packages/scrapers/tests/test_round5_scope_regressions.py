"""Round-4 review reproductions using synthetic bill text and whole file groups."""

import json
from types import SimpleNamespace

import pytest
from axiom_bills._common import (
    amendment_blocks,
    corpus_client,
    diff_precompute,
    supabase_sync,
    variants,
)
from axiom_bills._common.citation_scope import NOTE_EDIT_REVIEW_REASON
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

HERE = SimpleNamespace(corpus_client=corpus_client, diff_precompute=diff_precompute)
CODE = "of the Internal Revenue Code of 1986"
AMOUNT_EDIT = 'is amended by striking "$100" and inserting "$500".'
STRUCTURAL_EDIT = 'is amended by striking "Reserved" and inserting "Kept".'
CREDIT = f"SEC. 2. CREDIT.\nSection 32(a) {CODE} {AMOUNT_EDIT}\n"
SHARED_FILE_CASES = {
    "case9-note": (
        CREDIT + "SEC. 3. TRANSITION RULE.\n"
        f"Section 101 of the Example Act (26 U.S.C. 32 note) {STRUCTURAL_EDIT}\n",
        NOTE_EDIT_REVIEW_REASON,
    ),
    "case10-context": (
        CREDIT + "SEC. 3. TRANSITION RULE.\n"
        'Section 101 of the Example Act (26 U.S.C. 24 note) is amended by striking "$7" and inserting "$8".\n'
        "SEC. 4. CONFORMING AMENDMENT.\n"
        f"Section 32 of such Code {STRUCTURAL_EDIT}\n",
        amendment_blocks.TITLE_CONTEXT_AFTER_NOTE,
    ),
    "case11-malformed": (
        CREDIT + "SEC. 3. CONFORMING AMENDMENT.\n"
        f"Section 32 (c d) {CODE} {STRUCTURAL_EDIT}\n",
        amendment_blocks.MALFORMED_SUBDIVISION,
    ),
}
ROWDEL = (
    f"SEC. 2. CREDIT.\nSection 24 {CODE} {AMOUNT_EDIT}\n"
    "SEC. 3. NOTE.\n"
    'Section 101 of Public Law 110-1 (26 U.S.C. 32 note) is amended by striking "$101" and inserting "$501".\n'
    "SEC. 4. OTHER.\n"
    'Section 33 of such Code is amended by striking "$102" and inserting "$502".\n'
)


@pytest.fixture(scope="module")
def main(tmp_path_factory):
    namespace = load_main_common(tmp_path_factory.mktemp("main-package"))
    if namespace is None:
        pytest.skip("requires the reviewed main commit locally")
    yield namespace
    unload(namespace)


def _file(section):
    return f"statutes/26/{section}.yaml"


def _inputs(text, tmp_path, monkeypatch, *, encoded, corpus_sections, needles):
    root = tmp_path / "rulespec-us"
    monkeypatch.setenv("RULESPEC_US_ROOT", str(root))
    db = schema_db()
    add_bill_text(db, text)
    for index, section in enumerate(encoded):
        path = root / _file(section)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "format: rulespec/v1\nrules:\n  - name: amount\n    kind: parameter\n"
            f"    source: 26 USC {section}(a)\n    versions:\n      - formula: 100\n"
        )
        add_encoding(db, index, f"26 USC {section}", _file(section))

    amounts = " ".join(f"Amount {i} is {value}." for i, value in enumerate(needles))
    sub_a = f"(a) In general.--{amounts}\n(1) First rule.--Text."
    corpus = {}
    for section in corpus_sections:
        path = f"us/statute/26/{section}"
        corpus[path] = (
            f"{sub_a}\n\n(b) Limitation.--\n(1) In general.--The limit is fixed."
            "\n\n(c) Other rule.--Reserved."
        )
        corpus[f"{path}/a"] = sub_a
        corpus[f"{path}/note"] = f"Note text. {amounts} Reserved."
    return db, corpus


def _row(db, section):
    row = db.execute(
        "SELECT tier, proposed_by, patched_yaml, source_ops_fingerprint, note "
        "FROM rule_variants WHERE file_path = ?",
        (_file(section),),
    ).fetchone()
    assert row is not None, f"Missing variant for {_file(section)}"
    return dict(row)


def _record_llm_draft(db, section):
    db.execute(
        "UPDATE rule_variants SET proposed_by='llm', proposed_model='synthetic-model', "
        "patched_yaml='rules: []\n', note=NULL WHERE file_path = ?",
        (_file(section),),
    )
    return _row(db, section)


def _assert_review_row(row):
    assert row["patched_yaml"] is None, row
    assert row["proposed_by"] is None, row
    assert row["tier"] in {"structural", "list"}, row
    assert row["note"], row


@pytest.mark.parametrize(
    "header",
    [
        pytest.param("Section 5 of the Example Act (26 U.S.C. 24 (IV 2A))", id="case1"),
        pytest.param(f"Section 24(earned income credit) {CODE}", id="case5"),
        pytest.param(
            "Section 5 of the Example Act (26 U.S.C. 24 (as amended))", id="case6"
        ),
        pytest.param(f"Section 24 {CODE}", id="case7-control"),
    ],
)
def test_unchanged_codified_draft_keeps_main_inputs(
    main, tmp_path, monkeypatch, header
):
    text = f"SEC. 2. A.\n{header} {AMOUNT_EDIT}\n"
    db, corpus = _inputs(
        text,
        tmp_path,
        monkeypatch,
        encoded=("24",),
        corpus_sections=("24",),
        needles=("$100",),
    )
    original = compute_payload(main, db, corpus, monkeypatch)
    main.variants.compute_for_bill(db, "b1")
    draft = _record_llm_draft(db, "24")

    recomputed = compute_payload(HERE, db, corpus, monkeypatch)
    variants.compute_for_bill(db, "b1")

    assert _row(db, "24") == draft
    (before,) = original["sections"]
    (after,) = recomputed["sections"]
    for field in ("citation", "in_corpus", "matched_corpus_path", "block_raw", "diff"):
        assert after[field] == before[field], field


@pytest.fixture(params=SHARED_FILE_CASES)
def shared_file_case(request, tmp_path, monkeypatch):
    text, reason = SHARED_FILE_CASES[request.param]
    db, corpus = _inputs(
        text,
        tmp_path,
        monkeypatch,
        encoded=("32",),
        corpus_sections=("24", "32"),
        needles=("$100",),
    )
    return text, reason, db, corpus


def test_review_operation_cannot_unlock_an_automatic_patch(
    main, monkeypatch, shared_file_case
):
    _, _, db, corpus = shared_file_case
    compute_payload(main, db, corpus, monkeypatch)
    main.variants.compute_for_bill(db, "b1")
    assert _row(db, "32")["tier"] == "structural"
    assert _row(db, "32")["patched_yaml"] is None
    db.execute("DELETE FROM rule_variants")

    compute_payload(HERE, db, corpus, monkeypatch)
    variants.compute_for_bill(db, "b1")

    _assert_review_row(_row(db, "32"))


def test_gated_instruction_stays_under_main_target(main, monkeypatch, shared_file_case):
    _, reason, db, corpus = shared_file_case
    original = compute_payload(main, db, corpus, monkeypatch)
    recomputed = compute_payload(HERE, db, corpus, monkeypatch)

    (original_section, original_op) = next(
        (section, op)
        for section in original["sections"]
        for op in section["applied_ops"]
        if op["needle"] == "Reserved"
    )
    retained = [
        (section, op)
        for section in recomputed["sections"]
        for op in section["unapplied_ops"]
        if op["needle"] == "Reserved"
    ]
    assert len(retained) == 1, recomputed["sections"]
    [(section, op)] = retained
    assert section["citation"] == original_section["citation"]
    for field in ("kind", "target", "needle", "payload", "raw"):
        assert op[field] == original_op[field], field
    assert op["note"] == op["scope_review"] == section["scope_review"] == reason
    if reason == NOTE_EDIT_REVIEW_REASON:
        assert section["review_target"] == "26 USC 32 note"


def test_sync_withdraws_a_patch_for_the_whole_review_file(
    monkeypatch, shared_file_case
):
    text, _, db, corpus = shared_file_case
    computed = compute_payload(HERE, db, corpus, monkeypatch)
    checked = verify_stored_section_scope(
        computed,
        bill_text_for_sha=lambda sha: text,
        mark_checked=True,
    )
    published = {"diffs": checked}
    supabase_sync._publish_checked_diffs(published)
    row = {
        "file_path": _file("32"),
        "tier": "substitution",
        "patched_yaml": "rules: []\n",
        "proposed_by": "auto",
    }
    supabase_sync._gate_variant_publication(row, published["diffs"], "26 USC 32")

    _assert_review_row(row)


def test_sync_recovers_marked_instruction_from_round4_snapshot(
    main, tmp_path, monkeypatch
):
    text, reason = SHARED_FILE_CASES["case11-malformed"]
    db, corpus = _inputs(
        text,
        tmp_path,
        monkeypatch,
        encoded=("32",),
        corpus_sections=("32",),
        needles=("$100",),
    )
    legacy = compute_payload(main, db, corpus, monkeypatch)
    legacy["sections"][1] = {
        "citation": "unresolved:32",
        "in_corpus": False,
        "matched_corpus_path": None,
        "current_text": None,
        "applied_text": None,
        "encoding": None,
        "applied_ops": [],
        "unapplied_ops": [],
        "diff": [],
        "parse_warnings": [reason],
        "block_raw": None,
    }
    checked = verify_stored_section_scope(
        legacy,
        bill_text_for_sha=lambda sha: (
            text if sha == legacy["source_text_sha256"] else None
        ),
        mark_checked=True,
    )
    published = {"diffs": checked}
    supabase_sync._publish_checked_diffs(published)
    stale_variant = {
        "file_path": _file("32"),
        "tier": "substitution",
        "patched_yaml": "rules: []\n",
        "proposed_by": "auto",
    }
    supabase_sync._gate_variant_publication(
        stale_variant, published["diffs"], "26 USC 32"
    )

    assert checked["scope_checked"] is True
    clean, review = published["diffs"]["sections"]
    assert clean["citation"] == "26 USC 32(a)"
    assert [op["needle"] for op in clean["applied_ops"]] == ["$100"]
    assert review["citation"] == "26 USC 32"
    assert review["applied_ops"] == review["diff"] == []
    (op,) = review["unapplied_ops"]
    assert (op["target"], op["kind"], op["needle"], op["payload"]) == (
        "26 USC 32",
        "strike-insert",
        "Reserved",
        "Kept",
    )
    assert op["note"] == op["scope_review"] == review["scope_review"] == reason
    _assert_review_row(stale_variant)


def test_case11_web_fixture_matches_published_diffs(tmp_path, monkeypatch):
    text, _ = SHARED_FILE_CASES["case11-malformed"]
    db, corpus = _inputs(
        text,
        tmp_path,
        monkeypatch,
        encoded=("32",),
        corpus_sections=("32",),
        needles=("$100",),
    )
    computed = compute_payload(HERE, db, corpus, monkeypatch)
    row = {
        "diffs": verify_stored_section_scope(
            computed,
            bill_text_for_sha=lambda sha: text,
            mark_checked=True,
        )
    }
    supabase_sync._publish_checked_diffs(row)

    def displayed_fields(section):
        result = {key: section[key] for key in ("citation", "in_corpus")}
        if "scope_review" in section:
            result["scope_review"] = section["scope_review"]
        for field in ("applied_ops", "unapplied_ops"):
            result[field] = [
                {
                    key: op[key]
                    for key in ("kind", "target", "needle", "payload", "raw", "note")
                    if key in op
                }
                for op in section[field]
            ]
        return result

    fixture = (
        ROOT
        / "packages"
        / "web"
        / "src"
        / "lib"
        / "__fixtures__"
        / "reviewed-malformed-amendment.json"
    )
    assert {
        "scope_checked": row["diffs"]["scope_checked"],
        "sections": [displayed_fields(section) for section in row["diffs"]["sections"]],
    } == json.loads(fixture.read_text())


@pytest.mark.parametrize("case", ["case9-note", "rowdel-mixed", "rowdel-chained-only"])
def test_gated_file_keeps_a_review_row_without_superseding_draft(
    main,
    tmp_path,
    monkeypatch,
    case,
):
    if case == "case9-note":
        text, _ = SHARED_FILE_CASES[case]
        section = "32"
        encoded = ("32",)
    else:
        text = ROWDEL
        if case == "rowdel-mixed":
            text += f"SEC. 5. MORE.\nSection 33(a) {CODE} {STRUCTURAL_EDIT}\n"
        section = "33"
        encoded = ("24", "32", "33")
    db, corpus = _inputs(
        text,
        tmp_path,
        monkeypatch,
        encoded=encoded,
        corpus_sections=encoded,
        needles=("$100", "$101", "$102"),
    )
    compute_payload(main, db, corpus, monkeypatch)
    main.variants.compute_for_bill(db, "b1")
    _record_llm_draft(db, section)

    compute_payload(HERE, db, corpus, monkeypatch)
    variants.compute_for_bill(db, "b1")

    row = _row(db, section)
    assert variants.SUPERSEDED_MARKER not in (row["note"] or ""), row
    _assert_review_row(row)
