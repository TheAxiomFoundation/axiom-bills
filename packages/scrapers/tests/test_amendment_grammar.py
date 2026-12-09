"""Additional amendment-grammar coverage tests.

S.268 "Saving American Workers' Benefits" exposed grammar we hadn't
seen: "Subsection (X) of section Y is amended", and "by striking
paragraph (N)" as a structural strike. These tests pin both.
"""
from __future__ import annotations

import pytest
from axiom_bills._common.amendment_blocks import (
    _ACT_RE,
    MALFORMED_SUBDIVISION,
    TITLE_CONTEXT_AFTER_NOTE,
    apply_block,
    parse_bill_amendments,
)
from axiom_bills._common.citation_scope import NOTE_EDIT_REVIEW_REASON
from axiom_bills._common.corpus_client import citation_to_path
from hypothesis import example, given, settings
from hypothesis import strategies as st


def _assert_marked(block, reason):
    assert reason in (block.scope_review or "")
    body = "Synthetic text with X, old rate and C."
    result = apply_block(block, body, lambda *_: None)
    assert result.applied == []
    assert result.after_text == body
    assert result.unapplied == [(op, block.scope_review) for op in block.operations]


def _assert_note_review(block, note_target):
    assert block.review_target == note_target
    _assert_marked(block, NOTE_EDIT_REVIEW_REASON)


def test_subsection_of_section_header():
    text = (
        "Subsection (e) of section 24 of the Internal Revenue Code of 1986 "
        "is amended to read as follows: ``(e) New rule.''.\n"
    )
    blocks = parse_bill_amendments(text)
    assert len(blocks) == 1
    assert blocks[0].target == "26 USC 24(e)"


def test_subparagraph_of_section_with_subs():
    text = (
        "Subparagraph (I) of section 6213(g)(2) of the Internal Revenue "
        "Code of 1986 is amended by striking ``TIN'' and inserting "
        "``social security number''."
    )
    blocks = parse_bill_amendments(text)
    assert len(blocks) == 1
    assert blocks[0].target == "26 USC 6213(g)(2)(I)"
    assert blocks[0].operations[0].kind == "strike-insert"


def test_paragraph_of_subsection_of_section():
    text = (
        "Paragraph (1) of subsection (b) of section 24 of the Internal "
        "Revenue Code of 1986 is amended by striking ``X'' and inserting ``Y''."
    )
    blocks = parse_bill_amendments(text)
    assert blocks[0].target == "26 USC 24(b)(1)"


def test_strike_structural_paragraph():
    """`by striking paragraph (7)` should be parsed as repeal of (7)."""
    text = (
        "Subsection (h) of section 24 of the Internal Revenue Code of 1986 "
        "is amended by striking paragraph (7)."
    )
    block = parse_bill_amendments(text)[0]
    assert block.target == "26 USC 24(h)"
    assert len(block.operations) == 1
    op = block.operations[0]
    assert op.kind == "repeal"
    assert op.target == "26 USC 24(h)(7)"


def test_no_duplicate_blocks_for_prefixed_and_bare():
    """If we match a prefixed header, the bare regex shouldn't ALSO
    match its inner 'section X' substring as a separate block."""
    text = (
        "Subsection (e) of section 24 of the Internal Revenue Code of 1986 "
        "is amended to read as follows: ``(e) New rule.''.\n"
    )
    blocks = parse_bill_amendments(text)
    assert len(blocks) == 1


def test_strike_period_at_end_and_insert():
    text = (
        "Amendment of the Internal Revenue Code of 1986.\n"
        "Section 213(d)(1) of such Code is amended by striking the period "
        "at the end and inserting ``, and for medical conditions described "
        "in subsection (e).''."
    )
    block = parse_bill_amendments(text)[0]
    assert block.target == "26 USC 213(d)(1)"
    assert any(o.kind == "strike-insert" and o.needle == "." for o in block.operations)


def test_insert_before_punctuation():
    text = (
        "Amendment of the Internal Revenue Code of 1986.\n"
        "Section 213(d)(1)(D) of such Code is amended by inserting before "
        "the period at the end ``, including dental care''."
    )
    block = parse_bill_amendments(text)[0]
    op = block.operations[0]
    assert op.kind == "strike-insert"
    assert op.needle == "."
    assert "dental care" in op.payload


def test_add_literal_and_at_end():
    text = (
        "Amendment of the Internal Revenue Code of 1986.\n"
        "Section 213(d)(1)(B) of such Code is amended by adding ``and'' at the end."
    )
    op = parse_bill_amendments(text)[0].operations[0]
    assert op.kind == "add-end"
    assert op.payload == "and"


