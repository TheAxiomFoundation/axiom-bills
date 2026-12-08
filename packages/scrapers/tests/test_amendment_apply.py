"""Applier tests — verifies that AmendmentBlock ops correctly transform a
synthetic corpus body. Real-bill end-to-end tests live in the API.
"""
from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from axiom_bills._common import amendment_blocks
from axiom_bills._common.amendment_blocks import (
    AmendmentBlock,
    Op,
    apply_block,
    apply_op,
    parse_bill_amendments,
)
from axiom_bills._common.amendments import slice_subsection


SECTION_213 = (
    "(a) Allowance of deduction There shall be allowed as a deduction "
    "the expenses paid during the taxable year, to the extent such "
    "expenses exceed 7.5 percent of adjusted gross income.\n\n"
    "(b) Limitation with respect to medicine and drugs An amount paid "
    "during the taxable year for medicine or a drug shall be taken into "
    "account under subsection (a) only if such medicine or drug is a "
    "prescribed drug or is insulin.\n\n"
    "(c) Special rule for decedents (1) Treatment of expenses paid "
    "after death For purposes of subsection (a). (2) Limitation "
    "Paragraph (1) shall not apply if the amount paid is allowable.\n\n"
    "(d) Definitions (1) The term \"medical care\" means amounts paid.\n\n"
    "(e) Exclusion of amounts allowed for care of certain dependents."
)


def _slice(body, citation):
    return slice_subsection(body, citation)


def test_apply_strike_insert_to_subsection():
    bill = (
        "Section 213 of the Internal Revenue Code (26 U.S.C. 213) is amended "
        "by striking ``7.5 percent'' and inserting ``5 percent''.\n"
    )
    block = parse_bill_amendments(bill)[0]
    result = apply_block(block, SECTION_213, _slice)
    assert len(result.applied) == 1
    assert not result.unapplied
    assert "5 percent" in result.after_text
    assert "7.5 percent" not in result.after_text


@pytest.mark.parametrize(
    "bill, body_is_exact",
    [
        (
            "Paragraph (1) of section 101 of the Example Act (26 U.S.C. 32 note) "
            "is amended by striking ``old rate''.",
            False,
        ),
        (
            "Section 101 of the Example Act (26 U.S.C. 32 note) is amended--\n"
            "    (1) in paragraph (1), by striking ``old rate''.",
            True,
        ),
    ],
    ids=("ancestor-block", "nested-operation"),
)
def test_note_level_strike_does_not_apply_to_paragraphs_under_subsections(bill, body_is_exact):
    body = (
        "(a) First subsection.—(1) The old rate applies.\n\n"
        "(b) Second subsection.—(1) The old rate applies."
    )
    (block,) = parse_bill_amendments(bill)
    assert [op.target for op in block.operations] == ["26 USC 32 note(1)"]

    result = apply_block(block, body, _slice, body_is_exact=body_is_exact)

    assert result.applied == []
    assert len(result.unapplied) == 1
    assert result.before_text == result.after_text == body


@pytest.mark.parametrize("provenance", ["corpus"])
def test_note_strike_records_the_scope_of_a_located_block(provenance):
    body = "(1) The old rate applies.\n\n(2) The old rate applies."
    (block,) = parse_bill_amendments(
        "Paragraph (1) of section 101 of the Example Act (26 U.S.C. 32 note) "
        "is amended by striking ``old rate'' and inserting ``new rate''."
    )
    rows = {block.target: "(1) The old rate applies."} if provenance == "corpus" else {}

    result = apply_block(
        block, body, _slice, resolve_scope=_corpus(rows), body_is_exact=False,
        body_scope_path="us/statute/26/32/note",
    )

    assert [op.scope_source for op in result.applied] == [provenance]
    assert [op.scope_path for op in result.applied] == ["us/statute/26/32/note/1"]
    assert result.after_text.strip() == "(1) The new rate applies."


@pytest.mark.parametrize("verb", ["", " and inserting ``$750''"])
def test_child_note_strike_without_located_scope_leaves_sibling_intact(verb):
    bill = (
        "Section 101 of the Example Act (26 U.S.C. 32 note) is amended--\n"
        "    (1) in subsection (a)--\n"
        f"        (A) in paragraph (1), by striking ``$600''{verb}."
    )
    body = "(a) This is the first subsection.\n\n(b) Existing amount is $600."
    (block,) = parse_bill_amendments(bill)
    assert [op.target for op in block.operations] == ["26 USC 32 note(a)(1)"]

    result = apply_block(block, body, _slice)

    assert result.applied == []
    assert len(result.unapplied) == 1
    assert "couldn't locate" in result.unapplied[0][1]
    assert result.after_text == body


