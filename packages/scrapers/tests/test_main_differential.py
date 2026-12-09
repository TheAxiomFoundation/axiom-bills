"""Whole-bill differential against main's parser, compute_one_bill and v2 fingerprints.

The invariant this branch keeps for codified behaviour:

* A bill with no note phrase anywhere produces main's ordered block list,
  operations, section payloads and v2 variant fingerprints.
* In any other bill, every operation applied here is one main applies,
  with the same section, target, verb and payload, in the same relative
  order. The rest are unapplied with a reason: deletions only.

Main is loaded from the reviewed commit into an isolated package (see
main_reference.py). Generated bills mix bare, prefixed and whole-act
headers, headers within main's 80- and 300-character suppression
windows, "Sec." citations, en dashes, three-letter labels, chains,
"such title" and "such Code", context titles, numbered items and
parentheses inside quoted bodies.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from datetime import date
from types import SimpleNamespace

import pytest
import yaml
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from axiom_bills._common import (
    amendment_blocks,
    corpus_client,
    diff_precompute,
    reencoder,
    variants,
)
from axiom_bills._common.citation_scope import is_session_law_note

from .main_reference import (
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
    reencoder=reencoder,
    variants=variants,
)

IRC_CONTEXT = (
    "SEC. 1. AMENDMENT OF 1986 CODE.\n"
    "Except as otherwise expressly provided, whenever in this Act an amendment is "
    "expressed in terms of an amendment to a section, the reference shall be "
    "considered to be made to a section of the Internal Revenue Code of 1986.\n"
)
PREAMBLES = (
    "",
    IRC_CONTEXT,
    "SEC. 1. SHORT TITLE.\nThis Act may be cited as the Example Act.\n",
)
SEPARATORS = (
    "\n",
    "\nSEC. {k}. AMENDMENTS.\n",
    "\n(b) Conforming amendment.--\n",
    "\nThe following applies.\n",
    "\nAmendment of title 42, United States Code.\n",
)
SECTIONS = ("24", "32", "36B", "1395x", "300hh-14", "1396u\u20131")
LABELS = ("", "(a)", "(b)(1)", "(aaa)", "(bbb)(2)", "(A)", "(2A)")
# Subdivision-shaped parentheticals main cannot attach to the section.
MALFORMED = (" (a b)", " (IV 2A)", "(b-1 aa)", " ()", " (unfinished")
TITLES = ("26", "42", "7")

CODE_HEADERS = {
    "irc": "Section {s}{l} of the Internal Revenue Code of 1986",
    "title": "Section {s}{l} of title {t}, United States Code,",
    "paren": "Section 5 of the Example Act ({t} U.S.C. {s}{l})",
    "paren-sec": "Section 5 of the Example Act ({t} U.S.C. Sec. {s}{l})",
    "prefixed-irc": "Subsection (b) of section {s} of the Internal Revenue Code of 1986",
    "prefixed-title": "Paragraph (1) of subsection (b) of section {s} of title {t}, United States Code,",
    "caption": "Section {s} (relating to the special credit) of the Internal Revenue Code of 1986",
    "such-title": "Section {s}{l} of such title",
    "such-code": "Section {s}{l} of such Code",
    "context": "Section {s}{l}",
    "whole-act": "The Example Act ({t} U.S.C. 1 et seq.)",
}
NOTE_HEADERS = {
    "note": "Section 101 of the Example Act ({t} U.S.C. {s} note)",
    "note-prefixed": "Subsection (a) of section 101 of the Example Act ({t} U.S.C. {s} note)",
    "note-of-title": "Section {s} note of title {t}, United States Code,",
    "note-stat": "Section 101 of Public Law 110-1 (123 Stat. 45; {t} U.S.C. {s} note)",
    "note-under": (
        "Section 101 of Public Law 110-1 (set out as a note under section {s} of "
        "title {t}, United States Code)"
    ),
    "note-nested": (
        "Section 101 of Public Law 110-1 (as amended by section 5 of Public Law "
        "111-2 ({t} U.S.C. {s} note))"
    ),
    "note-as-amended": (
        "Section {s}(a) of the Internal Revenue Code of 1986, as amended by section "
        "101 of the Example Act (26 U.S.C. {s} note),"
    ),
    "note-coordinated": "Section 101 of the Example Act ({t} U.S.C. 40, and {t} U.S.C. {s} note)",
    "note-incidental": "Section 5 of the Example Act ({t} U.S.C. {s}; see also ({t} U.S.C. 321 note))",
}
VERBS = (
    'is amended by striking "{n}" and inserting "{p}".',
    "is amended by striking ``{n}'' and inserting ``{p}''.",
    "is amended by adding at the end the following: ``(z) New text (1) here.''.",
    'is amended--\n    (1) in subsection (a), by striking "{n}" and inserting "{p}"; and\n'
    "    (2) by adding at the end the following:\n``(c) New rule.''.",
    "is amended to read as follows: ``(a) Revised text.''.",
    'is amended by striking "(other than {n}" and inserting "(except {p}".',
    "is amended by striking subsection (c).",
)
WHOLE_ACT_BODY = (
    "is amended by adding at the end the following new section:\n``SEC. 9. NEW RULE.''."
)


@st.composite
def bills(draw, *, notes: bool, malformed: bool = False):
    """A bill text plus the corpus and encodings it touches."""
    families = list(CODE_HEADERS)
    if notes:
        families += list(NOTE_HEADERS) * 2
    count = draw(st.integers(1, 5))
    text = draw(st.sampled_from(PREAMBLES))
    sections: set[tuple[str, str]] = set()
    needles = []
    for i in range(count):
        family = draw(st.sampled_from(families))
        title = (
            "26"
            if family in ("irc", "prefixed-irc", "caption", "note-as-amended")
            else draw(st.sampled_from(TITLES))
        )
        section = draw(st.sampled_from(SECTIONS))
        label = draw(st.sampled_from(LABELS + MALFORMED if malformed else LABELS))
        needle, payload = f"${100 + i}", f"${500 + i}"
        needles.append(needle)
        template = CODE_HEADERS.get(family) or NOTE_HEADERS[family]
        header = template.format(s=section, l=label, t=title)
        verb = WHOLE_ACT_BODY if family == "whole-act" else draw(st.sampled_from(VERBS))
        if i:
            text += draw(st.sampled_from(SEPARATORS)).format(k=i + 1) * draw(
                st.integers(0, 2)
            )
            text += " " if draw(st.booleans()) else "\n"
        text += f"{header} {verb.format(n=needle, p=payload)}"
        sections.add((title, section.split("\u2013")[0]))
        sections.add(("26", section.split("\u2013")[0]))
    rows = draw(st.lists(st.sampled_from(("a", "b", "b/1")), unique=True, max_size=3))
    encoded = draw(st.lists(st.sampled_from(sorted(sections)), unique=True, max_size=3))
    return SimpleNamespace(
        text=text + "\n",
        sections=sorted(sections),
        rows=rows,
        encoded=encoded,
        needles=needles,
    )


def _corpus(bill) -> dict[str, str]:
    """Synthetic corpus: each section names every needle once, in subsection (a)."""
    amounts = " ".join(
        f"Amount {i} is {needle}." for i, needle in enumerate(bill.needles)
    )
    sub_a = f"(a) In general.--{amounts}"
    sub_b1 = "(1) In general.--The limit is fixed."
    sub_b = f"(b) Limitation.--\n{sub_b1}"
    bodies = {}
    for title, section in bill.sections:
        root = f"us/statute/{title}/{section}"
        bodies[root] = f"{sub_a}\n\n{sub_b}\n\n(c) Other rule.--Reserved."
        for row in bill.rows:
            bodies[f"{root}/{row}"] = {"a": sub_a, "b": sub_b, "b/1": sub_b1}[row]
    return bodies


@pytest.fixture(scope="module")
def main(tmp_path_factory):
    namespace = load_main_common(tmp_path_factory.mktemp("main-package"))
    if namespace is None:
        pytest.skip("requires the reviewed main commit locally")
    yield namespace
    unload(namespace)


@pytest.fixture(scope="module")
def template():
    db = schema_db()
    yield db
    db.close()


@pytest.fixture(scope="module")
def counts():
    tally = Counter()
    yield tally
    print(f"\nMain differential: {dict(sorted(tally.items()))}")


def _run(side, bill, template, rulespec_root, monkeypatch):
    """Parse, compute the payload and the variants with one side's modules."""
    db = sqlite3.connect(":memory:")
    template.backup(db)
    db.row_factory = sqlite3.Row
    add_bill_text(db, bill.text)
    for index, (title, section) in enumerate(bill.encoded):
        add_encoding(
            db, index, f"{title} USC {section}", f"statutes/{title}/{section}.yaml"
        )
    monkeypatch.setenv("RULESPEC_US_ROOT", str(rulespec_root))
    blocks = side.amendment_blocks.parse_bill_amendments(bill.text)
    payload = compute_payload(side, db, _corpus(bill), monkeypatch)
    side.variants.compute_for_bill(db, "b1")
    rows = [
        tuple(row)
        for row in db.execute(
            "SELECT file_path, source_ops_fingerprint, tier, patched_yaml, proposed_by "
            "FROM rule_variants ORDER BY file_path"
        )
    ]
    db.close()
    return blocks, payload, rows