def test_strike_multiple_structural_elements():
    text = (
        "Amendment of the Internal Revenue Code of 1986.\n"
        "Section 213(d) of such Code is amended by striking paragraphs "
        "(7), (8), and (9)."
    )
    ops = parse_bill_amendments(text)[0].operations
    repealed_targets = {o.target for o in ops if o.kind == "repeal"}
    assert repealed_targets == {"26 USC 213(d)(7)", "26 USC 213(d)(8)", "26 USC 213(d)(9)"}


def test_insert_after_structural_anchor():
    text = (
        "Amendment of the Internal Revenue Code of 1986.\n"
        "Section 213(d) of such Code is amended by inserting after "
        "subparagraph (D) the following: ``(E) New rule.''."
    )
    block = parse_bill_amendments(text)[0]
    op = block.operations[0]
    assert op.kind == "insert-after"
    assert op.anchor == "(D)"
    assert "New rule" in op.payload


def test_chain_reference_of_such_title():
    """Second block uses 'of such title' to inherit title from first."""
    text = (
        "Section 1703A of title 38, United States Code, is amended by "
        "striking ``A''.\n"
        "Section 1832(b)(4) of such title is amended by striking ``X'' "
        "and inserting ``Y''.\n"
    )
    blocks = parse_bill_amendments(text)
    assert len(blocks) == 2
    assert blocks[0].target == "38 USC 1703A"
    assert blocks[1].target == "38 USC 1832(b)(4)"


def test_chain_reference_of_such_code():
    """Second block uses 'of such Code' after first established IRC."""
    text = (
        "Section 24 of the Internal Revenue Code of 1986 is amended by "
        "striking ``A''.\n"
        "Section 25 of such Code is amended by striking ``X''.\n"
    )
    blocks = parse_bill_amendments(text)
    assert blocks[0].target == "26 USC 24"
    assert blocks[1].target == "26 USC 25"


@pytest.mark.parametrize(("heading", "title"), [
    ("Amendment of the Internal Revenue Code of 1986.\n", "26"),
    ("Amendment of title 38, United States Code.\n", "38"),
    ("Amendments to title 26, United States Code, and title 38, United States Code.\n", None),
    ("", None),
])
@settings(deadline=None)
@given(prior_title=st.integers(1, 25), prior_context=st.booleans())
@example(prior_title=7, prior_context=False)
def test_note_does_not_inherit_an_unrelated_chain_title(heading, title, prior_title, prior_context):
    preamble = "Amendment of the Internal Revenue Code of 1986.\n" if prior_context else ""
    text = (
        preamble
        + f"Section 12 of title {prior_title}, United States Code, is amended by striking ``A''.\n"
        "Section 101 of the Example Act (26 U.S.C. 32 note) is amended by striking ``B''.\n"
        + heading
        + "Section 33 of such title is amended by striking ``C''."
    )
    first, note, chained = parse_bill_amendments(text)
    assert first.target == f"{prior_title} USC 12"
    assert note.target == "26 USC 32"
    _assert_note_review(note, "26 USC 32 note")
    # A chain after a note fails closed, whatever title a heading names
    # (`title`); main's chain read the note's Title 26 here.
    del title
    assert chained.target == "26 USC 33"
    assert [(op.target, op.needle) for op in chained.operations] == [("26 USC 33", "C")]
    _assert_marked(chained, TITLE_CONTEXT_AFTER_NOTE)


def test_unresolved_note_does_not_preserve_chain_title():
    text = (
        "Section 12 of title 7, United States Code, is amended by striking ``A''.\n"
        "Section 101(a) of the Example Act (26 U.S.C. 32 note) is amended by striking ``B''.\n"
        "Section 33 of such title is amended by striking ``C''."
    )
    first, note, chained = parse_bill_amendments(text)
    assert first.target == "7 USC 12"
    assert note.target == "26 USC 32"
    assert [op.target for op in note.operations] == [note.target]
    _assert_note_review(note, "26 USC 32 note")
    assert chained.target == "26 USC 33"
    assert [(op.target, op.needle) for op in chained.operations] == [("26 USC 33", "C")]
    _assert_marked(chained, TITLE_CONTEXT_AFTER_NOTE)


