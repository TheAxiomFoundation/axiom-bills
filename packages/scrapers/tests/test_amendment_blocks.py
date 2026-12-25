"""Structured amendment-block parser tests.

The patterns here are derived from real federal bills we've encountered
(H.R.7024, H.R.2573 LIZARD Act, S.253 medical-expense bill) plus
synthetic minimal cases for each op kind we support.
"""
from __future__ import annotations

from axiom_bills._common.amendment_blocks import parse_bill_amendments


# ────────────────────────────────────────────────────────────────────
#  Single-block, single-op patterns
# ────────────────────────────────────────────────────────────────────

def test_simple_strike_insert_with_usc_paren():
    text = (
        "SECTION 1. AMENDMENT.\n"
        "Section 213 of the Internal Revenue Code of 1986 (26 U.S.C. 213) "
        "is amended by striking ``7.5 percent'' and inserting ``10 percent''.\n"
    )
    blocks = parse_bill_amendments(text)
    assert len(blocks) == 1
    b = blocks[0]
    assert b.target == "26 USC 213"
    assert len(b.operations) == 1
    op = b.operations[0]
    assert op.kind == "strike-insert"
    assert op.target == "26 USC 213"
    assert op.needle == "7.5 percent"
    assert op.payload == "10 percent"


def test_target_inferred_from_act_name():
    """Without a (T U.S.C. N) parenthetical, fall back to the act."""
    text = (
        "Section 213 of the Internal Revenue Code is amended by striking "
        "``7.5'' and inserting ``10''."
    )
    blocks = parse_bill_amendments(text)
    assert blocks[0].target == "26 USC 213"


# ────────────────────────────────────────────────────────────────────
#  H.R.2573 LIZARD Act — the duplicate-tab bug we're fixing
# ────────────────────────────────────────────────────────────────────

def test_lizard_act_scope_narrowing():
    text = (
        "Section 4(a) of the Endangered Species Act of 1973 (16 U.S.C. 1533(a)) "
        "is amended--\n"
        "    (1) in paragraph (1), by striking ``The Secretary shall by "
        "regulation'' and inserting ``Except as provided in paragraph (4), "
        "the Secretary shall by regulation''; and\n"
        "    (2) by adding at the end the following:\n"
        "        ``(4) Applicability to Dunes Sagebrush Lizard.--The "
        "Secretary may not make a determination under this section.''.\n"
    )
    blocks = parse_bill_amendments(text)
    # Exactly ONE block, not two. The duplicate-citation bug we're fixing.
    assert len(blocks) == 1
    b = blocks[0]
    assert b.target == "16 USC 1533(a)"
    assert len(b.operations) == 2

    op1 = b.operations[0]
    assert op1.kind == "strike-insert"
    # Scope narrowed: "in paragraph (1), by striking..."
    assert op1.target == "16 USC 1533(a)(1)"
    assert op1.needle == "The Secretary shall by regulation"
    assert "Except as provided in paragraph (4)" in op1.payload

    op2 = b.operations[1]
    assert op2.kind == "add-end"
    assert op2.target == "16 USC 1533(a)"
    assert "Applicability to Dunes Sagebrush Lizard" in op2.payload


# ────────────────────────────────────────────────────────────────────
#  Phase 2 op kinds: repeal, redesignate, insert-after, amend-to-read
# ────────────────────────────────────────────────────────────────────

def test_repeal():
    text = (
        "Section 213 of such Code (26 U.S.C. 213) is amended--\n"
        "    (1) by repealing subsection (b);\n"
    )
    blocks = parse_bill_amendments(text)
    assert blocks[0].operations[0].kind == "repeal"
    assert blocks[0].operations[0].target == "26 USC 213(b)"


def test_redesignate():
    text = (
        "Section 213 of such Code (26 U.S.C. 213) is amended "
        "by redesignating subsection (b) as subsection (c).\n"
    )
    op = parse_bill_amendments(text)[0].operations[0]
    assert op.kind == "redesignate"
    assert op.target == "26 USC 213(b)"
    assert op.redesignate_to == "c"


