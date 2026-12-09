"""Tests for auto-patcher scoping, kind checking, and honest summaries."""

from __future__ import annotations

from datetime import date
from textwrap import dedent

import pytest
import yaml

from axiom_bills._common.reencoder import (
    Atom,
    Op,
    Tier,
    reencode_rule_file,
)


BASELINE = dedent("""\
    format: rulespec/v1
    module:
      summary: |-
        The cap in (a) is $10,000 and the cap in (b) is $10,000.
    rules:
      - name: cap_a
        kind: parameter
        source: 26 USC 999(a)
        versions:
          - effective_from: 2020-01-01
            formula: 10000
      - name: cap_b
        kind: parameter
        source: 26 USC 999(b)
        versions:
          - effective_from: 2020-01-01
            formula: 10000
""")

ATOMS = [
    Atom(rule_name="cap_a", path="versions[0].formula", kind="amount",
         text="10000", rule_source="26 USC 999(a)"),
    Atom(rule_name="cap_b", path="versions[0].formula", kind="amount",
         text="10000", rule_source="26 USC 999(b)"),
]


def _baseline_with_proof_paths(rule_source, paths):
    baseline = yaml.safe_load(BASELINE)
    rule = baseline["rules"][0]
    rule["source"] = rule_source
    rule["metadata"] = {"proof": {"atoms": [
        {"path": path, "source": {"corpus_citation_path": corpus_path}}
        for path, corpus_path in paths.items()
    ]}}
    return yaml.safe_dump(baseline)


def test_op_only_patches_rules_in_its_target_scope():
    """Striking $10,000 in 999(b) must not touch the 999(a) rule that
    happens to ground the same number."""
    result = reencode_rule_file(
        BASELINE,
        [Op(kind="strike-insert", target="26 USC 999(b)",
            needle="$10,000", payload="$12,000")],
        ATOMS,
        effective_from=date(2027, 1, 1),
    )
    assert result.tier == Tier.SUBSTITUTION
    assert result.patched_rules == ["cap_b"]
    data = yaml.safe_load(result.patched_yaml)
    versions = {r["name"]: len(r["versions"]) for r in data["rules"]}
    assert versions == {"cap_a": 1, "cap_b": 2}


@pytest.mark.parametrize("rule_source", ["26 USC 999 (b)", "26 USC 999 (a)"])
def test_substitution_keeps_main_reach_check_for_unnormalized_sources(rule_source):
    """Main refuses a same-section source it cannot relate; so does this branch.

    This branch's citation normalization would read "26 USC 999 (b)" as
    26 USC 999(b), which main's reach check treats as a different scope.
    """
    atoms = [Atom(rule_name="cap_b", path="versions[0].formula", kind="amount",
                  text="10000", rule_source=rule_source)]
    result = reencode_rule_file(
        BASELINE,
        [Op(kind="strike-insert", target="26 USC 999(b)", needle="$10,000", payload="$12,000")],
        atoms,
        effective_from=date(2027, 1, 1),
    )
    assert result.patched_rules == []


def test_section_level_op_patches_all_rules_in_section():
    result = reencode_rule_file(
        BASELINE,
        [Op(kind="strike-insert", target="26 USC 999",
            needle="$10,000", payload="$12,000")],
        ATOMS,
        effective_from=date(2027, 1, 1),
    )
    assert result.patched_rules == ["cap_a", "cap_b"]

@pytest.mark.parametrize(
    ("rule_source", "proof_path", "indexed"),
    [
        ("Pub. L. 117-2 § 9621", "us/session-law/117-2/9621", True),
        ("26 USC 999(a)", "us/statute/26/999/NOTE/a", True),
        ("Public Law 117–2 § 9621", None, True),
        ("P.L. No. 117-2 § 9621", None, True),
        ("Pub. L. 117-2 § 9621", None, False),
    ],
    ids=["session-law-path", "note-path", "public-law", "pl-no", "yaml-source"],
)
def test_scalar_substitution_cannot_patch_rule_grounded_in_session_law(
    rule_source, proof_path, indexed,
):
    atoms = [Atom(rule_name="cap_a", path="versions[0].formula", kind="amount",
                  text="10000", rule_source=rule_source if indexed else "")]
    baseline_yaml = _baseline_with_proof_paths(
        rule_source, {"versions[0].formula": proof_path} if proof_path else {},
    )

    result = reencode_rule_file(
        baseline_yaml,
        [Op(kind="strike-insert", target="26 USC 999", needle="$10,000", payload="$12,000")],
        atoms,
        effective_from=date(2027, 1, 1),
    )

    assert result.tier == Tier.NO_OP
    assert result.patched_rules == []
    assert result.patched_yaml == baseline_yaml


def test_scalar_substitution_rejects_note_source_with_conflicting_proof_path():
    source = "26 USC 999 note(a)"
    baseline_yaml = _baseline_with_proof_paths(
        source, {"versions[0].formula": "us/statute/26/999/NOTE/b"},
    )
    atoms = [Atom(
        rule_name="cap_a", path="versions[0].formula", kind="amount",
        text="10000", rule_source=source,
    )]

    result = reencode_rule_file(
        baseline_yaml,
        [Op(kind="strike-insert", target=source, needle="$10,000", payload="$12,000")],
        atoms,
        effective_from=date(2027, 1, 1),
    )

    assert result.tier == Tier.STRUCTURAL
    assert result.patched_rules == []
    assert "matched atom" in result.note
    assert result.patched_yaml == baseline_yaml