@pytest.mark.parametrize("sibling", ["b-1", "aa", "2A"])
@pytest.mark.parametrize("route", ["ancestor-block", "nested-operation"])
def test_note_marker_fallback_is_disabled_for_sibling_boundaries(monkeypatch, sibling, route):
    body = (
        "(a) Primary provision.—(1) The new rate applies.\n\n"
        f"({sibling}) Other subsection.—The old rate applies."
    )
    if route == "ancestor-block":
        bill = (
            "Section 101 of the Example Act (26 U.S.C. 32 note(a)(1)) "
            "is amended by striking ``old rate''."
        )
    else:
        bill = (
            "Section 101 of the Example Act (26 U.S.C. 32 note) is amended--\n"
            "    (1) in subsection (a)--\n"
            "        (A) in paragraph (1), by striking ``old rate''."
        )
    (block,) = parse_bill_amendments(bill)
    assert [op.target for op in block.operations] == ["26 USC 32 note(a)(1)"]

    calls = []

    def spy(body, citation):
        calls.append(citation)
        return slice_subsection(body, citation)

    def spy_op(citation, body):
        sliced, offsets = spy(body, citation)
        return (sliced, offsets) if sliced and offsets else None

    monkeypatch.setattr(amendment_blocks, "_slice_for", spy_op)
    result = apply_block(block, body, spy, body_is_exact=route == "nested-operation")

    assert result.applied == []
    assert result.before_text == result.after_text == body
    assert len(result.unapplied) == 1
    assert result.unapplied[0][1]
    assert result.notes
    assert not calls


@pytest.mark.parametrize("target", ["26 USC 32 note(1)", "26 USC 32 note"])
def test_unique_needle_is_not_note_scope_proof(target):
    body = "(2) Existing amount is $600."
    child = "26 USC 32 note(1)"
    block = AmendmentBlock(target=target, operations=[Op(kind="strike", target=child, needle="$600")])
    result = apply_block(block, body, _slice, body_is_exact=target != child)

    assert result.applied == []
    assert result.after_text == body
    assert result.notes


@pytest.mark.parametrize("copies", [1, 2], ids=["unique", "duplicate"])
@given(amount=st.integers(min_value=1, max_value=999))
def test_duplicate_note_child_rows_do_not_prove_a_location(copies, amount):
    row = f"Shared eligibility starts at ${amount}."
    body = "\n\n".join(f"({label}) {row}" for label in range(1, copies + 1))
    child = "26 USC 32 note(1)"
    block = AmendmentBlock(
        target="26 USC 32 note",
        operations=[Op(kind="strike-insert", target=child, needle=row, payload="Revised eligibility.")],
    )
    result = apply_block(block, body, _slice, resolve_scope=_corpus({child: row}))

    if copies == 1:
        assert [op.scope_path for op in result.applied] == ["us/statute/26/32/note/1"]
        assert result.after_text == "(1) Revised eligibility."
        assert not result.unapplied
    else:
        assert result.applied == []
        assert result.after_text == body
        assert result.notes


@pytest.mark.parametrize("route", ["nested-operation", "ancestor-block", "direct-operation"])
@given(labels=st.permutations(("a", "b-1", "aa", "2A")))
def test_exact_note_row_requires_its_own_label_boundary(route, labels):
    wanted, sibling, *_ = labels
    parent = "26 USC 32 note"
    target = f"{parent}({wanted})"
    body = f"({wanted}) Another provision.\n\n({sibling}) The old rate applies."
    op = Op(kind="strike-insert", target=target, needle="old rate", payload="new rate")
    resolve_scope = _corpus({target: "The old rate applies."})

    if route == "direct-operation":
        after, applied, reason = apply_op(op, body, parent, resolve_scope=resolve_scope)
        assert after == body
        assert not applied
        assert reason
    else:
        exact = route == "nested-operation"
        block = AmendmentBlock(target=parent if exact else target, operations=[op])
        result = apply_block(
            block, body, _slice, resolve_scope=resolve_scope, body_is_exact=exact,
            body_scope_path="us/statute/26/32/note",
        )
        assert result.after_text == result.before_text == body
        assert not result.applied
        assert result.unapplied[0][1]
        assert result.notes
    assert op.scope_path is None