def test_insert_after():
    text = (
        "Section 213 of such Code (26 U.S.C. 213) is amended "
        "by inserting after ``insulin'' the following: ``or eligible "
        "long-term care premiums''."
    )
    op = parse_bill_amendments(text)[0].operations[0]
    assert op.kind == "insert-after"
    assert op.anchor == "insulin"
    assert "long-term care premiums" in op.payload


def test_amend_to_read_wholesale():
    text = (
        "Section 213(a) of such Code (26 U.S.C. 213(a)) is amended to read "
        "as follows: ``(a) New text here.''.\n"
    )
    block = parse_bill_amendments(text)[0]
    assert block.operations[0].kind == "amend-to-read"
    assert "New text here" in block.operations[0].payload


# ────────────────────────────────────────────────────────────────────
#  Phase 3 — unparsed blocks
# ────────────────────────────────────────────────────────────────────

def test_unparseable_verb_records_warning():
    text = (
        "Section 213 of such Code (26 U.S.C. 213) is amended by "
        "doing something totally undocumented to its provisions."
    )
    block = parse_bill_amendments(text)[0]
    # No ops parsed
    assert block.operations == []
    # Warning preserves the raw clause
    assert block.parse_warnings
    assert "undocumented" in block.parse_warnings[0]


def test_multi_section_bill_yields_one_block_per_section():
    text = (
        "Section 213 of such Code (26 U.S.C. 213) is amended by striking "
        "``7.5'' and inserting ``10''.\n\n"
        "Section 67 of such Code (26 U.S.C. 67) is amended by striking "
        "``2-percent'' and inserting ``5-percent''.\n"
    )
    blocks = parse_bill_amendments(text)
    targets = {b.target for b in blocks}
    assert targets == {"26 USC 213", "26 USC 67"}


# ────────────────────────────────────────────────────────────────────
#  Word-boundary matching and trailing scope qualifiers
# ────────────────────────────────────────────────────────────────────

from axiom_bills._common.amendment_blocks import (  # noqa: E402
    _norm_spans,
    _peel_trailing_scope,
    _replace_trailing,
)


def test_norm_spans_skips_matches_inside_a_word():
    text = "the standard deduction, and the other one"
    assert len(_norm_spans(text, "and")) == 1
    # Unbounded is what used to corrupt the text: "standard" also hits.
    assert len(_norm_spans(text, "and", bounded=False)) == 2


def test_norm_spans_tolerates_wrapped_whitespace():
    text = "exceed 7.5\n        percent of adjusted gross income"
    spans = _norm_spans(text, "7.5 percent")
    assert len(spans) == 1
    start, end = spans[0]
    assert text[start:end] == "7.5\n        percent"


def test_norm_spans_leaves_punctuation_needles_unconstrained():
    # A needle that starts/ends on punctuation has no word boundary to
    # respect, so both periods are still candidates.
    assert len(_norm_spans("one. two.", ".")) == 2


def test_peel_trailing_scope_reads_of_paragraph():
    target, at_end, eaten = _peel_trailing_scope(
        " at the end of paragraph (6);", "26 USC 63(b)")
    assert target == "26 USC 63(b)(6)"
    assert at_end is True
    assert eaten > 0


def test_peel_trailing_scope_handles_chained_labels():
    target, _, _ = _peel_trailing_scope(
        " of subparagraph (A)(ii)", "26 USC 63(b)")
    assert target == "26 USC 63(b)(A)(ii)"


def test_peel_trailing_scope_marks_position_without_narrowing():
    target, at_end, eaten = _peel_trailing_scope(" at the end;", "26 USC 63(b)")
    assert target == "26 USC 63(b)"
    assert at_end is True
    assert eaten > 0


def test_peel_trailing_scope_is_a_noop_without_a_qualifier():
    target, at_end, eaten = _peel_trailing_scope(
        " and inserting ``x''", "26 USC 63(b)")
    assert (target, at_end, eaten) == ("26 USC 63(b)", False, 0)