def test_scalar_substitution_checks_the_matched_atom_scope_within_a_rule():
    source = "26 USC 999 note"
    baseline_yaml = _baseline_with_proof_paths(
        source,
        {
            "versions[0].formula": "us/statute/26/999/note/b",
            "description": "us/statute/26/999/note/a",
        },
    )
    atoms = [Atom(
        rule_name="cap_a", path="versions[0].formula", kind="amount",
        text="10000", rule_source=source,
    )]

    result = reencode_rule_file(
        baseline_yaml,
        [Op(kind="strike-insert", target="26 USC 999 note(a)",
            needle="$10,000", payload="$12,000")],
        atoms,
        effective_from=date(2027, 1, 1),
    )

    assert result.tier == Tier.STRUCTURAL
    assert result.patched_rules == []
    assert "matched atom" in result.note
    assert result.patched_yaml == baseline_yaml


@pytest.mark.parametrize("provenance", ["index", "yaml", "compatible", "source-only"])
def test_note_scalar_substitution_waits_for_matched_atom_proof(provenance):
    """A codified amount cannot borrow note provenance from the description.

    Even explicitly compatible note evidence remains gated in the core PR.
    """
    source = "26 USC 999 note"
    target = "26 USC 999 note(a)"
    formula_path = "versions[0].formula"
    codified_path = "us/statute/26/999/a"
    note_path = "us/statute/26/999/note/a"
    proof_paths = {}
    if provenance in ("index", "yaml"):
        proof_paths["description"] = note_path
    if provenance == "yaml":
        proof_paths[formula_path] = codified_path
    elif provenance == "compatible":
        proof_paths[formula_path] = note_path
    baseline_yaml = _baseline_with_proof_paths(source, proof_paths)
    atom_kwargs = {"corpus_citation_path": codified_path} if provenance == "index" else {}
    atom = Atom("cap_a", formula_path, "amount", "10000", source, **atom_kwargs)
    op = Op(kind="strike-insert", target=target, needle="$10,000", payload="$12,000")

    result = reencode_rule_file(baseline_yaml, [op], [atom], effective_from=date(2027, 1, 1))

    assert result.tier == Tier.STRUCTURAL
    assert result.patched_rules == []
    assert result.patched_yaml == baseline_yaml
    assert not result.diff_summary
    assert "matched atom" in result.note and "review" in result.note


@pytest.mark.parametrize("provenance", ["index", "yaml"])
def test_scalar_substitution_rejects_an_atom_from_a_codified_sibling(provenance):
    source = "26 USC 999"
    formula_path = "versions[0].formula"
    sibling_path = "us/statute/26/999/b"
    proof_paths = {"description": "us/statute/26/999/a"}
    if provenance == "yaml":
        proof_paths[formula_path] = sibling_path
    baseline_yaml = _baseline_with_proof_paths(source, proof_paths)
    atom = Atom(
        rule_name="cap_a", path=formula_path, kind="amount", text="10000", rule_source=source,
        corpus_citation_path=sibling_path if provenance == "index" else None,
    )
    op = Op(kind="strike-insert", target="26 USC 999(a)", needle="$10,000", payload="$12,000")

    result = reencode_rule_file(baseline_yaml, [op], [atom], effective_from=date(2027, 1, 1))

    assert result.tier == Tier.NO_OP
    assert result.patched_rules == []
    assert result.patched_yaml == baseline_yaml


def test_atoms_without_source_stay_permissive():
    atoms = [Atom(rule_name="cap_a", path="versions[0].formula",
                  kind="amount", text="10000")]
    result = reencode_rule_file(
        BASELINE,
        [Op(kind="strike-insert", target="26 USC 999(b)",
            needle="$10,000", payload="$12,000")],
        atoms,
        effective_from=date(2027, 1, 1),
    )
    assert result.patched_rules == ["cap_a"]


@pytest.mark.parametrize("target", ["us/statute/26/999/NOTE/a", "us/session-law/1-2/3"])
def test_scalar_substitution_needs_review_for_a_raw_note_path(target):
    result = reencode_rule_file(
        BASELINE,
        [Op(kind="strike-insert", target=target, needle="$10,000", payload="$12,000")],
        [Atom("cap_a", "versions[0].formula", "amount", "10000")],
        effective_from=date(2027, 1, 1),
    )

    assert result.tier == Tier.STRUCTURAL
    assert result.patched_yaml == BASELINE
    assert result.patched_rules == []
    assert "review" in result.note


def test_needle_payload_kind_mismatch_escalates():
    """A date payload must never land in a Money formula."""
    result = reencode_rule_file(
        BASELINE,
        [Op(kind="strike-insert", target="26 USC 999(a)",
            needle="$10,000", payload="January 1, 2027")],
        ATOMS,
        effective_from=date(2027, 1, 1),
    )
    assert result.tier == Tier.STRUCTURAL
    assert "amount" in result.note and "date" in result.note


def test_diff_summary_only_lists_ops_that_patched():
    result = reencode_rule_file(
        BASELINE,
        [
            Op(kind="strike-insert", target="26 USC 999(a)",
               needle="$10,000", payload="$12,000"),
            # Parses as scalar but matches no atom — must not appear in
            # the summary as if it were applied.
            Op(kind="strike-insert", target="26 USC 999(a)",
               needle="$77", payload="$88"),
        ],
        ATOMS,
        effective_from=date(2027, 1, 1),
    )
    assert result.tier == Tier.SUBSTITUTION
    assert "$10,000 → $12,000" in result.diff_summary
    assert "$77" not in result.diff_summary
