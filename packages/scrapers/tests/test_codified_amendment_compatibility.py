"""Compare codified amendments with the locally available main parser."""

import subprocess
import sys
from collections import Counter
from pathlib import Path
from types import ModuleType

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from axiom_bills._common.amendment_blocks import parse_bill_amendments


REVIEWED_MAIN = "f136d678deba96053dc8ed6d86892f7902a2089a"


@pytest.fixture(scope="module")
def main_parser():
    root = Path(__file__).resolve().parents[3]
    path = "packages/scrapers/src/axiom_bills/_common/amendment_blocks.py"
    main = subprocess.run(
        ["git", "rev-parse", "--verify", "origin/main"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    ref = "origin/main" if main.stdout.strip() == REVIEWED_MAIN else REVIEWED_MAIN
    source = subprocess.run(
        ["git", "show", f"{ref}:{path}"],
        cwd=root,
        capture_output=True,
        check=False,
    )
    if source.returncode:
        pytest.skip("requires the reviewed main commit to be available locally")
    module = ModuleType("_main_amendment_blocks")
    sys.modules[module.__name__] = module
    try:
        exec(compile(source.stdout, f"{ref}:{path}", "exec"), module.__dict__)
        yield module.parse_bill_amendments
    finally:
        del sys.modules[module.__name__]


def _operation_signatures(blocks):
    return [
        (
            op.target,
            op.kind,
            op.needle,
            op.payload,
            op.anchor,
            op.redesignate_to,
            op.at_end,
        )
        for block in blocks
        for op in block.operations
    ]


@pytest.fixture(scope="module")
def comparison_counts():
    counts = Counter()
    yield counts
    print(
        f"Codified differential comparisons (including the explicit example): {dict(sorted(counts.items()))}"
    )


@settings(max_examples=300, derandomize=True, database=None, deadline=None)
@given(
    section=st.integers(100, 899),
    title=st.sampled_from(["26", "42", "7"]),
    note=st.sampled_from([None, "bare", "bare child", "prefixed", "prefixed child"]),
    form=st.sampled_from(["act", "title", "citation", "chain"]),
    qualifier=st.sampled_from(
        [
            "",
            "(a)(2A)",
            "(b-1)",
            "(AA)",
            "(iv)",
            " (earned income credit)",
            " (relating to the special credit)",
            " (bad label)",
            " (a b)",
            " (IV 2A)",
            " (b-1 aa)",
            " ()",
            " (unfinished",
        ]
    ),
    verb=st.sampled_from(
        [
            "by striking ``old rate'' and inserting ``new rate''.",
            "by adding at the end the following: ``New sentence.''.",
            "by striking subsection (b).",
            "to read as follows: ``New sentence.''.",
        ]
    ),
)
@example(
    section=321,
    title="26",
    note="prefixed",
    form="chain",
    qualifier=" (bad label)",
    verb="by striking subsection (b).",
)
def test_generated_codified_operations_match_main(
    main_parser, comparison_counts, section, title, note, form, qualifier, verb
):
    before = (
        f"Section 12 of title {title}, United States Code, is amended by striking ``first''.\n"
        "SEC. 2. AMENDMENTS.\n"
    )
    if note:
        prefix = (
            "Subsection (a) of Section" if note.startswith("prefixed") else "Section"
        )
        # A note path after its marker is understood on this branch only.
        # Start a fresh explicit context before the comparison header.
        suffix = "(a)" if note.endswith("child") else ""
        before += (
            f"{prefix} 101 of the Example Act ({title} U.S.C. 32 note{suffix}) "
            "is amended by striking ``note only''.\n"
            "SEC. 3. CODE AMENDMENTS.\n"
            f"Amendment of title {title}, United States Code.\n"
        )
        if note.startswith("prefixed"):
            # Main's proximity-based duplicate suppression can hide later
            # headers next to a prefixed block. Let both parsers reach the
            # comparison header here. Its adjacency has a separate test.
            before += "The demonstration heading establishes the Code context.\n" * 6
    authority = {
        "act": "of the Internal Revenue Code of 1986",
        "title": f"of title {title}, United States Code,",
        "citation": f"of the Example Act ({title} U.S.C. {section})",
        "chain": "of such title",
    }[form]
    header = f"Section {section}{qualifier} {authority} is amended {verb}"
    bill = before + header
    head_blocks = parse_bill_amendments(bill)
    baseline = main_parser(bill)
    actual = _operation_signatures(
        block for block in head_blocks if block.raw.startswith(header)
    )
    expected = _operation_signatures(
        block for block in baseline if block.raw.startswith(header)
    )
    assert _operation_signatures(
        block for block in head_blocks if block.raw.startswith("Section 12 ")
    ) == (
        _operation_signatures(
            block for block in baseline if block.raw.startswith("Section 12 ")
        )
    )
    malformed = {
        " (a b)": "multiple label tokens",
        " (IV 2A)": "multiple label tokens",
        " (b-1 aa)": "multiple label tokens",
        " ()": "empty subdivision",
        " (unfinished": "unterminated subdivision",
    }
    if qualifier in malformed:
        assert expected
        assert actual == []
        assert any(
            "malformed subdivision in amendment header" in block.parse_warnings
            for block in head_blocks
            if block.raw.startswith(header)
        )
        comparison_counts[malformed[qualifier]] += 1
    else:
        assert expected
        assert actual == expected
        comparison_counts["identical"] += 1


@pytest.mark.parametrize(
    "prefix,main_target",
    [
        ("Section", "26 USC 33"),
        ("Subsection (a) of Section", None),
    ],
)
def test_source_order_and_explicit_context_after_note(main_parser, prefix, main_target):
    bill = (
        "Section 12 of title 7, United States Code, is amended by striking ``first''.\n"
        f"{prefix} 101 of the Example Act (26 U.S.C. 32 note) "
        "is amended by striking ``second''.\n"
        "Amendment of title 38, United States Code.\n"
        "Section 33 of such title is amended by striking ``third''."
    )

    def chained_targets(parser):
        return [
            op.target
            for block in parser(bill)
            for op in block.operations
            if op.needle == "third"
        ]

    assert chained_targets(main_parser) == ([main_target] if main_target else [])
    assert chained_targets(parse_bill_amendments) == ["38 USC 33"]


def test_attached_caption_is_editorial(main_parser):
    bill = (
        "Section 32(earned income credit) of the Internal Revenue Code of 1986 "
        "is amended by striking ``old rate''."
    )
    (old,) = _operation_signatures(main_parser(bill))
    (current,) = _operation_signatures(parse_bill_amendments(bill))
    assert old[0] == "26 USC 32(earned income credit)"
    assert current == ("26 USC 32", *old[1:])