def test_subsequent_note_child_edit_stays_at_original_verified_location():
    parent = "26 USC 32 note"
    child, sibling = parent + "(1)", parent + "(2)"
    # The second edit cannot find the original corpus child row after
    # the first edit changes its text.
    body = "(1) Eligible amount $600.\n\n(2) Other amount $600."
    block = AmendmentBlock(
        target=parent,
        operations=[
            Op(kind="strike-insert", target=child, needle="$600", payload="$75,000"),
            Op(kind="strike-insert", target=child, needle="$75,000", payload="$800"),
            Op(kind="strike-insert", target=sibling, needle="$600", payload="$900"),
        ],
    )
    result = apply_block(
        block, body, _slice,
        resolve_scope=_corpus({child: "Eligible amount $600.", sibling: "Other amount $600."}),
    )

    assert result.after_text == "(1) Eligible amount $800.\n\n(2) Other amount $900."
    assert [op.scope_source for op in result.applied] == ["corpus"] * 3
    assert [op.scope_path for op in result.applied] == [
        "us/statute/26/32/note/1", "us/statute/26/32/note/1", "us/statute/26/32/note/2",
    ]
    assert not result.unapplied


def test_apply_lizard_pattern_scope_narrowed():
    bill = (
        "Section 213(c) of the Internal Revenue Code (26 U.S.C. 213(c)) "
        "is amended--\n"
        "    (1) in paragraph (1), by striking ``Treatment of expenses paid "
        "after death'' and inserting ``Estate medical expenses''; and\n"
        "    (2) by adding at the end the following: "
        "``(3) Extra rule for medical estates.''.\n"
    )
    block = parse_bill_amendments(bill)[0]
    result = apply_block(block, SECTION_213, _slice)
    assert len(result.applied) == 2
    assert "Estate medical expenses" in result.after_text
    assert "Treatment of expenses paid after death" not in result.after_text
    assert "(3) Extra rule for medical estates" in result.after_text


def test_apply_repeal_subsection():
    bill = (
        "Section 213 of such Code (26 U.S.C. 213) is amended by repealing "
        "subsection (b)."
    )
    block = parse_bill_amendments(bill)[0]
    result = apply_block(block, SECTION_213, _slice)
    assert len(result.applied) == 1
    # The (b) subsection text should be replaced
    assert "(b) Limitation with respect to medicine" not in result.after_text


def test_apply_insert_after():
    bill = (
        "Section 213 of such Code (26 U.S.C. 213) is amended by inserting "
        "after ``insulin'' the following: ``or eligible long-term care premiums''."
    )
    block = parse_bill_amendments(bill)[0]
    result = apply_block(block, SECTION_213, _slice)
    assert len(result.applied) == 1
    assert "insulin or eligible long-term care premiums" in result.after_text


def test_apply_unparsed_op_records_note():
    """Redesignate is recognized by the parser but not yet auto-applied —
    should land in `unapplied` with a clear note, not silently drop."""
    bill = (
        "Section 213 of such Code (26 U.S.C. 213) is amended by redesignating "
        "subsection (b) as subsection (f)."
    )
    block = parse_bill_amendments(bill)[0]
    result = apply_block(block, SECTION_213, _slice)
    assert result.applied == []
    assert len(result.unapplied) == 1
    _, note = result.unapplied[0]
    assert "redesignate" in note


# ────────────────────────────────────────────────────────────────────
#  H.R.5366 regression — "the stard deduction"
#
#  The bill said "by striking ``and'' at the end of paragraph (6)".
#  The scope qualifier trails the operand instead of leading it, so the
#  op kept the whole-subsection target, and an unbounded substring
#  replace struck the first "and" in the section — the one inside
#  "standard deduction".
# ────────────────────────────────────────────────────────────────────

SECTION_63B = (
    "(b) Individuals who do not itemize their deductions.—In the case of "
    "an individual who does not elect to itemize his deductions for the "
    "taxable year, for purposes of this subtitle, the term “taxable "
    "income” means adjusted gross income, minus— (1) the standard "
    "deduction, (2) the deduction for personal exemptions provided in "
    "section 151, (3) the deduction provided in section 199A, (6) the "
    "deduction for seniors, and (7) the deduction for tips."
)

_HR5366 = (
    "Section 63(b) of the Internal Revenue Code of 1986 (26 U.S.C. 63(b)) "
    "is amended--\n"
    "            (1) by striking ``and'' at the end of paragraph (6);\n"
)


