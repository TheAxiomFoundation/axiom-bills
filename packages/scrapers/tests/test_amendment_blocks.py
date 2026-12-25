"""Structured amendment-block parser tests.

The patterns here are derived from real federal bills we've encountered
(H.R.7024, H.R.2573 LIZARD Act, S.253 medical-expense bill) plus
synthetic minimal cases for each op kind we support.
"""
from __future__ import annotations

import pytest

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
        assert block.target.startswith("unscoped:")
        assert "Food for Peace Act" in block.operations[0].scope_review
    assert after.target == "26 USC 24"
    assert not after.operations[0].scope_review


def test_social_security_clause_blocks_the_patch_even_without_a_note():
    from axiom_bills._common.amendment_blocks import apply_op

    clause = _references("title", "Social Security Act")
    for intro in (_TAX, ""):
        block, = parse_bill_amendments(intro + clause + "Section 223" + _EDIT)
        assert block.target == "unscoped:223"
        op, = block.operations
        assert op.target == block.target
        assert "Social Security Act" in op.scope_review
        assert apply_op(op, "old text", block.target) == ("old text", False, op.scope_review)


def _targets(text):
    return [(b.target, *{op.scope_review for op in b.operations}) for b in parse_bill_amendments(text)]


# Lines of H.R. 11270, enrolled, as #149 and the review of #153 give them: the
# stray quotation mark, the clause, and an edit whose items start with "(i)" and
# whose wrapped line starts with "(b)". The bill has 14 headers under the clause; the
# numbers here are a run of 14, not the bill's own list.
_FARM_BILL = (
    "The Internal Revenue Code of 1986.\nTITLE I--FARMS\nSEC. 101. CREDIT.\n"
    'section 1271E(f); and"\n'
    "SEC. 102. FOOD FOR PEACE.\n(a) References.--" + _references(
        "subsection", "Food for Peace Act (7 U.S.C. 1691 et seq.)"))
_FARM_EDIT = (
    " is amended--\n        (i) in subsection (a)--\n            (I) by striking ``old text''"
    " and inserting ``new text''; and\n        (ii) by striking ``this'' in subsection\n"
    "    (b) of this section.\n")


def test_every_farm_bill_header_under_the_clause_is_held():
    numbers = range(202, 216)
    held = "".join(f"    ({n - 201}) Section {n}{_FARM_EDIT}" for n in numbers)
    *blocks, after = parse_bill_amendments(_FARM_BILL + held + "(b) Credit.--Section 24" + _EDIT)
    assert [block.target.split(":")[1] for block in blocks] == [str(n) for n in numbers]
    for block in blocks:
        assert block.operations
        for op in block.operations:
            assert op.scope_review == \
                "the bill assigns bare section references to the Food for Peace Act"
    assert (after.target, after.operations[0].scope_review) == ("26 USC 24", "")


_SSA, _CODE = "Social Security Act", "Internal Revenue Code of 1986"
_NOT_TAX = f"the bill assigns bare section references to the {_SSA}"
_TOP = "SEC. 1. RULES.\n"
_T1, _T2, _T3 = (f"TITLE {n}--X\nSEC. {i}01. RULES.\n" for i, n in enumerate(("I", "II", "III"), 1))
_DIV_A, _DIV_B = "DIVISION A--X\nSEC. 1. RULES.\n", "DIVISION B--Y\nSEC. 1001. RULES.\n"
_QUOTED = "The Foo Act says ``(a) Foo.\nTITLE V--Z\n(b) Bar.''.\n"
_BARE24, _HELD, _FREE = "Section 24(h)" + _EDIT, ("unscoped:24(h)", _NOT_TAX), ("26 USC 24(h)", "")