def test_replace_trailing_targets_the_final_occurrence():
    text = "first. second."
    out, ok = _replace_trailing(text, ".", ", and")
    assert ok
    assert out == "first. second, and"


def test_replace_trailing_declines_when_not_at_the_end():
    _, ok = _replace_trailing("ends with a comma,", ".", "!")
    assert not ok


_EDIT = " is amended by striking ``old text'' and inserting ``new text''.\n"
_TAX = "The Internal Revenue Code of 1986.\nTITLE I--BENEFITS\nSEC. 101. RULES.\n"


def _references(level, law):
    return (f"Whenever in this {level} an amendment is expressed in terms of an amendment "
            f"to a section, the reference shall be considered to be made to a section of the {law}.\n")


def test_food_for_peace_subsection():
    # H.R. 11270, enrolled. Use a simple edit to exercise the two headers.
    text = (_TAX + "(a) References.--" + _references(
        "subsection", "Food for Peace Act (7 U.S.C. 1691 et seq.)")
        + "(1) Section 202" + _EDIT + "(2) Section 303" + _EDIT
        + "(b) Section 24" + _EDIT)
    inline = text.replace("\n(b)", " (b)")
    assert parse_bill_amendments(inline)[-1].target == "26 USC 24"
    first, second, after = parse_bill_amendments(text)
    for block in (first, second):
        assert block.target.startswith("unresolved:")
        assert "Food for Peace Act" in block.operations[0].scope_review
    assert after.target == "26 USC 24"
    assert not after.operations[0].scope_review


def test_social_security_clause_blocks_the_patch_even_without_a_note():
    from axiom_bills._common.amendment_blocks import apply_op

    clause = _references("title", "Social Security Act")
    for intro in (_TAX, ""):
        block, = parse_bill_amendments(intro + clause + "Section 223" + _EDIT)
        assert block.target == "unresolved:223"
        op, = block.operations
        assert op.target == block.target
        assert "Social Security Act" in op.scope_review
        assert apply_op(op, "old text", block.target) == ("old text", False, op.scope_review)


def test_only_covering_clauses_count():
    text = (_TAX + _references("title", "Social Security Act")
            + "Section 223 of the Internal Revenue Code of 1986" + _EDIT
            + _references("section", "Internal Revenue Code of 1986")
            + "Section 223" + _EDIT + "TITLE II--TAX\nSEC. 201. TAX.\n"
            + _references("title", "1986 Code") + "Section 24" + _EDIT)
    explicit, overlap, after = parse_bill_amendments(text)
    assert explicit.target == "26 USC 223"
    assert overlap.target == "unresolved:223"
    assert "Social Security Act" in overlap.operations[0].scope_review
    assert after.target == "26 USC 24"
    assert not after.operations[0].scope_review


def test_act_clause_crosses_titles_but_quoted_clause_does_not_count():
    clause = _references("Act", "Social Security Act")
    header = "TITLE II--MORE\nSEC. 201. MORE.\nSection 223" + _EDIT
    quoted, = parse_bill_amendments(_TAX + "``" + clause + "''\n" + header)
    assert quoted.target == "26 USC 223"
    held, = parse_bill_amendments("SEC. 1. RULES.\n" + clause + _TAX + header)
    assert held.target == "unresolved:223"


def test_a_quoted_example_is_not_the_bills_rule():
    example = '"' + _references("title", "Social Security Act").strip() + '"\n'
    block, = parse_bill_amendments(_TAX + example + "Section 24" + _EDIT)
    assert block.target == "26 USC 24"


def test_subsection_ends_at_the_next_section_and_keeps_a_note_warning():
    text = (_TAX + "Section 5 of the Foo Act (42 U.S.C. 1395 note)" + _EDIT
            + "(a) " + _references("subsection", "Food for Peace Act")
            + "Section 202" + _EDIT + "SEC. 102. TAX.\nSection 24" + _EDIT)
    _, held, after = parse_bill_amendments(text)
    assert held.target == "unresolved:202"
    assert any("Food for Peace Act" in warning for warning in held.parse_warnings)
    assert held.operations[0].scope_review
    assert after.target == "26 USC 24"