def test_trailing_scope_qualifier_narrows_the_op_target():
    block = parse_bill_amendments(_HR5366)[0]
    op = block.operations[0]
    assert op.target == "26 USC 63(b)(6)"
    assert op.at_end is True


def test_striking_and_does_not_corrupt_standard_deduction():
    block = parse_bill_amendments(_HR5366)[0]
    result = apply_block(block, SECTION_63B, _slice)
    assert "stard" not in result.after_text
    assert "the standard deduction" in result.after_text
    # The conjunction closing paragraph (6) is the one that goes.
    assert "for seniors, and" not in result.after_text
    assert "(7) the deduction for tips" in result.after_text


def test_leading_and_trailing_scope_forms_agree():
    leading = (
        "Section 63(b) of the Internal Revenue Code of 1986 "
        "(26 U.S.C. 63(b)) is amended--\n"
        "            (1) in paragraph (6), by striking ``and'' at the end;\n"
    )
    a = apply_block(parse_bill_amendments(_HR5366)[0], SECTION_63B, _slice)
    b = apply_block(parse_bill_amendments(leading)[0], SECTION_63B, _slice)
    assert a.after_text == b.after_text


def test_bare_word_needle_never_matches_inside_a_word():
    """Even with no scope at all, "and" must not hit "standard"."""
    bill = (
        "Section 63(b) of the Internal Revenue Code of 1986 "
        "(26 U.S.C. 63(b)) is amended by striking ``and''.\n"
    )
    block = parse_bill_amendments(bill)[0]
    result = apply_block(block, SECTION_63B, _slice)
    assert "stard" not in (result.after_text or "")


def test_ambiguous_unscoped_needle_is_declined_not_guessed():
    """"deduction" appears many times; striking it unscoped is a coin
    flip, so the op is reported unapplied with a reason."""
    bill = (
        "Section 63(b) of the Internal Revenue Code of 1986 "
        "(26 U.S.C. 63(b)) is amended by striking ``deduction''.\n"
    )
    block = parse_bill_amendments(bill)[0]
    result = apply_block(block, SECTION_63B, _slice)
    assert not result.applied
    assert len(result.unapplied) == 1
    assert "ambiguous" in result.unapplied[0][1]
    assert result.after_text == SECTION_63B


def test_specific_needle_still_applies_unscoped():
    """The guard is for short function words — a distinctive phrase
    still applies on its first match, as before."""
    bill = (
        "Section 63(b) of the Internal Revenue Code of 1986 "
        "(26 U.S.C. 63(b)) is amended by striking ``the deduction for "
        "seniors'' and inserting ``the senior allowance''.\n"
    )
    block = parse_bill_amendments(bill)[0]
    result = apply_block(block, SECTION_63B, _slice)
    assert len(result.applied) == 1
    assert "the senior allowance" in result.after_text
    assert "the deduction for seniors" not in result.after_text


# ────────────────────────────────────────────────────────────────────
#  Corpus-first scope resolution
#
#  axiom-corpus stores subsections and paragraphs as addressable rows
#  (us/statute/26/63/b/6), so an op's scope is a lookup rather than a
#  structure to re-derive from prose. Marker heuristics stay as the
#  fallback for subparagraph and deeper, tagged so nothing downstream
#  mistakes a heuristic scope for a verified one.
# ────────────────────────────────────────────────────────────────────

# The real corpus text of 26 USC 63(b) and its paragraph (6).
CORPUS_63B_ROW = (
    "In the case of an individual who does not elect to itemize his "
    "deductions for the taxable year, for purposes of this subtitle, the "
    "term “taxable income” means adjusted gross income, minus— the "
    "standard deduction, the deduction for personal exemptions provided "
    "in section 151, any deduction provided in section 199A, the "
    "deduction provided in section 225 and, so much of the deduction "
    "allowed by section 163(a) as does not exceed the amount."
)
CORPUS_63B6_ROW = "the deduction provided in section 225 and"


def _corpus(rows):
    return lambda citation: rows.get(citation)