@pytest.mark.parametrize(("text", "expected"), [
    # The title's own clause decides there, and nowhere else.
    (_TOP + _references("Act", _SSA) + _T1 + _BARE24 + _T2 + _references("title", _CODE) + _BARE24
     + _T3 + _BARE24, [_HELD, _FREE, _HELD]),
    (_DIV_A + _references("Act", _SSA) + _BARE24 + _DIV_B + _references("division", _CODE) + _BARE24,
     [_HELD, _FREE]),
    # "This Act" inside a division is that division when the next has its own clause.
    (_DIV_A + _references("Act", _SSA) + _BARE24 + _DIV_B + _references("Act", _CODE) + _BARE24,
     [_HELD, _FREE]),
    (_DIV_A + _references("Act", _CODE) + _BARE24 + _DIV_B + _references("Act", _SSA) + _BARE24,
     [_FREE, _HELD]),
    # Two titles of a division, each with an "Act" clause: the later one goes on.
    (_T1 + _references("Act", _SSA) + _T2 + _references("Act", _CODE) + _T3 + _BARE24, [_FREE]),
    # The bill's own first clause covers what a clause inside a title doesn't.
    (_TOP + _references("Act", _CODE) + _T1 + _references("Act", _SSA) + _BARE24 + _T2 + _BARE24,
     [_HELD, _FREE]),
    # Without a clause of its own, the next title stays under the "Act" clause.
    (_T1 + _references("Act", _SSA) + _T2 + _BARE24, [_HELD]),
    # In one title, "this title" is smaller than "this Act".
    (_T1 + _references("Act", _SSA) + _references("title", _CODE) + _BARE24, [_FREE]),
    (_T1 + _references("title", _CODE) + _references("section", _SSA) + _BARE24, [_HELD]),
    # Two laws for the same part: in doubt.
    (_T1 + _references("title", _SSA) + _references("title", _CODE) + _BARE24,
     [("unscoped:24(h)", f"{_NOT_TAX} and the {_CODE}")]),
    # A clause for the Code with an exception decides nothing.
    (_TOP + _references("Act", _SSA) + _T1 + _references("title", _CODE)
     + "The preceding sentence shall not apply to section 24.\n" + _BARE24, [_HELD]),
    # A heading in the table of contents or in quoted text doesn't hold the clause...
    *((f"SEC. 1. RULES.\n{heading}" + _references("Act", _SSA) + _T1 + _references("Act", _CODE)
       + _BARE24 + _T2 + _BARE24, [_FREE, _HELD])
      for heading in ("TITLE I--X\nSec. 101. Rules.\n", _QUOTED)),
    # ... nor does one in quoted text end it.
    *((_T1 + _references(level, _SSA) + _QUOTED + _BARE24, [_HELD])
      for level in ("title", "subsection")),
])
def test_the_clause_for_the_smallest_part_decides(text, expected):
    assert _targets(f"The {_CODE}.\n" + text) == expected


def test_only_covering_clauses_count():
    text = (_TAX + _references("title", "Social Security Act")
            + "Section 223 of the Internal Revenue Code of 1986" + _EDIT
            + _references("section", "Internal Revenue Code of 1986")
            + "Section 223" + _EDIT + "SEC. 102. MORE.\nSection 223" + _EDIT
            + "TITLE II--TAX\nSEC. 201. TAX.\n"
            + _references("title", "1986 Code") + "Section 24" + _EDIT)
    assert _targets(text) == [
        ("26 USC 223", ""), ("26 USC 223", ""), ("unscoped:223", _NOT_TAX), ("26 USC 24", "")]


@pytest.mark.parametrize("law", ["Code", "\n    Code"])
def test_code_alone_is_the_tax_code(law):
    assert _targets(_TAX + _references("title", law) + _BARE24) == [_FREE]
    # So it decides in its part, like the full name.
    text = _TOP + _references("Act", _SSA) + _TAX + _references("title", law) + _BARE24
    assert _targets(text) == [_FREE]


@pytest.mark.parametrize("label", ["(b)(1) ", "(b) (1) ", "(b) ", "(b)(1)(A) "])
def test_a_subsection_clause_ends_at_the_next_letter(label):
    text = (_TAX + "(a) References.--" + _references("subsection", _SSA)
            + "(1) Section 223" + _EDIT + "(i) Section 224" + _EDIT + label + "Section 24(h)" + _EDIT)
    assert _targets(text) == [("unscoped:223", _NOT_TAX), ("unscoped:224", _NOT_TAX), ("26 USC 24(h)", "")]