@pytest.mark.parametrize(("prefix", "spacer", "targets", "operations"), [
    (
        "Section", "",
        ["7 USC 12", "26 USC 32", "26 USC 33"],
        [("7 USC 12", "first"), ("26 USC 32", "second"), ("26 USC 33", "third")],
    ),
    # Main's order puts prefixed headers first, and its proximity
    # suppression drops a bare header within 300 characters of one.
    (
        "Subsection (a) of Section", "",
        ["26 USC 32", "7 USC 12"],
        [("26 USC 32", "second"), ("7 USC 12", "first")],
    ),
    (
        "Subsection (a) of Section",
        "The demonstration heading establishes the Code context.\n" * 6,
        ["26 USC 32", "7 USC 12", "7 USC 33"],
        [("26 USC 32", "second"), ("7 USC 12", "first"), ("7 USC 33", "third")],
    ),
])
def test_note_headers_keep_main_order_and_fail_closed_chains(prefix, spacer, targets, operations):
    text = (
        "Section 12 of title 7, United States Code, is amended by striking ``first''.\n"
        f"{prefix} 101 of the Example Act (26 U.S.C. 32 note) "
        "is amended by striking ``second''.\n"
        "Amendment of title 26, United States Code.\n"
        + spacer
        + "Section 33 of such title is amended by striking ``third''."
    )
    blocks = parse_bill_amendments(text)
    assert [block.target for block in blocks] == targets
    assert [(op.target, op.needle) for block in blocks for op in block.operations] == operations
    _assert_note_review(
        next(block for block in blocks if block.target == "26 USC 32"),
        "26 USC 32 note" if prefix == "Section" else "26 USC 32 note(a)",
    )
    for block in blocks:
        if block.target.endswith(" USC 33"):
            _assert_marked(block, TITLE_CONTEXT_AFTER_NOTE)


def test_overlapping_note_headers_stay_review_only():
    text = (
        "Section 12 concerns the revision that follows.\n"
        "Subsection (a) of section 101 of the Example Act (26 U.S.C. 32 note) "
        "is amended by striking ``old rate''."
    )
    # Main finds both the prefixed header and an overlapping bare one;
    # removing that duplicate is grammar work for the follow-up PR. Both
    # cite the note, so both operations wait for review.
    prefixed, bare = parse_bill_amendments(text)
    assert prefixed.raw.startswith("Subsection (a)")
    assert [op.target for op in prefixed.operations] == ["26 USC 32"]
    _assert_note_review(prefixed, "26 USC 32 note(a)")
    assert bare.raw.startswith("Section 12")
    assert [op.target for op in bare.operations] == ["26 USC 32"]
    _assert_note_review(bare, "26 USC 32 note")


@pytest.mark.parametrize("caption", ["relating to the earned income credit", "earned income credit", "bad label"])
def test_codified_captions_keep_section_scope(caption):
    text = (
        f"Section 32 ({caption}) of the Internal Revenue Code of 1986 "
        "is amended by striking ``old rate'' and inserting ``new rate''."
    )
    block, = parse_bill_amendments(text)
    op, = block.operations
    assert (op.target, op.kind, op.needle, op.payload) == (
        "26 USC 32", "strike-insert", "old rate", "new rate"
    )


@pytest.mark.parametrize("header", [
    "Subsection () of Section 101 of the Example Act (26 U.S.C. 32 note)",
    "Section 101 (26 U.S.C. 32 note) (a b)",
    "Section 101 (26 U.S.C. 32 note) (relating to the special credit) (a b)",
])
def test_malformed_note_header_records_a_review_operation(header):
    block, = parse_bill_amendments(header + " is amended by striking ``old rate''.")
    op, = block.operations
    assert (op.target, op.kind, op.needle) == ("26 USC 32", "strike", "old rate")
    _assert_note_review(block, "26 USC 32 note")


@pytest.mark.parametrize("header", [
    "Section 101 (unfinished subdivision of the Example Act (26 U.S.C. 32 note)",
    "Section 101 of the Example Act (26 U.S.C. 32 note",
    "Section 32 note of title 26, United States Code,",
    "Section 32 note of the Internal Revenue Code of 1986",
    "Section 32 (a b) note of title 26, United States Code,",
    "Section 101 of the Example Act (7 U.S.C. 40, and 26 U.S.C. 32 note)",
])
def test_note_citation_survives_unbalanced_or_mixed_header(header):
    block, = parse_bill_amendments(header + " is amended by striking ``old rate''.")
    assert [op.target for op in block.operations] == [block.target]
    _assert_note_review(block, "26 USC 32 note")


def test_multi_letter_hyphenated_section():
    """Title 42 sections like 300hh-14 have 2-3 letters before hyphen."""
    text = (
        "Section 709(a)(7) of the Security and Accountability for Every "
        "Port Act of 2006 (42 U.S.C. 300hh-14(a)(7)) is amended by "
        "striking ``X''."
    )
    block = parse_bill_amendments(text)[0]
    assert block.target == "42 USC 300hh-14(a)(7)"