def test_scope_comes_from_the_corpus_row_when_one_exists():
    bill = (
        "Section 63(b) of the Internal Revenue Code of 1986 "
        "(26 U.S.C. 63(b)) is amended by striking ``and'' at the end of "
        "paragraph (6).\n"
    )
    block = parse_bill_amendments(bill)[0]
    result = apply_block(
        block, CORPUS_63B_ROW, _slice,
        resolve_scope=_corpus({"26 USC 63(b)(6)": CORPUS_63B6_ROW}),
    )
    assert len(result.applied) == 1
    assert result.applied[0].scope_source == "corpus"
    assert "the standard deduction" in result.after_text
    assert "section 225 and," not in result.after_text


def test_corpus_scope_beats_the_marker_heuristics():
    """Paragraph (6) is invisible to the slicer here — the markers were
    dropped when corpus flattened the subsection to one line — but the
    corpus row addresses it directly."""
    block = parse_bill_amendments(
        "Section 63(b) of the Internal Revenue Code of 1986 "
        "(26 U.S.C. 63(b)) is amended by striking ``and'' at the end of "
        "paragraph (6).\n"
    )[0]
    assert slice_subsection(CORPUS_63B_ROW, "26 USC 63(b)(6)")[0] is None
    result = apply_block(
        block, CORPUS_63B_ROW, _slice,
        resolve_scope=_corpus({"26 USC 63(b)(6)": CORPUS_63B6_ROW}),
    )
    assert [o.scope_source for o in result.applied] == ["corpus"]


def test_ambiguous_corpus_text_is_not_used_as_a_scope():
    """If the corpus row's text appears twice in the parent we cannot say
    which copy the amendment means."""
    doubled = CORPUS_63B6_ROW + " and also " + CORPUS_63B6_ROW
    block = parse_bill_amendments(
        "Section 63(b) of the Internal Revenue Code of 1986 "
        "(26 U.S.C. 63(b)) is amended by striking ``225'' at the end of "
        "paragraph (6).\n"
    )[0]
    result = apply_block(
        block, doubled, _slice,
        resolve_scope=_corpus({"26 USC 63(b)(6)": CORPUS_63B6_ROW}),
    )
    # Falls through to the unscoped rule, which declines: two matches.
    assert not result.applied
    assert result.unapplied


def test_deep_target_falls_back_to_slicing_and_is_flagged():
    """Corpus has no row at subparagraph depth, so the marker heuristics
    still run — but the op records that its scope was heuristic."""
    block = parse_bill_amendments(
        "Section 213(c) of the Internal Revenue Code (26 U.S.C. 213(c)) "
        "is amended--\n"
        "    (1) in paragraph (2), by striking ``allowable'' and "
        "inserting ``deductible''.\n"
    )[0]
    result = apply_block(block, SECTION_213, _slice, resolve_scope=_corpus({}))
    assert len(result.applied) == 1
    assert result.applied[0].scope_source == "sliced"
    assert "the amount paid is deductible" in result.after_text


_STRIKE_63B = (
    "Section 63(b) of the Internal Revenue Code of 1986 "
    "(26 U.S.C. 63(b)) is amended by striking ``the standard "
    "deduction'' and inserting ``the basic allowance''.\n"
)


def test_ancestor_body_never_edits_a_sibling_subsection():
    """Corpus fell back to the enclosing section. The needle occurs
    exactly once — but in subsection (a), which the bill never named.
    Whether we narrow to (b) or decline, (a) must not be touched."""
    enclosing = (
        "(a) General rule. The taxpayer shall reduce the standard "
        "deduction by such amount, as described in section 151, "
        "(b) Special rule. No reduction applies."
    )
    block = parse_bill_amendments(_STRIKE_63B)[0]
    result = apply_block(block, enclosing, _slice, body_is_exact=False)
    assert not result.applied
    # Scope now narrows to (b) correctly, so the honest reason is that
    # the needle isn't in (b) — not that we couldn't find (b).
    assert "needle not found" in result.unapplied[0][1]
    assert result.before_text == "(b) Special rule. No reduction applies."
    assert result.after_text == result.before_text
    assert "basic allowance" not in result.after_text


def test_undelimitable_ancestor_scope_is_declined():
    """When the block's own text genuinely can't be located in the
    enclosing body, a unique needle match is still not evidence that it
    sits in the named subsection. Decline rather than guess."""
    enclosing = (
        "The taxpayer shall reduce the standard deduction by such "
        "amount as the Secretary prescribes by regulation."
    )
    block = parse_bill_amendments(_STRIKE_63B)[0]
    result = apply_block(block, enclosing, _slice, body_is_exact=False)
    assert not result.applied
    assert "cannot delimit" in result.unapplied[0][1]
    assert result.after_text == enclosing