def _block(block):
    return (
        block.target,
        [
            (
                op.kind,
                op.target,
                op.needle,
                op.payload,
                op.anchor,
                op.redesignate_to,
                op.at_end,
                op.raw,
            )
            for op in block.operations
        ],
        block.raw,
        list(block.parse_warnings),
    )


def _sections(payload, counts):
    """Section payloads without this branch's scope provenance labels."""
    out = []
    for section in payload["sections"]:
        section = dict(section)
        for key in ("applied_ops", "unapplied_ops"):
            section[key] = [
                {k: v for k, v in op.items() if k not in ("scope_path", "scope_source")}
                for op in section[key]
            ]
        out.append(section)
    return out


def _scope_labels(payload):
    return [
        op.get("scope_source")
        for section in payload["sections"]
        for key in ("applied_ops", "unapplied_ops")
        for op in section[key]
    ]


def _applied(payload):
    return [
        (section["citation"], op["target"], op["kind"], op["needle"], op["payload"])
        for section in payload["sections"]
        for op in section["applied_ops"]
    ]


def _is_subsequence(short, long):
    remaining = iter(long)
    return all(item in remaining for item in short)


def _write_baselines(root, bill):
    for title, section in bill.encoded:
        path = root / "statutes" / title / f"{section}.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "format: rulespec/v1\n"
            "rules:\n  - name: amount\n    kind: parameter\n"
            f"    source: {title} USC {section}(a)\n    versions:\n      - formula: 100\n"
        )