def test_a_subsection_clause_without_a_next_letter_ends_at_the_first_label():
    text = (_TAX + "(a) References.--" + _references("subsection", _SSA)
            + "Section 223" + _EDIT + "(c) Section 24" + _EDIT)
    assert _targets(text) == [("unscoped:223", _NOT_TAX), ("26 USC 24", "")]


@pytest.mark.parametrize("words", [
    ", in the matter preceding paragraph (1),", ", as amended by section 101 of this title,",
    ", relating to exclusions,", " (relating to exclusions)",
    ", as added by section 101 and amended by section 102,"])
def test_a_header_with_more_words_is_held_too(words):
    text = _TAX + _references("title", _SSA) + "Section 1862(a)" + words + _EDIT
    assert _targets(text) == [("unscoped:1862(a)", _NOT_TAX)]


@pytest.mark.parametrize(("words", "target"), [
    (" of the Internal Revenue Code of 1986", "26 USC 1862(a)"),
    (" of the Social Security Act (42 U.S.C. 1395y(a))", "42 USC 1395y(a)")])
def test_a_header_that_names_its_law_is_not_held(words, target):
    text = _TAX + _references("title", _SSA) + "Section 1862(a)" + words + _EDIT
    assert _targets(text) == [(target, "")]


def test_the_clause_of_a_veterans_law_is_read():
    # Public Law 110-389, section 2.
    clause = (
        "Except as otherwise expressly provided, whenever in this Act an amendment or repeal is\n"
        "expressed in terms of an amendment to, or repeal of, a section or other provision, the\n"
        "reference shall be considered to be made to a section or other provision of title 38,\n"
        "United States Code.\n")
    text = _TOP + clause + _TAX + "Section 3111" + _EDIT
    reason = "the bill assigns bare section references to title 38, United States Code"
    assert _targets(text) == [("unscoped:3111", reason)]
    assert _targets(text.replace("title 38", "title 26")) == [("26 USC 3111", "")]


def test_that_section_or_other_provision_is_read():
    # The words of Public Law 108-173, section 1(b), with "this title" for its division A.
    clause = (
        "Except as otherwise specifically provided, whenever in this title an amendment is\n"
        "expressed in terms of an amendment to or repeal of a section or other provision, the\n"
        "reference shall be considered to be made to that section or other provision of the\n"
        "Social Security Act.\n")
    assert _targets(_TAX + clause + "Section 223" + _EDIT) == [("unscoped:223", _NOT_TAX)]


def test_a_clause_for_the_code_of_1954_holds_nothing():
    text = _TAX + _references("title", "Internal Revenue Code of 1954") + _BARE24
    assert _targets(text) == [_FREE]


def test_act_clause_crosses_titles_but_quoted_clause_does_not_count():
    clause = _references("Act", "Social Security Act")
    header = "TITLE II--MORE\nSEC. 201. MORE.\nSection 223" + _EDIT
    quoted, = parse_bill_amendments(_TAX + "``" + clause + "''\n" + header)
    assert quoted.target == "26 USC 223"
    held, = parse_bill_amendments("SEC. 1. RULES.\n" + clause + _TAX + header)
    assert held.target == "unscoped:223"


def test_a_quoted_example_is_not_the_bills_rule():
    example = '"' + _references("title", "Social Security Act").strip() + '"\n'
    block, = parse_bill_amendments(_TAX + example + "Section 24" + _EDIT)
    assert block.target == "26 USC 24"


def test_subsection_ends_at_the_next_section_and_keeps_a_note_warning():
    text = (_TAX + "Section 5 of the Foo Act (42 U.S.C. 1395 note)" + _EDIT
            + "(a) " + _references("subsection", "Food for Peace Act")
            + "Section 202" + _EDIT + "SEC. 102. TAX.\nSection 24" + _EDIT)
    _, held, after = parse_bill_amendments(text)
    assert held.target == "unscoped:202"
    assert any("Food for Peace Act" in warning for warning in held.parse_warnings)
    # The reason names the law, though the header follows an amendment to a note.
    assert held.operations[0].scope_review == \
        "the bill assigns bare section references to the Food for Peace Act"
    assert after.target == "26 USC 24"


