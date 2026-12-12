"""Check the exact amendment text at the proposal boundary with synthetic bills."""
import json
import sqlite3
from contextlib import closing
from unittest.mock import patch

import pytest
from hypothesis import given, settings, strategies as st

from axiom_bills._common import variants_llm


SECTION = "26 USC 32"
ENCODING = "26 USC 32(b)(2)"
SIBLING = "26 USC 32(c)"


def _prompt(sections, encoding=ENCODING):
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE bills (id, number, diffs);
            CREATE TABLE axiom_encodings (id, citation);
            CREATE TABLE rule_variants (
                id, bill_id, encoding_id, file_path, tier, baseline_yaml,
                effective_from, patched_yaml, note
            );
            INSERT INTO rule_variants VALUES (
                'v', 'b', 'e', 'example.yaml', 'structural', 'baseline',
                '2026-01-01', NULL, NULL
            );
        """)
        conn.execute("INSERT INTO bills VALUES ('b', 'HR1', ?)",
                     (json.dumps({"sections": sections}),))
        if encoding is not None:
            conn.execute("INSERT INTO axiom_encodings VALUES ('e', ?)", (encoding,))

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


def test_repeated_citations_keep_contributing_blocks_and_op_order():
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
    assert _prompt(sections) == (
        SECTION, "First block\n---\nStrike\n---\nRenumber\n---\nLast block\n---\nRewrite",
    )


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