def test_usc_paren_with_sec_prefix():
    """'(6 U.S.C. Sec. 279(b)(2))' has 'Sec.' between USC and number."""
    text = (
        "Section 462(b)(2) of the Homeland Security Act of 2002 "
        "(6 U.S.C. Sec. 279(b)(2)) is amended by striking ``X''."
    )
    block = parse_bill_amendments(text)[0]
    assert block.target == "6 USC 279(b)(2)"


def test_title_n_united_states_code_direct():
    """Bills referencing uncodified titles directly: 'of title 10, United States Code'."""
    text = (
        "Section 2704 of title 10, United States Code, is amended by "
        "striking subsection (f)."
    )
    block = parse_bill_amendments(text)[0]
    assert block.target == "10 USC 2704"
    op = block.operations[0]
    assert op.kind == "repeal"
    assert op.target == "10 USC 2704(f)"


def test_hyphenated_usc_section():
    text = (
        "Section 2201(e) of the Water Infrastructure Improvements for the "
        "Nation Act (42 U.S.C. 300j-12(e)) is amended by striking ``X'' "
        "and inserting ``Y''."
    )
    block = parse_bill_amendments(text)[0]
    assert block.target == "42 USC 300j-12(e)"
    assert block.operations[0].target == block.target


def test_hyphenated_usc_note_section():
    text = (
        "Section 2201 (e) of the Water Infrastructure Improvements for the "
        "Nation Act (42 U.S.C. 300j-12 note(e)) is amended by striking ``X'' "
        "and inserting ``Y''."
    )
    block = parse_bill_amendments(text)[0]
    assert block.operations[0].target == block.target
    _assert_note_review(block, "42 USC 300j-12 note(e)")


def test_ambiguous_hyphenated_usc_note_section_is_recorded_for_review():
    text = (
        "Section 2201(e) of the Water Infrastructure Improvements for the "
        "Nation Act (42 U.S.C. 300j-12 note) is amended by striking ``X'' "
        "and inserting ``Y''."
    )
    (block,) = parse_bill_amendments(text)
    assert block.target == "42 USC 300j-12"
    assert [op.target for op in block.operations] == [block.target]
    _assert_note_review(block, "42 USC 300j-12 note")


@pytest.mark.parametrize("prefix", ["Section", "Paragraph (1) of section"])
@pytest.mark.parametrize("separator", ["", " "], ids=["attached", "spaced"])
@pytest.mark.parametrize("label", ["a b", "bad label"])
@pytest.mark.parametrize("citation", ["42 U.S.C. 123 note", "42 U.S.C. 123"])
def test_header_parenthetical_scope(prefix, separator, label, citation):
    text = (
        f"{prefix} 3{separator}({label}) of the Example Act ({citation}) "
        "is amended by striking ``old rate'' and inserting ``new rate''."
    )
    (block,) = parse_bill_amendments(text)
    assert block.target == "42 USC 123"
    assert [op.target for op in block.operations] == [block.target]
    if citation.endswith(" note"):
        _assert_note_review(block, "42 USC 123 note")
    elif label == "bad label":
        assert not block.scope_review
        assert not block.parse_warnings
    else:
        _assert_marked(block, MALFORMED_SUBDIVISION)


@pytest.mark.parametrize("header", [
    "Subsection ({label}) of Section 101 of the Example Act (26 U.S.C. 32 note)",
    "Section 101 (26 U.S.C. 32 note) ({label})",
])
@settings(deadline=None)
@given(label=st.sampled_from(("", " ", "a b", "1 - 2")))
@example(label="")
@example(label="a b")
def test_malformed_note_header_keeps_its_operation(header, label):
    text = header.format(label=label) + " is amended by striking ``old rate''."
    (block,) = parse_bill_amendments(text)
    assert [op.target for op in block.operations] == [block.target]
    _assert_note_review(block, "26 USC 32 note")


@settings(deadline=None)
@given(
    section=st.integers(1, 999),
    subdivisions=st.sampled_from(("", "(a)", "(b)(1)")),
    separator=st.sampled_from((" ", "\n")),
)
@example(section=32, subdivisions="", separator=" ")
def test_codified_editorial_header(section, subdivisions, separator):
    text = (
        f"Section {section}{subdivisions}{separator}(relating to the earned income credit) "
        "of the Internal Revenue Code of 1986 is amended by striking ``old rate''."
    )
    (block,) = parse_bill_amendments(text)
    assert block.target == f"26 USC {section}{subdivisions}"
    assert [op.target for op in block.operations] == [block.target]
    assert not block.parse_warnings


