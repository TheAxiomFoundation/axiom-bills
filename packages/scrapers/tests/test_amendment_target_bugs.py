"""Regression tests for block-target misattribution.

Both cases are real bills whose amendment blocks were attributed to
'26 USC 1' in production — surfaced the moment unapplied ops stopped
being silently dropped.
"""

from __future__ import annotations

from textwrap import dedent

from axiom_bills._common.amendment_blocks import parse_bill_amendments


def test_bill_enumerator_does_not_swallow_real_header():
    """S.3027: the bill's own 'SECTION 1. <HEADING>.' line used to match
    as the block header, bridging over the real 'Section 48(c)(1)(E) of
    the Internal Revenue Code' reference."""
    text = dedent("""\
        A BILL To amend the Internal Revenue Code of 1986 to extend the
        energy credit for qualified fuel cell property.

        SECTION 1. EXTENSION OF ENERGY CREDIT FOR QUALIFIED FUEL CELL PROPERTY.

        Section 48(c)(1)(E) of the Internal Revenue Code of 1986 is amended
        by striking ``January 1, 2025'' and inserting ``January 1, 2033''.
    """)
    blocks = parse_bill_amendments(text)
    targets = [b.target for b in blocks]
    assert "26 USC 48(c)(1)(E)" in targets
    assert not any(t == "26 USC 1" for t in targets)


def test_et_seq_parenthetical_resolves_title():
    """H.R.1865: '(30 U.S.C. 601 et seq.)' failed the parenthetical
    regex, and the unknown act name fell through to the bill-level IRC
    context — fabricating '26 USC 1'."""
    text = dedent("""\
        (c) Conforming Amendment.--Section 1 of the Act of July 31, 1947,
        entitled ``An Act to provide for the disposal of materials on the
        public lands of the United States'' (30 U.S.C. 601 et seq.) is amended
        by striking ``common varieties of'' in the first sentence.
    """)
    blocks = parse_bill_amendments(text)
    targets = [b.target for b in blocks]
    assert not any(t.startswith("26 USC") for t in targets)
    assert any(t == "30 USC 601" for t in targets)


def test_unknown_act_without_parenthetical_is_not_guessed():
    """An unmapped act name must not inherit the bill-level context
    title — a wrong citation is worse than an unresolved one."""
    text = dedent("""\
        To amend the Internal Revenue Code of 1986 and for other purposes.

        SEC. 2. CONFORMING CHANGES.

        Section 4 of the Frobnication Standards Act is amended by striking
        ``twelve'' and inserting ``fifteen''.
    """)
    blocks = parse_bill_amendments(text)
    assert not any(
        b.target == "26 USC 4" for b in blocks
    ), [b.target for b in blocks]


def test_such_act_still_chains_to_context():
    text = dedent("""\
        (a) In General.--Section 32(b) of the Internal Revenue Code of 1986
        is amended by striking ``$600'' and inserting ``$700''.
        (b) Conforming.--Section 32(c) of such Code is amended by striking
        ``$50'' and inserting ``$60''.
    """)
    blocks = parse_bill_amendments(text)
    targets = [b.target for b in blocks]
    assert "26 USC 32(b)" in targets
    assert "26 USC 32(c)" in targets


# ── #117: an act's own section number is not its Code section ──────────
#
# Only the Internal Revenue Code numbers its sections as its Code title
# does. For other mapped acts, a header without a U.S.C. parenthetical
# used to become "<title> USC <act section>": Social Security Act §223
# came out as 42 USC 223 (it is 42 U.S.C. 423), §1837 as 42 USC 1837
# (42 U.S.C. 1395p), Food and Nutrition Act §5 as 7 USC 5 (the Commodity
# Exchange Act's findings section; FNA §5 is 7 U.S.C. 2014).


def _targets(text: str) -> list[str | None]:
    return [b.target for b in parse_bill_amendments(dedent(text))]


def test_social_security_act_section_is_not_reused_as_code_section():
    targets = _targets("""\
        Section 223(c) of the Social Security Act is amended by striking
        ``five'' and inserting ``one''.
    """)
    assert targets == ["unscoped:223(c)"]


def test_food_and_nutrition_act_section_is_not_reused_as_code_section():
    targets = _targets("""\
        Section 5 of the Food and Nutrition Act of 2008 is amended by adding
        at the end the following new subsection:
        ``(t) Example.--Text.''.
    """)
    assert targets == ["unscoped:5"]
    assert "7 USC 5" not in targets


def test_parenthetical_still_resolves_social_security_act():
    targets = _targets("""\
        Section 223(c) of the Social Security Act (42 U.S.C. 423(c)) is
        amended by striking ``five'' and inserting ``one''.
    """)
    assert targets == ["42 USC 423(c)"]


def test_such_act_does_not_inherit_social_security_act_title():
    """H.R. 930-style bill: the first block carries the parenthetical, a
    later "of such Act" block does not. The section heading names the
    Social Security Act, which used to set context title 42."""
    targets = _targets("""\
        SEC. 2. AMENDMENTS TO THE SOCIAL SECURITY ACT.
        (a) Waiting Period.--Section 223(c) of the Social Security Act
        (42 U.S.C. 423(c)) is amended by striking ``five'' and inserting
        ``one''.
        (b) Medicare.--Section 1837 of such Act is amended by adding at the
        end the following new subsection:
        ``(p) Example.--Text.''.
    """)
    assert targets[0] == "42 USC 423(c)"
    assert targets[1] == "unscoped:1837"


def test_bare_section_does_not_inherit_social_security_act_title():
    targets = _targets("""\
        SEC. 2. AMENDMENTS TO THE SOCIAL SECURITY ACT.
        Section 1837 is amended by striking ``(o)'' and inserting ``(p)''.
    """)
    assert "42 USC 1837" not in targets


def test_such_act_does_not_inherit_irc_context():
    """A Code is never "such Act", so an IRC context can't place it."""
    targets = _targets("""\
        To amend the Internal Revenue Code of 1986 and the Social Security
        Act, and for other purposes.

        Section 1837 of such Act is amended by striking ``(o)'' and
        inserting ``(p)''.
    """)
    assert targets == ["unscoped:1837"]


def test_internal_revenue_code_section_still_resolves_without_parenthetical():
    targets = _targets("""\
        Section 24(h) of the Internal Revenue Code of 1986 is amended by
        striking ``2025'' and inserting ``2030''.
    """)
    assert targets == ["26 USC 24(h)"]