SETTINGS = settings(
    max_examples=250,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)


@SETTINGS
@given(bill=bills(notes=False))
@example(
    bill=SimpleNamespace(
        # review-r3 finding 1: a bare header before a prefixed one.
        text=(
            "SEC. 2. FIRST.\nSection 32(a) of the Internal Revenue Code of 1986 is amended by "
            'striking "$100" and inserting "$500".\nSEC. 3. SECOND.\nSubsection (b) of section '
            '32 of the Internal Revenue Code of 1986 is amended by striking "$101" and inserting "$501".\n'
        ),
        sections=[("26", "32")],
        rows=["a", "b"],
        encoded=[("26", "32")],
        needles=["$100", "$101"],
    )
)
def test_bills_without_note_phrases_match_main(
    main, template, counts, tmp_path_factory, bill
):
    root = tmp_path_factory.mktemp("rulespec")
    _write_baselines(root, bill)
    assert not amendment_blocks._NOTE_PHRASE_RE.search(bill.text)
    with pytest.MonkeyPatch.context() as patch:
        main_blocks, main_payload, main_rows = _run(main, bill, template, root, patch)
    with pytest.MonkeyPatch.context() as patch:
        blocks, payload, rows = _run(HERE, bill, template, root, patch)

    assert [_block(b) for b in blocks] == [_block(b) for b in main_blocks]
    assert _sections(payload, counts) == _sections(main_payload, counts)
    assert rows == main_rows
    labels = Counter(zip(_scope_labels(main_payload), _scope_labels(payload)))
    for (old, new), number in labels.items():
        if old != new:
            counts[f"no-note: scope_source label {old}->{new} (metadata only)"] += (
                number
            )
    counts["no-note bills"] += 1
    counts["no-note blocks"] += len(blocks)
    counts["no-note applied ops"] += len(_applied(payload))
    counts["no-note variant rows"] += len(rows)