def test_unterminated_header_subdivision_refuses_code_fallback():
    text = (
        "Section 3 (a of the Internal Revenue Code of 1986 "
        "is amended by striking ``old rate''."
    )
    (block,) = parse_bill_amendments(text)
    assert block.target == "26 USC 3"
    assert [(op.target, op.needle) for op in block.operations] == [("26 USC 3", "old rate")]
    _assert_marked(block, MALFORMED_SUBDIVISION)


@pytest.mark.parametrize("prefix,citation,target,note_target", [
    ("Section", "42 U.S.C. 123 note", "42 USC 123", "42 USC 123 note"),
    ("Section", "42 U.S.C. 123", "42 USC 123", None),
    ("Paragraph (1) of section", "42 U.S.C. 123 note(1)", "unscoped:3(1)", "42 USC 123 note(1)"),
])
def test_explicit_citation_immediately_after_section_number(prefix, citation, target, note_target):
    text = f"{prefix} 3 ({citation}) is amended by striking ``old rate''."
    (block,) = parse_bill_amendments(text)
    assert block.target == target
    assert [op.target for op in block.operations] == [target]
    if note_target:
        _assert_note_review(block, note_target)
    else:
        assert not block.scope_review


@settings(deadline=None)
@given(
    abbreviation=st.sampled_from(("USC", "U.S.C", "u. s. c")),
    dots=st.integers(0, 4),
    separator=st.sampled_from(("", " ", " § ", " §§ ")),
    qualifier=st.sampled_from((" note", " (note)", ", Note")),
)
@example(abbreviation="U.S.C", dots=2, separator="", qualifier=" note")
def test_usc_note_target_survives_abbreviation_variants(abbreviation, dots, separator, qualifier):
    citation = f"26 {abbreviation}{'.' * dots}{separator}32{qualifier}"
    text = (
        f"Section 32 of the Internal Revenue Code of 1986 ({citation}) "
        "is amended by striking ``X'' and inserting ``Y''."
    )
    block, = parse_bill_amendments(text)
    assert citation_to_path(block.review_target) == "us/statute/26/32/note"
    assert block.operations[0].target == block.target
    _assert_note_review(block, "26 USC 32 note")


def test_explicit_usc_note_uses_dedicated_corpus_path():
    text = (
        "Section 32 of the Internal Revenue Code of 1986 "
        "(26 U.S.C. 32(a)(note); editorial reference) "
        "is amended by striking ``X'' and inserting ``Y''."
    )
    block, = parse_bill_amendments(text)
    assert citation_to_path(block.review_target) == "us/statute/26/32/a/note"
    _assert_note_review(block, "26 USC 32(a) note")


@pytest.mark.parametrize(("section", "note"), [("101", "note(2)"), ("101(a)", "note")])
def test_prefixed_note_header_with_ambiguous_subdivisions_is_recorded(section, note):
    text = (
        f"Paragraph (1) of section {section} of the Example Act (26 U.S.C. 32 {note}) "
        "is amended to read as follows: ``(1) Revised amount.''."
    )
    (block,) = parse_bill_amendments(text)

    assert [op.target for op in block.operations] == [block.target]
    _assert_note_review(block, f"26 USC 32 {note}")


@pytest.mark.parametrize("section", ["101(a)", "101 (a)"])
@pytest.mark.parametrize("note", ["note", "note(b)", "note(a)(1)"])
def test_bare_note_header_with_ambiguous_subdivisions_is_recorded(section, note):
    text = (
        f"Section {section} of the Example Act (26 U.S.C. 32 {note}) "
        "is amended by striking ``old rate''."
    )
    (block,) = parse_bill_amendments(text)

    assert [op.target for op in block.operations] == [block.target]
    _assert_note_review(block, f"26 USC 32 {note}")


def test_prefixed_note_header_matches_subdivisions_already_in_citation():
    text = (
        "Paragraph (1) of subsection (a) of section 101 of the Example Act "
        "(26 U.S.C. 32 note(a)(1)) "
        "is amended to read as follows: ``(1) Revised amount.''."
    )
    (block,) = parse_bill_amendments(text)

    assert [op.target for op in block.operations] == [block.target]
    _assert_note_review(block, "26 USC 32 note(a)(1)")


