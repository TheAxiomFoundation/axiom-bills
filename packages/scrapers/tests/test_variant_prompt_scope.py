"""Check the exact amendment text at the proposal boundary with synthetic bills."""
import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict
from unittest.mock import patch

import pytest
from hypothesis import given, settings, strategies as st

from axiom_bills._common import variants, variants_llm
from axiom_bills._common.amendment_blocks import parse_bill_amendments


SECTION = "26 USC 32"
ENCODING = "26 USC 32(b)(2)"
SIBLING = "26 USC 32(c)"


@contextmanager
def _bill(sections, encoding):
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE bills (id, number, current_status_at, diffs);
            CREATE TABLE axiom_encodings (id, repo, file_path, citation);
            CREATE TABLE rule_variants (
                id, bill_id, encoding_id, file_path, tier, baseline_yaml,
                effective_from, patched_yaml, note, patched_rule_names,
                diff_summary, source_ops_fingerprint, source_text_sha256,
                proposed_by, proposed_model, computed_at,
                UNIQUE (bill_id, file_path)
            );
        """)
        conn.execute(
            "INSERT INTO bills VALUES ('b', 'HR1', '2026-01-01', ?)",
            (json.dumps({"sections": sections}),),
        )
        if encoding is not None:
            conn.execute(
                "INSERT INTO axiom_encodings VALUES ('e', 'fixture', 'example.yaml', ?)",
                (encoding,),
            )
        yield conn


def _proposal(conn):
    with patch.object(variants_llm, "propose_via_anthropic") as spy:
        counts = variants_llm.propose_for_bill(conn, "b", dry_run=True)
    if counts["skipped"]:
        spy.assert_not_called()
        assert counts["skipped"] == 1
        return None
    spy.assert_called_once()
    assert counts["proposed"] == 1
    args = spy.call_args.kwargs
    return args["citation"], args["bill_op_text"]


def _prompt(sections, encoding=ENCODING):
    with _bill(sections, encoding) as conn:
        conn.execute("""
            INSERT INTO rule_variants (id, bill_id, encoding_id, file_path,
                                       tier, baseline_yaml, effective_from)
            VALUES ('v', 'b', 'e', 'example.yaml', 'structural', 'baseline', '2026-01-01')
        """)
        return _proposal(conn)


@pytest.fixture
def fingerprinted_proposal(tmp_path, monkeypatch):
    monkeypatch.setenv("FIXTURE_ROOT", str(tmp_path / "missing"))

    def compute(sections, encoding=ENCODING):
        with _bill(sections, encoding) as conn:
            with patch.object(
                variants, "_ops_fingerprint", wraps=variants._ops_fingerprint,
            ) as digest:
                assert variants.compute_for_bill(conn, "b")["no_op"] == 1
            digest.assert_called_once()
            ops, baseline, blocks = digest.call_args.args
            fingerprint = conn.execute(
                "SELECT source_ops_fingerprint FROM rule_variants WHERE encoding_id = 'e'"
            ).fetchone()[0]
            assert fingerprint == variants._ops_fingerprint(ops, baseline, blocks)

            # The missing baseline exercises real hashing without a RuleSpec fixture.
            conn.execute(
                "UPDATE rule_variants SET tier = 'structural', baseline_yaml = 'baseline'"
            )
            return _proposal(conn), fingerprint, ops, blocks

    return compute


def test_repeated_citations_keep_contributing_blocks_and_op_order(fingerprinted_proposal):
    sections = [
        {
            "citation": SECTION,
            "block_raw": "First block",
            "applied_ops": [
                {"kind": "add-end", "target": SIBLING, "raw": "Other addition"},
                {"kind": "strike", "target": ENCODING, "raw": "Strike"},
            ],
            "unapplied_ops": [
                {"kind": "redesignate", "target": ENCODING, "raw": "Renumber"},
                {"kind": "strike", "target": SIBLING, "raw": "Other strike"},
            ],
        },
        {
            "citation": SECTION,
            "block_raw": "Other block",
            "unapplied_ops": [{"kind": "add-end", "target": SIBLING, "raw": "Add"}],
        },
        {
            "citation": SECTION,
            "block_raw": "Last block",
            "unapplied_ops": [
                {"kind": "strike", "raw": "Strike"},
                {"kind": "amend-to-read", "target": "", "raw": "Rewrite"},
            ],
        },
    ]
    prompt, _, ops, blocks = fingerprinted_proposal(sections)
    assert prompt == (
        SECTION, "First block\n---\nStrike\n---\nRenumber\n---\nLast block\n---\nRewrite",
    )
    assert [(op.target, raw, applied) for op, raw, applied in ops] == [
        (ENCODING, "Strike", True),
        (ENCODING, "Renumber", False),
        (SECTION, "Strike", False),
        (SECTION, "Rewrite", False),
    ]
    assert set(prompt[1].split("\n---\n")) == set(blocks) | {raw for _, raw, _ in ops}


def test_parsed_branch_targets_match_fingerprint_scope(fingerprinted_proposal):
    [block] = parse_bill_amendments(
        "Section 32 of the Internal Revenue Code (26 U.S.C. 32) is amended—\n"
        "(1) in subsection (b)—\n"
        "    (A) in paragraph (2), by striking ``old''; and\n"
        "(2) in subsection (c), by striking ``sibling''."
    )
    assert block.target == SECTION
    assert [op.target for op in block.operations] == [ENCODING, SIBLING]
    prompt, _, ops, blocks = fingerprinted_proposal([{
        "citation": block.target,
        "unapplied_ops": [asdict(op) for op in block.operations],
    }])
    [(op, raw, applied)] = ops
    assert (op.target, raw, applied) == (ENCODING, block.operations[0].raw, False)
    assert blocks == ()
    assert prompt == (SECTION, raw)


@pytest.mark.parametrize("excluded_citation, target", [
    ("26 USC 36", ENCODING),
    (SIBLING, ENCODING),
    ("26 U.S.C. 32", None),
    ("unscoped:32", ENCODING),
])
def test_prompt_excludes_sections_rejected_by_fingerprint_lookup(
    excluded_citation, target, fingerprinted_proposal,
):
    excluded = {
        "citation": excluded_citation,
        "block_raw": "Excluded block",
        "applied_ops": [{"kind": "strike", "target": target, "raw": "Excluded edit"}],
    }
    included = {
        "citation": ENCODING,
        "block_raw": "Included block",
        "unapplied_ops": [{"kind": "strike", "raw": "Included edit"}],
    }
    prompt, fingerprint, ops, blocks = fingerprinted_proposal([excluded, included])
    assert [(op.target, raw, applied) for op, raw, applied in ops] == [
        (ENCODING, "Included edit", False),
    ]
    assert blocks == ("Included block",)
    assert prompt == (ENCODING, "Included block\n---\nIncluded edit")

    excluded["block_raw"] = "Revised excluded block"
    excluded["applied_ops"][0]["raw"] = "Revised excluded edit"
    assert fingerprinted_proposal([excluded, included])[:2] == (prompt, fingerprint)


def test_ancestor_selects_first_citation_with_text(fingerprinted_proposal):
    first = {"citation": f"{SECTION}(a)", "applied_ops": [{"kind": "strike", "raw": " "}]}
    second = {
        "citation": f"{SECTION}(b)",
        "unapplied_ops": [{"kind": "strike", "raw": "B edit"}],
    }
    third = {"citation": SIBLING, "unapplied_ops": [{"kind": "strike", "raw": "C edit"}]}

    prompt, fingerprint, ops, blocks = fingerprinted_proposal([first, second, third], SECTION)
    assert [raw for _, raw, _ in ops] == [" ", "B edit", "C edit"]
    assert blocks == ()
    assert prompt == (second["citation"], "B edit")

    # Later citations contribute to the stored fingerprint under the single-citation contract.
    third["unapplied_ops"][0]["raw"] = "Revised C edit"
    revised_prompt, revised_fingerprint, _, _ = fingerprinted_proposal(
        [first, second, third], SECTION,
    )
    assert revised_prompt == prompt
    assert revised_fingerprint != fingerprint

    # A later occurrence can supply text for the first citation.
    repeated = {
        "citation": first["citation"],
        "block_raw": "A block",
        "applied_ops": [{"kind": "strike"}],
    }
    prompt, _, _, blocks = fingerprinted_proposal([first, second, third, repeated], SECTION)
    assert blocks == ("A block",)
    assert prompt == (first["citation"], "A block")


@settings(max_examples=20, database=None)
@given(other_op=st.text(max_size=40), other_block=st.text(max_size=40))
def test_unrelated_edits_leave_prompt_unchanged(other_op, other_block):
    sections = [
        {"citation": SECTION, "applied_ops": [
            {"kind": "strike", "target": ENCODING, "raw": "Keep"},
            {"kind": "add-end", "target": SIBLING, "raw": other_op},
        ]},
        {"citation": SECTION, "block_raw": other_block,
         "unapplied_ops": [{"kind": "add-end", "target": SIBLING}]},
    ]
    assert _prompt(sections) == (SECTION, "Keep")


def test_file_path_cannot_hide_first_affecting_citation():
    sections = [
        {"citation": SECTION, "encoding": {"file_path": "example.yaml"},
         "applied_ops": [{"kind": "add-end", "raw": "Append to parent"}]},
        {"citation": ENCODING,
         "unapplied_ops": [{"kind": "add-end", "raw": "Append here"}]},
        {"citation": SECTION, "applied_ops": [{"kind": "strike", "raw": "Later"}]},
    ]
    assert _prompt(sections) == (ENCODING, "Append here")


def test_block_supplies_text_when_affecting_op_has_no_raw():
    assert _prompt([{
        "citation": SECTION, "block_raw": "Amendment",
        "applied_ops": [{"kind": "strike", "target": None}],
    }]) == (SECTION, "Amendment")


@pytest.mark.parametrize("section, encoding", [
    ({"citation": SECTION, "applied_ops": [{"kind": "strike", "raw": "Edit"}]}, None),
    ({"applied_ops": [{"kind": "strike", "target": ENCODING, "raw": "Edit"}]}, ENCODING),
    ({"citation": SECTION, "block_raw": "Outside",
      "applied_ops": [{"kind": "add-end", "raw": "Append"}]}, ENCODING),
    ({"citation": SECTION, "applied_ops": [
        {"kind": "strike"}, {"kind": "add-end", "target": SIBLING, "raw": "Other"},
    ]}, ENCODING),
    ({"citation": SECTION, "block_raw": " ",
      "unapplied_ops": [{"kind": "strike", "raw": "\n"}]}, ENCODING),
])
def test_skip_without_scope_or_usable_text(section, encoding):
    section["encoding"] = {"file_path": "example.yaml"}
    assert _prompt([section], encoding) is None