@SETTINGS
@given(bill=bills(notes=True))
@example(
    bill=SimpleNamespace(
        # review-r3 finding 3 (C1): "such Code" after a note and a title 38 heading.
        text=(
            "SEC. 2. CREDIT.\nSection 24 of the Internal Revenue Code of 1986 is amended by "
            'striking "$100" and inserting "$500".\nSEC. 3. NOTE.\nSection 101 of Public Law '
            '110-1 (26 U.S.C. 32 note) is amended by striking "$101" and inserting "$501".\n'
            "(c) Coordination with title 38, United States Code.--\nSection 33 of such Code is "
            'amended by striking "$102" and inserting "$502".\n'
        ),
        sections=[("26", "24"), ("26", "32"), ("26", "33"), ("38", "33")],
        rows=[],
        encoded=[("26", "33")],
        needles=["$100", "$101", "$102"],
    )
)
def test_bills_with_note_phrases_only_delete_main_operations(
    main, template, counts, tmp_path_factory, bill
):
    root = tmp_path_factory.mktemp("rulespec")
    _write_baselines(root, bill)
    with pytest.MonkeyPatch.context() as patch:
        main_blocks, main_payload, _ = _run(main, bill, template, root, patch)
    with pytest.MonkeyPatch.context() as patch:
        blocks, payload, _ = _run(HERE, bill, template, root, patch)

    note_bill = bool(amendment_blocks._NOTE_PHRASE_RE.search(bill.text))
    counts["note-family bills"] += 1
    counts["note-family bills with a note phrase"] += note_bill
    # Main's headers, order and bounds: one block per main block, same raw text.
    assert [b.raw for b in blocks] == [b.raw for b in main_blocks]
    for block, old in zip(blocks, main_blocks, strict=True):
        if _block(block) == _block(old):
            counts["blocks identical to main"] += 1
            continue
        assert block.target.startswith("unresolved:") or is_session_law_note(
            block.target
        ), (block.target, old.target)
        kind = (
            "note gate: note target"
            if is_session_law_note(block.target)
            else next(
                (
                    reason
                    for reason in (
                        amendment_blocks.TITLE_CONTEXT_AFTER_NOTE,
                        amendment_blocks.MALFORMED_SUBDIVISION,
                    )
                    if reason in block.parse_warnings
                ),
                "note gate: unresolved",
            )
        )
        counts[f"blocks changed: {kind}"] += 1
    here_applied, main_applied = _applied(payload), _applied(main_payload)
    assert _is_subsequence(here_applied, main_applied), (here_applied, main_applied)
    counts["applied here but not on main"] += 0
    counts["applied on main, unapplied here"] += len(main_applied) - len(here_applied)
    counts["applied in both"] += len(here_applied)
    for section in payload["sections"]:
        for op in section["unapplied_ops"]:
            if is_session_law_note(op["target"]) or is_session_law_note(
                section["citation"]
            ):
                assert op["note"], op
        if section["citation"].startswith("unresolved:"):
            assert section["parse_warnings"], section
    if not note_bill:
        assert _sections(payload, counts) == _sections(main_payload, counts)