def test_prefixed_note_header_adds_nested_subdivisions_after_note_marker():
    text = (
        "Paragraph (1) of subsection (b) of section 101 of the Example Act "
        "(26 U.S.C. 32(a) note) is amended by striking ``X'' and inserting ``Y''."
    )
    (block,) = parse_bill_amendments(text)

    assert block.target == "26 USC 32(a)"
    assert [op.target for op in block.operations] == [block.target]
    _assert_note_review(block, "26 USC 32(a) note(b)(1)")


@settings(deadline=None)
@given(section=st.integers(100, 999), depth=st.integers(1, 3))
@example(section=321, depth=1)
def test_outer_usc_note_keeps_its_target(section, depth):
    cross_reference = "(" * depth + f"26 U.S.C..{section}" + ")" * depth
    text = (
        "Section 32 of the Example Act "
        f"(26 U.S.C. 32(a)(note); see also {cross_reference}) "
        "is amended by striking ``X'' and inserting ``Y''."
    )
    block, = parse_bill_amendments(text)
    assert block.operations[0].target == block.target
    _assert_note_review(block, "26 USC 32(a) note")


@settings(deadline=None)
@given(section=st.integers(100, 999), separate=st.booleans())
@example(section=321, separate=False)
@example(section=321, separate=True)
def test_incidental_note_citation_keeps_header_review_only(section, separate):
    cross_reference = f"see also (26 U.S.C. {section}(note); editorial reference)"
    separator = "), (" if separate else "; "
    text = (
        "Section 32 of the Example Act "
        f"(26 U.S.C. 32{separator}{cross_reference}) "
        "is amended by striking ``X'' and inserting ``Y''."
    )
    # The header cites a note, so main's target waits for review.
    block, = parse_bill_amendments(text)
    assert [(op.target, op.needle) for op in block.operations] == [(block.target, "X")]
    _assert_note_review(block, None)


@settings(deadline=None)
@given(separator=st.sampled_from((";", ",")), section=st.integers(100, 9999))
@example(separator=",", section=2326)
def test_editorial_note_cross_reference_keeps_header_review_only(separator, section):
    text = (
        "Section 2203 of the Water Infrastructure Improvements for the Nation Act "
        f"(33 U.S.C. {section}{separator} see also (42 U.S.C. 300hh-14 note)) "
        "is amended by striking ``X'' and inserting ``Y''."
    )
    # Main targets 42 USC 300hh-14; the leading 33 U.S.C. citation is a
    # target main never applies. Either way the header cites a note.
    (block,) = parse_bill_amendments(text)
    assert block.target == "42 USC 300hh-14"
    assert [(op.target, op.needle) for op in block.operations] == [(block.target, "X")]
    _assert_marked(block, NOTE_EDIT_REVIEW_REASON)


@pytest.mark.parametrize("trailer", [
    ", and (b)", "; or (b)", ", and 26 U.S.C. 33", "; and also (b)",
])
def test_coordinated_usc_citation_keeps_main_unscoped_target(trailer):
    text = (
        f"Section 101 of the Example Act (26 U.S.C. 32(a){trailer}) "
        "is amended by striking ``X'' and inserting ``Y''."
    )
    (block,) = parse_bill_amendments(text)

    assert block.target == "unscoped:101"
    assert [op.target for op in block.operations] == [block.target]


@pytest.mark.parametrize("citation,target", [
    ("(26 U.S.C. 32(a), and 33 and 34)", "unscoped:101"),
    ("(26 U.S.C. 32(a)), and (26 U.S.C. 32(b))", "26 USC 32(b)"),
    ("(26 U.S.C. 32(a)) or (26 U.S.C. 32(b))", "26 USC 32(b)"),
    ("(26 U.S.C. 32(a)), and 33", "26 USC 32(a)"),
    ("(26 U.S.C. 32(a)), or (b)", "26 USC 32(a)"),
    ("(26 U.S.C. 32(a), and section § 33)", "unscoped:101"),
])
def test_coordinated_usc_citation_list_keeps_main_target(citation, target):
    text = (
        f"Section 101 of the Example Act {citation} "
        "is amended by striking ``old rate''."
    )
    (block,) = parse_bill_amendments(text)

    assert block.target == target
    assert [op.target for op in block.operations] == [target]


@pytest.mark.parametrize("form", ["inside", "outside"])
@settings(deadline=None)
@given(section=st.integers(33, 999), connector=st.sampled_from((", and ", ", ", " or ", " and ")))
@example(section=33, connector=", and ")
def test_coordinated_usc_note_is_recorded_and_code_retains_main_target(form, section, connector):
    if form == "inside":
        citation = f"(26 U.S.C. 32(a){connector}{section} note)"
        target = "unscoped:101"
    else:
        citation = f"(26 U.S.C. 32(a)){connector}(section {section})"
        target = "26 USC 32(a)"
    text = (
        f"Section 101 of the Example Act {citation} "
        "is amended by striking ``old rate''."
    )
    (block,) = parse_bill_amendments(text)

    assert block.target == target
    assert [op.target for op in block.operations] == [target]
    if form == "inside":
        _assert_note_review(block, f"26 USC {section} note")
    else:
        assert not block.scope_review
        assert not block.parse_warnings