@pytest.mark.parametrize(("words", "target"), [
    (" of such Code", "26 USC 24(h)"), (" of the Code", "26 USC 24(h)"),
    (" of the 1986 Code", "26 USC 24(h)"),
    (" of title 26 of the United States Code", "26 USC 24(h)"),
    (" of the Affordable Care Act (Public Law 111-148)", "publiclaw:PL111-148")])
def test_a_header_with_another_name_for_its_law_is_not_held(words, target):
    text = _TAX + _references("title", _SSA) + "Section 24(h)" + words + _EDIT
    assert _targets(text) == [(target, "")]


def test_a_prefixed_header_of_such_code_is_not_held():
    # The parser reads prefixed headers first, so none has set the title yet.
    text = (_TAX + _references("title", _SSA) + f"Section 1402(a) of the {_CODE}" + _EDIT
            + "Paragraph (2) of section 3121(b) of such Code" + _EDIT)
    assert _targets(text) == [("26 USC 3121(b)(2)", ""), ("26 USC 1402(a)", "")]


@pytest.mark.parametrize("law", ["such Code", "title 26 of the United States Code"])
def test_a_clause_with_another_name_for_the_tax_code_holds_nothing(law):
    text = _TAX + _references("title", _SSA).replace(f"the {_SSA}", law) + _BARE24
    assert _targets(text) == [_FREE]


@pytest.mark.parametrize("words", ["", ", relating to exclusions,"])
def test_such_code_after_a_held_header_is_not_an_earlier_title(words):
    text = (_TAX + _references("title", _SSA) + "Section 223(d) (42 U.S.C. 423(d))" + _EDIT
            + "Section 1862(a)" + words + _EDIT + "Section 24(h) of such Code" + _EDIT)
    assert _targets(text) == [("42 USC 423(d)", ""), ("unscoped:1862(a)", _NOT_TAX), ("26 USC 24(h)", "")]


@pytest.mark.parametrize("section", ["106", "4973", "4975", "56(g)(4)(B)"])
def test_such_code_skips_an_intervening_usc_citation(section):
    # Public Law 108-173, title XII, in miniature.
    text = (_TAX + "Section 10 (21 U.S.C. 10)" + _EDIT
            + f"Section {section} of such Code" + _EDIT)
    assert _targets(text) == [("21 USC 10", ""), (f"26 USC {section}", "")]


def test_such_code_uses_the_last_full_name_in_text_order():
    text = ("Section 10 of title 38, United States Code" + _EDIT
            + "Section 11 (21 U.S.C. 11)" + _EDIT
            + "Section 12 of such Code" + _EDIT
            + "Section 13 of the Internal Revenue\nCode" + _EDIT
            + "Section 14 (21 U.S.C. 14)" + _EDIT
            + "Section 24(h) of SUCH CODE" + _EDIT)
    assert _targets(text) == [
        ("38 USC 10", ""), ("21 USC 11", ""), ("38 USC 12", ""),
        ("26 USC 13", ""), ("21 USC 14", ""), _FREE,
    ]


def test_such_code_keeps_the_chain_until_a_code_is_named():
    text = ("Section 10 (21 U.S.C. 10)" + _EDIT + "Section 11 of such Code" + _EDIT
            + _TAX + "Section 12 of such title" + _EDIT
            + "Section 13 of such Code (38 U.S.C. 13)" + _EDIT
            + "Section 14 of such Act" + _EDIT)
    assert [b.target for b in parse_bill_amendments(text)] == [
        "21 USC 10", "21 USC 11", "21 USC 12", "38 USC 13", "unscoped:14",
    ]


def test_prefixed_such_code_uses_only_earlier_text():
    text = ("Section 10 of title 38, United States Code" + _EDIT
            + "The following rules apply.\n" * 15
            + "Subsection (a) of section 12 of such Code" + _EDIT + _TAX)
    assert _targets(text) == [("38 USC 12(a)", ""), ("38 USC 10", "")]