@SETTINGS
@given(bill=bills(notes=False, malformed=True))
def test_malformed_subdivisions_only_delete_main_operations(
    main, template, counts, tmp_path_factory, bill
):
    root = tmp_path_factory.mktemp("rulespec")
    _write_baselines(root, bill)
    with pytest.MonkeyPatch.context() as patch:
        main_blocks, main_payload, _ = _run(main, bill, template, root, patch)
    with pytest.MonkeyPatch.context() as patch:
        blocks, payload, _ = _run(HERE, bill, template, root, patch)

    assert [b.raw for b in blocks] == [b.raw for b in main_blocks]
    for block, old in zip(blocks, main_blocks, strict=True):
        if _block(block) == _block(old):
            continue
        assert block.target.startswith("unresolved:")
        assert block.operations == []
        assert amendment_blocks.MALFORMED_SUBDIVISION in block.parse_warnings
        counts["malformed: blocks refused"] += 1
    here_applied, main_applied = _applied(payload), _applied(main_payload)
    assert _is_subsequence(here_applied, main_applied), (here_applied, main_applied)
    counts["malformed: bills"] += 1
    counts["malformed: applied on main, unapplied here"] += len(main_applied) - len(
        here_applied
    )


REENCODE_TARGETS = (
    "26 USC 32",
    "26 USC 32(a)",
    "26 USC 32(b)",
    "26 USC 32(a)(1)",
    "26 USC 24",
)
REENCODE_SOURCES = (
    "",
    "26 USC 32",
    "26 USC 32(a)",
    "26 USC 32 (a)",
    "26 U.S.C. 32(a)",
    "26 U.S.C 32(b)",
    "IRC section 32(a)",
    "26 USC 24",
    "26 USC",
    "Pub. L. 117-2",
    "policy:irs/x",
    "26 USC 32(b)(1)",
)
REENCODE_PATHS = (
    None,
    "us/statute/26/32",
    "us/statute/26/32/a",
    "us/statute/26/32/b",
    "us/statute/26/24",
    "us/statute/42/32/a",
    "us/statute/26/32/note",
)


@settings(max_examples=400, derandomize=True, database=None, deadline=None)
@given(
    target=st.sampled_from(REENCODE_TARGETS),
    source=st.sampled_from(REENCODE_SOURCES),
    yaml_source=st.sampled_from(REENCODE_SOURCES),
    proof=st.sampled_from(REENCODE_PATHS),
    atom_path=st.sampled_from(REENCODE_PATHS),
    module=st.sampled_from(REENCODE_PATHS),
)
@example(
    target="26 USC 32(a)",
    source="26 USC 32 (a)",
    yaml_source="",
    proof=None,
    atom_path=None,
    module=None,
)
def test_automatic_substitution_never_patches_more_than_main(
    main,
    counts,
    target,
    source,
    yaml_source,
    proof,
    atom_path,
    module,
):
    rule = {"name": "cap", "source": yaml_source, "versions": [{"formula": "10000"}]}
    if proof:
        rule["metadata"] = {
            "proof": {
                "atoms": [
                    {
                        "path": "versions[0].formula",
                        "source": {"corpus_citation_path": proof},
                    },
                ]
            }
        }
    doc = {"rules": [rule]}
    if module:
        doc["module"] = {"source_verification": {"corpus_citation_path": module}}
    text = yaml.safe_dump(doc, sort_keys=False)

    def run(side, **atom_extra):
        op = side.amendment_blocks.Op(
            kind="strike-insert", target=target, needle="$10,000", payload="$12,000"
        )
        atom = side.reencoder.Atom(
            rule_name="cap",
            path="versions[0].formula",
            kind="amount",
            text="10000",
            rule_source=source,
            **atom_extra,
        )
        return side.reencoder.reencode_rule_file(
            text, [op], [atom], effective_from=date(2027, 1, 1)
        )

    old = run(main)
    new = run(HERE, corpus_citation_path=atom_path)
    assert set(new.patched_rules) <= set(old.patched_rules)
    if new.patched_rules:
        assert new.patched_yaml == old.patched_yaml
    counts["reencode: cases"] += 1
    counts["reencode: patched on both"] += bool(new.patched_rules)
    counts["reencode: patched on main only"] += (
        bool(old.patched_rules) and not new.patched_rules
    )