@pytest.mark.parametrize("separator", [" ", ""], ids=["spaced", "attached"])
@settings(deadline=None)
@given(label=st.text(alphabet="bcd123", min_size=1, max_size=4), symbol=st.sampled_from(("§", "–", "/")))
@example(label="b", symbol="§")
def test_malformed_leading_note_subdivision_is_recorded(separator, label, symbol):
    text = (
        f"Section 101 (a){separator}({label}{symbol}) of the Example Act (26 U.S.C. 32 note(a)) "
        "is amended by striking ``old rate''."
    )
    (block,) = parse_bill_amendments(text)

    assert [op.target for op in block.operations] == [block.target]
    _assert_note_review(block, "26 USC 32 note(a)")


@pytest.mark.parametrize("citation,target,note_target", [
    ("32 note(b§)", "unscoped:101", "26 USC 32 note"),
    ("32(b§) note", "26 USC 32(b§)", "26 USC 32 note"),
    ("32(b§)", "26 USC 32(b§)", None),
])
def test_malformed_explicit_note_subdivision_keeps_main_instruction(citation, target, note_target):
    text = (
        f"Section 101 of the Example Act (26 U.S.C. § {citation}) "
        "is amended by striking ``old rate''."
    )
    (block,) = parse_bill_amendments(text)

    assert block.target == target
    assert [op.target for op in block.operations] == [target]
    if note_target:
        assert citation_to_path(f"26 USC {citation}") is None
        _assert_note_review(block, note_target)
    else:
        assert citation_to_path(target) == "us/statute/26/32/b§"
        assert not block.scope_review
        assert not block.parse_warnings


def test_statutes_at_large_reference_remains_editorial():
    text = (
        "Section 101 of the Example Act (26 U.S.C. 32 note; 123 Stat. 456) "
        "is amended by striking ``X'' and inserting ``Y''."
    )
    (block,) = parse_bill_amendments(text)

    _assert_note_review(block, "26 USC 32 note")
    assert [op.kind for op in block.operations] == ["strike-insert"]


def test_nested_editorial_text_stays_review_only():
    text = (
        "Section 101 of the Example Act (26 U.S.C. 32 note; editorial text: "
        "The Example Act is amended by adding at the end the following new section:) "
        "is amended by striking ``X'' and inserting ``Y''."
    )
    # Main also reads a whole-act pseudo-block from the nested text, and its
    # header for the note ends at that nested "is amended", so the body has
    # no parseable operation. Masking nested headers is follow-up grammar work.
    whole_act, note = parse_bill_amendments(text)
    assert (whole_act.target, whole_act.operations) == ("wholeact:?", [])
    _assert_note_review(note, "26 USC 32 note")


@settings(deadline=None)
@given(
    depth=st.integers(0, 3),
    keyword=st.sampled_from(("Section", "SECTION")),
    prefixed=st.booleans(),
    wording=st.sampled_from(("", " is amended by reference")),
)
@example(depth=0, keyword="Section", prefixed=False, wording="")
@example(depth=0, keyword="Section", prefixed=True, wording="")
def test_nested_note_section_header_stays_review_only(depth, keyword, prefixed, wording):
    nested = "(" * depth + f"{keyword} 4 (42 U.S.C. 300hh-14 note){wording}" + ")" * depth
    header = "Paragraph (1) of section" if prefixed else "Section"
    subdivision = "(1)" if prefixed else ""
    text = (
        f"{header} 2203 of the Water Infrastructure Improvements for the Nation Act "
        f"(33 U.S.C. 2326{subdivision}; see {nested}) "
        "is amended by striking ``X'' and inserting ``Y''."
    )
    # Main's header grammar finds the nested "Section 4" header and targets
    # 42 USC 300hh-14; 33 USC 2326 is a target main never applies. Masking
    # nested headers is follow-up grammar work. The note keeps it review-only.
    blocks = parse_bill_amendments(text)
    assert blocks
    for block in blocks:
        _assert_marked(block, NOTE_EDIT_REVIEW_REASON)


@settings(deadline=None)
@given(trailer=st.sampled_from(("", ", see also (42 U.S.C. 300hh-14 note)")))
@example(trailer=", see also (42 U.S.C. 300hh-14 note)")
def test_explicit_hyphenated_subdivision_is_preserved(trailer):
    text = (
        "Section 32(a) of the Internal Revenue Code of 1986 "
        f"(26 U.S.C. 32(a)(b-1){trailer}) "
        "is amended by striking ``X'' and inserting ``Y''."
    )
    blocks = parse_bill_amendments(text)
    if trailer:
        # Main targets the cross-referenced 42 USC 300hh-14. The note keeps
        # the header review-only.
        (block,) = blocks
        assert block.target == "42 USC 300hh-14"
        _assert_marked(block, NOTE_EDIT_REVIEW_REASON)
        return
    (block,) = blocks
    assert block.target == "26 USC 32(a)(b-1)"
    assert block.operations[0].target == block.target


@settings(deadline=None)
@given(remainder=st.sampled_from(("(b - 1)", "(b–1)", "(b-1 or b-2)", ", (b-1)")))
@example(remainder="(b - 1)")
def test_unparsed_note_subdivision_keeps_operation_reviewable(remainder):
    text = (
        "Section 32 of the Internal Revenue Code of 1986 "
        f"(26 U.S.C. 32 note(a){remainder}) "
        "is amended by striking ``X'' and inserting ``Y''."
    )
    block, = parse_bill_amendments(text)
    assert [op.target for op in block.operations] == [block.target]
    _assert_note_review(block, "26 USC 32 note(a)")


def test_act_name_with_lowercase_connectors():
    """'Water Infrastructure Improvements for the Nation Act' has 'for the'
    lowercase between capitalized words. Should still match."""
    text = (
        "Section 2203 of the Water Infrastructure Improvements for the "
        "Nation Act is amended by striking ``X''."
    )
    m = _ACT_RE.search(text)
    assert m is not None
    assert m.group("act") == (
        "Water Infrastructure Improvements for the Nation Act"
    )
    # The WIIN Act's section numbers are not 33 U.S.C. section numbers,
    # so with no parenthetical the target stays unresolved (#117).
    block = parse_bill_amendments(text)[0]
    assert block.target == "unscoped:2203"


def test_insert_before_anchor():
    text = (
        "Amendment of the Internal Revenue Code of 1986.\n"
        "Section 213(d)(1)(D) of such Code is amended by inserting "
        "``qualified'' before ``medical care''."
    )
    op = parse_bill_amendments(text)[0].operations[0]
    assert op.kind == "strike-insert"
    assert op.needle == "medical care"
    assert op.payload == "qualified medical care"


def test_nested_paragraph_subparagraph_items():
    """The block-level splitter must NOT pick up (A)/(B) inside (1) as
    top-level siblings — H.R.68 regression case."""
    text = (
        "Amendment of the Internal Revenue Code of 1986.\n"
        "Section 213 of such Code is amended--\n"
        "    (1) in subsection (b)--\n"
        "        (A) in paragraph (1), by striking ``A'' and inserting ``B'';\n"
        "        (B) in paragraph (2), by striking ``X'' and inserting ``Y''.\n"
    )
    block = parse_bill_amendments(text)[0]
    targets = {op.target for op in block.operations}
    assert targets == {"26 USC 213(b)(1)", "26 USC 213(b)(2)"}
    assert block.parse_warnings == []


def test_non_narrowing_in_the_heading_prefix():
    text = (
        "Amendment of the Internal Revenue Code of 1986.\n"
        "Section 213 of such Code is amended--\n"
        "    (1) in the heading, by striking ``Medical'' and inserting ``Health''; and\n"
        "    (2) by adding ``or wellness'' at the end.\n"
    )
    block = parse_bill_amendments(text)[0]
    assert len(block.operations) == 2
    # "in the heading," is non-narrowing — target stays 26 USC 213.
    assert block.operations[0].target == "26 USC 213"
    assert block.operations[0].kind == "strike-insert"


def test_insert_after_flipped_payload_first():
    """SIFIA Act-style: by inserting ``X'' after ``Y''."""
    text = (
        # Bill establishes IRC context.
        "Amendment of the Internal Revenue Code of 1986.\n"
        "Section 512(b)(1) of such Code is amended by inserting "
        "``(other than interest of SIFIA bonds)'' after ``interest''."
    )
    block = parse_bill_amendments(text)[0]
    assert block.target == "26 USC 512(b)(1)"
    assert len(block.operations) == 1
    op = block.operations[0]
    assert op.kind == "insert-after"
    assert op.anchor == "interest"
    assert "SIFIA bonds" in op.payload
