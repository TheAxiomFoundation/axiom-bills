"""Tests for the variant batch step (variants.py).

The reencoder core has its own tests; these cover the storage
behavior the iterative loop depends on:

* recomputing with unchanged inputs preserves the row — including an
  LLM-proposed patched_yaml (regression: recomputes used to null it),
* a changed bill text / ops set invalidates the row and clears the
  stale proposal so propose-llm-variants re-proposes,
* variants for files the bill no longer touches are removed.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from textwrap import dedent

import pytest
from hypothesis import HealthCheck, example, given, settings, strategies as st

from axiom_bills._common import diff_precompute, variants_llm
from axiom_bills._common.encodings import parse_citation_from_path
from axiom_bills._common.reencoder import Op
from axiom_bills._common.variants import (
    FINGERPRINT_SCHEME,
    _hash_ops,
    _ops_fingerprint,
    _v2_fingerprints,
    compute_for_bill,
)


MIGRATIONS = Path(__file__).resolve().parents[3] / "db" / "migrations"
# The full chain contains state-coverage seed files with (tolerated)
# duplicate-column errors; apply just the schema the variant path needs.
SCHEMA_MIGRATIONS = [
    "001_init.sql",
    "004_encodings_and_citations.sql",
    "006_encoded_rules.sql",
    "007_rule_variants.sql",
    "008_rule_variant_provenance.sql",
    "056_variant_source_tracking.sql",
    "062_variant_legacy_fingerprint.sql",
]

BASELINE_YAML = dedent("""\
    format: rulespec/v1
    module:
      source_verification:
        corpus_citation_path: us/statute/26/32
      summary: |-
        The credit is $600.
    rules:
      - name: example_credit_amount
        kind: parameter
        source: 26 USC 32(a)
        dtype: Money
        metadata:
          proof:
            atoms:
              - path: versions[0].formula
                kind: amount
                source:
                  text: "600"
        versions:
          - effective_from: 2020-01-01
            formula: 600
""")

# Independently captured from the unmodified v2 writer at 4edab4a5.
V2_NOTE_FINGERPRINT = "v2:d524c1ac0748f236a4917bccaf020a4ec341939ae68ab2c6255a3239ea7cd92a"
V2_UPPERCASE_NOTE_FINGERPRINT = "v2:7b338f6ff7c9713b473da1961dc39b86a0d1e3549975c3fde755b262ae841b61"
V2_MIXED_CASE_NOTE_FINGERPRINT = "v2:b230dc4db148a00d2b9f071bdb9b76018c4c0e88e1e0b6565b52c6b4f4489caa"
V2_MULTIPLE_NOTE_CASES_FINGERPRINT = (
    "v2:d4fe4de9b706ff05c72849af7a4cd1aa0a86f8eff264ad891f409c246f65dbf6"
)
# These hashes use the historical operation target "26 USC 32 note (1)".
V2_SPACED_NOTE_FINGERPRINT = (
    "v2:561392989d27a73bd9c1dcf16e20788c8a3de4a492169b8d263d4834d3bfaa2f"
)
# The old writer retained spacing in and between nested note labels.
V2_NESTED_NOTE_FINGERPRINT = (
    "v2:7b0638a7426fe8bd5c07cfbadbca398099df72cf4adf337ae520e4aa6e3a60b5"
)
V2_PADDED_NOTE_LABEL_FINGERPRINT = (
    "v2:ea67aa287414011e733ef62a0c88af833f46e5d988fc8980541f9846ff3f7648"
)
LEGACY_SPACED_NOTE_FINGERPRINT = (
    "abc3c0ad6a765166997750ab44cb2c3aadf1a762ef90f5b89ca3d471e3169fb1"
)


def _diffs_payload(needle: str = "$600", payload: str = "$750",
                   text_sha: str = "sha-v1", *, citation: str = "26 USC 32(a)") -> str:
    return json.dumps({
        "source_text_sha256": text_sha,
        "sections": [{
            "citation": citation,
            "applied_ops": [{
                "kind": "strike-insert",
                "target": citation,
                "needle": needle,
                "payload": payload,
            }],
        }],
    })


def _note_diffs_payload(citation: str, *, payload: str = "$750") -> str:
    diffs = json.loads(_diffs_payload(payload=payload, citation=citation))
    section = diffs["sections"][0]
    (op,) = section.pop("applied_ops")
    section["unapplied_ops"] = [dict(op, raw="by striking $600 and inserting $750")]
    return json.dumps(diffs)


def _multiple_note_ops_payload(citation: str) -> str:
    diffs = json.loads(_note_diffs_payload(citation))
    diffs["sections"][0]["unapplied_ops"].append({
        "kind": "strike-insert", "target": citation, "needle": "$700", "payload": "$875",
        "raw": "by striking $700 and inserting $875",
    })
    return json.dumps(diffs)


@pytest.fixture
def conn(tmp_path, monkeypatch):
    db = sqlite3.connect(":memory:", isolation_level=None)
    db.row_factory = sqlite3.Row
    for name in SCHEMA_MIGRATIONS:
        db.executescript((MIGRATIONS / name).read_text())

    repo_root = tmp_path / "rulespec-us"
    (repo_root / "statutes" / "26").mkdir(parents=True)
    (repo_root / "statutes" / "26" / "32.yaml").write_text(BASELINE_YAML)
    monkeypatch.setenv("RULESPEC_US_ROOT", str(repo_root))

    db.execute(
        "INSERT OR IGNORE INTO jurisdictions (code, name, level, source_url)"
        " VALUES ('us', 'US', 'federal', 'https://example.gov')"
    )
    db.execute(
        "INSERT INTO sessions (id, jurisdiction, name) VALUES ('s1', 'us', '119')"
    )
    db.execute(
        """
        INSERT INTO bills (id, jurisdiction, session_id, chamber, number,
                           source_url, current_status_at, diffs)
        VALUES ('b1', 'us', 's1', 'lower', 'HR1', 'https://example.gov/hr1',
                '2026-06-01 00:00:00', ?)
        """,
        (_diffs_payload(),),
    )
    db.execute(
        """
        INSERT INTO axiom_encodings (id, jurisdiction, repo, kind, citation, file_path)
        VALUES ('e1', 'us', 'rulespec-us', 'statute', '26 USC 32(a)',
                'statutes/26/32.yaml')
        """
    )
    db.execute(
        """
        INSERT INTO encoded_rules (id, encoding_id, rule_name, rule_source)
        VALUES ('r1', 'e1', 'example_credit_amount', '26 USC 32(a)')
        """
    )
    db.execute(
        """
        INSERT INTO encoded_rule_atoms (id, rule_id, atom_path, atom_kind, text)
        VALUES ('a1', 'r1', 'versions[0].formula', 'amount', '600')
        """
    )
    yield db
    db.close()


def _variant(conn) -> sqlite3.Row:
    return conn.execute(
        "SELECT * FROM rule_variants WHERE bill_id='b1'"
    ).fetchone()


def _index_note(conn, file_path="statutes/26/32/a/note.yaml"):
    kind, citation = parse_citation_from_path(Path(file_path))
    conn.execute(
        """
        INSERT INTO axiom_encodings (id, jurisdiction, repo, kind, citation, file_path)
        VALUES ('note', 'us', 'rulespec-us', ?, ?, ?)
        """,
        (kind, citation, file_path),
    )
    return file_path, citation


def test_diff_finds_exact_note_using_path_derived_index_citation(conn, monkeypatch):
    file_path, _ = _index_note(conn)
    conn.execute(
        """INSERT INTO bill_texts (
            id, bill_id, version_label, source_url, format, text, text_sha256
        ) VALUES ('t1', 'b1', 'introduced-txt', 'u', 'txt', ?, 'sha')""",
        (
            "Section 32 of the Internal Revenue Code of 1986 (26 U.S.C. 32(a)(note)) "
            "is amended by striking ``$600'' and inserting ``$750''.",
        ),
    )
    monkeypatch.setattr(diff_precompute, "fetch_corpus", lambda citation, *, db_path: None)

    (section,) = diff_precompute.compute_one_bill(conn, "b1")["sections"]

    assert section["citation"] == "26 USC 32(a) note"
    assert section["has_rulespec"] is True
    assert section["encoding"]["file_path"] == file_path


def test_edit_inside_note_finds_enclosing_note_encoding(conn, monkeypatch):
    file_path, _ = _index_note(conn, "statutes/26/32/note.yaml")
    conn.execute(
        """INSERT INTO bill_texts (
            id, bill_id, version_label, source_url, format, text, text_sha256
        ) VALUES ('t1', 'b1', 'introduced-txt', 'u', 'txt', ?, 'sha')""",
        (
            "Section 32 of the Internal Revenue Code of 1986 (26 U.S.C. 32(note)) "
            "is amended by striking ``$600'' in paragraph (1).",
        ),
    )
    monkeypatch.setattr(diff_precompute, "fetch_corpus", lambda citation, *, db_path: None)

    payload = diff_precompute.compute_one_bill(conn, "b1")

    (section,) = payload["sections"]
    assert section["unapplied_ops"][0]["target"] == "26 USC 32 note(1)"
    assert section["encoding"]["file_path"] == file_path
    conn.execute("UPDATE bills SET diffs=? WHERE id='b1'", (json.dumps(payload),))
    assert compute_for_bill(conn, "b1")["no_op"] == 1
    assert _variant(conn)["file_path"] == file_path


@pytest.mark.parametrize("proposed_by", ["auto", "llm"])
@given(replacement=st.integers(min_value=601, max_value=999))
@example(replacement=750)
@settings(max_examples=20, suppress_health_check=(HealthCheck.function_scoped_fixture,))
def test_v2_patch_is_recomputed_when_no_longer_applicable(conn, proposed_by, replacement):
    conn.execute("DELETE FROM rule_variants")
    conn.execute("UPDATE encoded_rules SET rule_source='26 USC 32(a)'")
    conn.execute("UPDATE bills SET diffs=? WHERE id='b1'",
                 (_diffs_payload(payload=f"${replacement}"),))
    assert compute_for_bill(conn, "b1")["substitution"] == 1
    prior = _variant(conn)
    assert str(replacement) in prior["patched_yaml"]
    # This canonical codified target had the same hash under v2.
    fingerprint = "v2:" + prior["source_ops_fingerprint"].split(":")[1]
    conn.execute(
        "UPDATE rule_variants SET source_ops_fingerprint=?, proposed_by=?, tier=?",
        (fingerprint, proposed_by, "structural" if proposed_by == "llm" else "substitution"),
    )
    # A value match in the note did not justify a codified substitution.
    conn.execute("UPDATE encoded_rules SET rule_source='26 USC 32(a)(note)'")

    counts = compute_for_bill(conn, "b1")

    assert counts["unchanged"] == 0
    assert counts["no_op"] == 1
    variant = _variant(conn)
    assert variant["id"] == prior["id"]
    assert variant["source_ops_fingerprint"] == prior["source_ops_fingerprint"]
    assert (variant["tier"], variant["proposed_by"], variant["patched_yaml"]) == (
        "no_op", None, None,
    )


@pytest.mark.parametrize(
    ("prior_fingerprint", "note_path", "canonical_citation"),
    [
        (None, "statutes/26/32/a/note.yaml", "26 USC 32(a) note"),
        (V2_NOTE_FINGERPRINT, "statutes/26/32/a/note.yaml", "26 USC 32(a) note"),
        (V2_UPPERCASE_NOTE_FINGERPRINT, "statutes/26/32/NOTE.yaml", "26 USC 32 note"),
        (V2_SPACED_NOTE_FINGERPRINT, "statutes/26/32/note/1.yaml", "26 USC 32 note(1)"),
    ],
    ids=["current", "v2", "v2-uppercase", "v2-spaced-subdivision"],
)
def test_recompute_preserves_variant_for_exact_note(conn, monkeypatch, tmp_path,
                                                    prior_fingerprint, note_path,
                                                    canonical_citation):
    file_path, legacy_citation = _index_note(conn, note_path)
    baseline_path = tmp_path / "rulespec-us" / file_path
    baseline_path.parent.mkdir(parents=True)
    baseline_path.write_text(BASELINE_YAML)
    conn.execute(
        "UPDATE bills SET diffs=? WHERE id='b1'",
        (_note_diffs_payload(legacy_citation),),
    )
    compute_for_bill(conn, "b1")
    monkeypatch.setattr(
        variants_llm, "propose_via_anthropic",
        lambda **_: variants_llm.LLMProposal(
            baseline_yaml=BASELINE_YAML, patched_yaml="x: 1", model="claude",
        ),
    )
    assert variants_llm.propose_for_bill(conn, "b1")["proposed"] == 1
    if prior_fingerprint:
        conn.execute("UPDATE rule_variants SET source_ops_fingerprint=?",
                     (prior_fingerprint,))
    before = _variant(conn)
    assert before["file_path"] == file_path

    conn.execute(
        "UPDATE bills SET diffs=? WHERE id='b1'",
        (_note_diffs_payload(canonical_citation),),
    )
    counts = compute_for_bill(conn, "b1")

    assert counts.get("removed_stale", 0) == 0
    v = _variant(conn)
    assert v["id"] == before["id"]
    assert v["patched_yaml"] == before["patched_yaml"] == "x: 1"
    assert v["proposed_by"] == before["proposed_by"] == "llm"
    assert v["proposed_model"] == before["proposed_model"] == "claude"
    assert v["source_ops_fingerprint"].startswith(f"{FINGERPRINT_SCHEME}:")
    assert "Superseded" not in (v["note"] or "")


@pytest.mark.parametrize(
    ("legacy_citation", "fingerprint", "preserves_draft"),
    [
        ("26 USC 32 note (1) (A)", V2_NESTED_NOTE_FINGERPRINT, True),
        ("26 USC 32 note (1) ( A )", V2_PADDED_NOTE_LABEL_FINGERPRINT, False),
    ],
    ids=["spaced-labels", "padded-label"],
)
def test_v2_nested_note_spacing_does_not_supersede_draft(
    conn, tmp_path, legacy_citation, fingerprint, preserves_draft,
):
    file_path, canonical_citation = _index_note(conn, "statutes/26/32/note/1/A.yaml")
    baseline_path = tmp_path / "rulespec-us" / file_path
    baseline_path.parent.mkdir(parents=True)
    baseline_path.write_text(BASELINE_YAML)
    conn.execute("UPDATE axiom_encodings SET citation=? WHERE id='note'", (legacy_citation,))
    conn.execute("UPDATE bills SET diffs=? WHERE id='b1'",
                 (_note_diffs_payload(legacy_citation),))
    assert compute_for_bill(conn, "b1")["structural"] == 1
    _store_llm_draft(conn, fingerprint)
    before = _variant(conn)
    conn.execute("UPDATE bills SET diffs=? WHERE id='b1'",
                 (_note_diffs_payload(canonical_citation),))

    counts = compute_for_bill(conn, "b1")

    variant = _variant(conn)
    assert variant["id"] == before["id"]
    assert variant["source_ops_fingerprint"].startswith(f"{FINGERPRINT_SCHEME}:")
    assert "Superseded" not in (variant["note"] or "")
    if preserves_draft:
        assert counts["unchanged"] == 1
        assert variant["patched_yaml"] == before["patched_yaml"] == "x: 1"
        assert variant["proposed_by"] == "llm"
    else:
        assert counts["structural"] == 1
        assert variant["patched_yaml"] is None
        assert variant["proposed_by"] is None


def test_unverifiable_v2_note_draft_is_redrafted_without_false_supersede(conn, tmp_path):
    file_path, _ = _index_note(conn, "statutes/26/32/note.yaml")
    baseline_path = tmp_path / "rulespec-us" / file_path
    baseline_path.parent.mkdir(parents=True)
    baseline_path.write_text(BASELINE_YAML)
    conn.execute("UPDATE bills SET diffs=? WHERE id='b1'",
                 (_multiple_note_ops_payload("26 USC 32 note"),))
    assert compute_for_bill(conn, "b1")["structural"] == 1
    _store_llm_draft(conn, V2_MULTIPLE_NOTE_CASES_FINGERPRINT)

    compute_for_bill(conn, "b1")

    variant = _variant(conn)
    assert variant["patched_yaml"] is None
    assert "Superseded" not in variant["note"]


@given(
    marker=st.tuples(*(st.sampled_from((char, char.upper())) for char in "note")).map("".join),
    paragraph=st.integers(min_value=1, max_value=10),
)
@example(marker="nOtE", paragraph=1)
def test_v2_fingerprints_recover_note_marker_case(marker, paragraph):
    current = Op(kind="strike-insert", target=f"26 USC 32 note({paragraph})",
                 needle="$600", payload="$750")
    historical = Op(kind="strike-insert", target=f"26 USC 32({marker})({paragraph})",
                    needle="$600", payload="$750")
    stored = _hash_ops([(historical, "", False)], BASELINE_YAML, (), "v2", str)
    aliases = _v2_fingerprints([(current, "", False)], BASELINE_YAML, ())
    assert aliases.matches(stored) is True


@given(section=st.integers(min_value=1),
       spelling=st.sampled_from(("USC", "U.S.C.", "U. S. C..")),
       marker=st.sampled_from(("(note)", " Note", ", note")))
@example(section=32, spelling="USC", marker="(note)")
@settings(deadline=None)
def test_fingerprint_tracks_canonical_target_identity(section, spelling, marker):
    def fingerprint(target):
        op = Op(kind="strike-insert", target=target, needle="$600", payload="$750")
        return _ops_fingerprint([(op, "by striking $600", True)], BASELINE_YAML)

    canonical_note = fingerprint(f"26 USC {section}(a) note")
    assert fingerprint(f"26 {spelling} {section}(a){marker}") == canonical_note
    assert fingerprint(f"26 USC {section}(a)") != canonical_note


def test_initial_compute_records_fingerprint_and_provenance(conn):
    counts = compute_for_bill(conn, "b1")
    assert counts["variants"] == 1
    v = _variant(conn)
    assert v["tier"] == "substitution"
    assert v["patched_yaml"]  # auto-patched scalar substitution
    assert v["proposed_by"] == "auto"
    assert v["source_ops_fingerprint"]
    assert v["source_text_sha256"] == "sha-v1"


def test_recompute_with_same_inputs_is_a_no_op(conn):
    compute_for_bill(conn, "b1")
    before = dict(_variant(conn))
    counts = compute_for_bill(conn, "b1")
    assert counts["unchanged"] == 1
    assert counts["variants"] == 0
    assert dict(_variant(conn)) == before


def test_current_auto_patch_is_refreshed_when_indexed_scope_changes(conn):
    assert compute_for_bill(conn, "b1")["substitution"] == 1
    before = _variant(conn)
    conn.execute(
        "UPDATE encoded_rule_atoms SET corpus_citation_path='us/session-law/117-2/9621'"
    )

    assert compute_for_bill(conn, "b1")["no_op"] == 1

    variant = _variant(conn)
    assert variant["source_ops_fingerprint"] == before["source_ops_fingerprint"]
    assert variant["patched_yaml"] is None
    assert variant["proposed_by"] is None


def test_auto_patch_refreshes_when_one_of_two_substitutions_leaves_scope(conn, tmp_path):
    note_path = "us/statute/26/32/note/a"
    baseline_yaml = BASELINE_YAML.replace("us/statute/26/32", note_path).replace(
        "26 USC 32(a)", "26 USC 32 note",
    )
    baseline_yaml += "      - effective_from: 2021-01-01\n        formula: 700\n"
    (tmp_path / "rulespec-us/statutes/26/32.yaml").write_text(baseline_yaml)
    conn.execute("UPDATE axiom_encodings SET citation='26 USC 32 note' WHERE id='e1'")
    conn.execute("UPDATE encoded_rules SET rule_source='26 USC 32 note' WHERE id='r1'")
    conn.execute("UPDATE encoded_rule_atoms SET corpus_citation_path=? WHERE id='a1'", (note_path,))
    conn.execute(
        """INSERT INTO encoded_rule_atoms
           (id, rule_id, atom_path, atom_kind, text, corpus_citation_path)
           VALUES ('a2', 'r1', 'versions[1].formula', 'amount', '700', ?)""",
        (note_path,),
    )
    diffs = json.loads(_diffs_payload(citation="26 USC 32 note(a)"))
    ops = diffs["sections"][0]["applied_ops"]
    ops.append(dict(ops[0], needle="$700", payload="$850"))
    conn.execute("UPDATE bills SET diffs=? WHERE id='b1'", (json.dumps(diffs),))
    assert compute_for_bill(conn, "b1")["substitution"] == 1
    before = _variant(conn)
    assert before["diff_summary"] == "$600 → $750; $700 → $850"
    assert "850" in before["patched_yaml"]

    conn.execute(
        "UPDATE encoded_rule_atoms SET corpus_citation_path='us/statute/26/32/note/b' WHERE id='a2'"
    )
    counts = compute_for_bill(conn, "b1")

    updated = _variant(conn)
    assert counts["substitution"] == 1
    assert updated["id"] == before["id"]
    assert updated["source_ops_fingerprint"] == before["source_ops_fingerprint"]
    assert updated["patched_rule_names"] == before["patched_rule_names"]
    assert updated["diff_summary"] == "$600 → $750"
    assert "850" not in updated["patched_yaml"]
    assert compute_for_bill(conn, "b1")["unchanged"] == 1

    conn.execute("DELETE FROM rule_variants")
    assert compute_for_bill(conn, "b1")["substitution"] == 1
    assert updated["patched_yaml"] == _variant(conn)["patched_yaml"]


def test_recompute_preserves_llm_proposal_when_inputs_unchanged(conn):
    """Regression: recomputes used to null patched_yaml for LLM tiers."""
    compute_for_bill(conn, "b1")
    conn.execute(
        """
        UPDATE rule_variants
           SET tier='structural', patched_yaml='llm: yaml',
               proposed_by='llm', proposed_model='claude-sonnet-4-5'
         WHERE bill_id='b1'
        """
    )
    compute_for_bill(conn, "b1")
    v = _variant(conn)
    assert v["patched_yaml"] == "llm: yaml"
    assert v["proposed_by"] == "llm"


def test_changed_ops_invalidate_stale_llm_proposal(conn):
    compute_for_bill(conn, "b1")
    conn.execute(
        """
        UPDATE rule_variants
           SET tier='structural', patched_yaml='llm: yaml',
               proposed_by='llm', proposed_model='claude-sonnet-4-5'
         WHERE bill_id='b1'
        """
    )
    # Engrossed text changes the amendment: $750 → $800.
    conn.execute(
        "UPDATE bills SET diffs=? WHERE id='b1'",
        (_diffs_payload(payload="$800", text_sha="sha-v2"),),
    )
    compute_for_bill(conn, "b1")
    v = _variant(conn)
    assert v["proposed_by"] != "llm"
    assert v["source_text_sha256"] == "sha-v2"
    assert "Superseded" in (v["note"] or "")
    # Fresh auto-patch against the new ops (still scalar) replaces it.
    assert v["tier"] == "substitution"
    assert "800" in (v["patched_yaml"] or "")


def test_variant_removed_when_bill_stops_touching_file(conn):
    compute_for_bill(conn, "b1")
    assert _variant(conn) is not None
    conn.execute(
        "UPDATE bills SET diffs=? WHERE id='b1'",
        (json.dumps({"sections": [], "source_text_sha256": "sha-v3"}),),
    )
    counts = compute_for_bill(conn, "b1")
    assert counts.get("removed_stale") == 1
    assert _variant(conn) is None


def test_additive_op_creates_no_variants_for_descendant_files(conn):
    """Regression (H.R.372): an add-end against the parent section used
    to create a no-content variant for every nested encoded file."""
    conn.execute(
        """
        INSERT INTO axiom_encodings (id, jurisdiction, repo, kind, citation, file_path)
        VALUES ('e2', 'us', 'rulespec-us', 'statute', '26 USC 32(a)(1)',
                'statutes/26/32/a/1.yaml')
        """
    )
    conn.execute(
        "UPDATE bills SET diffs=? WHERE id='b1'",
        (json.dumps({
            "source_text_sha256": "sha-add",
            "sections": [{
                "citation": "26 USC 32",
                "applied_ops": [{
                    "kind": "add-end",
                    "target": "26 USC 32",
                    "needle": "",
                    "payload": "(9) New paragraph text.",
                }],
            }],
        }),),
    )
    compute_for_bill(conn, "b1")
    rows = conn.execute(
        "SELECT file_path FROM rule_variants WHERE bill_id='b1'"
    ).fetchall()
    # Neither 32.yaml's descendants nor 32(a)(1) get a variant; the
    # section itself has no exact/ancestor encoding here, so nothing at
    # all is produced — new provisions go to the encoder backlog.
    assert [r["file_path"] for r in rows] == []


def test_modifying_op_still_reaches_descendant_files(conn):
    conn.execute(
        "UPDATE bills SET diffs=? WHERE id='b1'",
        (json.dumps({
            "source_text_sha256": "sha-mod",
            "sections": [{
                "citation": "26 USC 32",
                "applied_ops": [{
                    "kind": "strike-insert",
                    "target": "26 USC 32",
                    "needle": "$600",
                    "payload": "$750",
                }],
            }],
        }),),
    )
    counts = compute_for_bill(conn, "b1")
    assert counts["variants"] == 1
    v = _variant(conn)
    assert v["file_path"] == "statutes/26/32.yaml"


def test_unapplied_ops_create_needs_review_variant(conn):
    """Regression: instructions that failed to auto-apply to corpus text
    (every redesignate, drift cases) produced no variant at all — the
    bill silently vanished from the re-encode trigger."""
    conn.execute(
        "UPDATE bills SET diffs=? WHERE id='b1'",
        (json.dumps({
            "source_text_sha256": "sha-un",
            "sections": [{
                "citation": "26 USC 32(a)",
                "applied_ops": [],
                "unapplied_ops": [{
                    "kind": "redesignate",
                    "target": "26 USC 32(a)",
                    "needle": "",
                    "payload": "",
                    "note": "redesignation is not auto-applied",
                }],
            }],
        }),),
    )
    counts = compute_for_bill(conn, "b1")
    assert counts["variants"] == 1
    v = _variant(conn)
    assert v["tier"] == "structural"
    assert v["patched_yaml"] is None
    assert "could not be auto-applied" in v["note"]
    assert v["baseline_yaml"]  # UI still gets the Current tab


def test_unapplied_op_flip_invalidates_variant(conn):
    """An op moving between applied and unapplied changes the meaning —
    the fingerprint must catch it."""
    compute_for_bill(conn, "b1")
    fp1 = _variant(conn)["source_ops_fingerprint"]
    payload = json.loads(conn.execute(
        "SELECT diffs FROM bills WHERE id='b1'").fetchone()["diffs"])
    sec = payload["sections"][0]
    sec["unapplied_ops"] = sec.pop("applied_ops")
    sec["applied_ops"] = []
    conn.execute("UPDATE bills SET diffs=? WHERE id='b1'",
                 (json.dumps(payload),))
    compute_for_bill(conn, "b1")
    v = _variant(conn)
    assert v["source_ops_fingerprint"] != fp1
    assert v["patched_yaml"] is None


def test_missing_baseline_records_no_op(conn, monkeypatch, tmp_path):
    monkeypatch.setenv("RULESPEC_US_ROOT", str(tmp_path / "nowhere"))
    counts = compute_for_bill(conn, "b1")
    assert counts["no_op"] == 1
    v = _variant(conn)
    assert v["tier"] == "no_op"
    assert "not on disk" in v["note"]


def test_changed_verbatim_instruction_invalidates_variant(conn):
    """The LLM proposal prompt reads each op's verbatim bill text, so a
    parse that reads the same fields out of different text is a
    different input even though the reencoder cannot tell."""
    compute_for_bill(conn, "b1")
    fp1 = _variant(conn)["source_ops_fingerprint"]
    payload = json.loads(conn.execute(
        "SELECT diffs FROM bills WHERE id='b1'").fetchone()["diffs"])
    for op in payload["sections"][0]["applied_ops"]:
        op["raw"] = (op.get("raw") or "") + " (as amended by section 3)"
    conn.execute("UPDATE bills SET diffs=? WHERE id='b1'",
                 (json.dumps(payload),))
    compute_for_bill(conn, "b1")
    assert _variant(conn)["source_ops_fingerprint"] != fp1


def test_changed_unapplied_verbatim_instruction_invalidates_variant(conn):
    """Same rule on the unapplied branch."""
    compute_for_bill(conn, "b1")
    payload = json.loads(conn.execute(
        "SELECT diffs FROM bills WHERE id='b1'").fetchone()["diffs"])
    sec = payload["sections"][0]
    sec["unapplied_ops"] = sec.pop("applied_ops")
    sec["applied_ops"] = []
    conn.execute("UPDATE bills SET diffs=? WHERE id='b1'",
                 (json.dumps(payload),))
    compute_for_bill(conn, "b1")
    fp_unapplied = _variant(conn)["source_ops_fingerprint"]
    for op in sec["unapplied_ops"]:
        op["raw"] = (op.get("raw") or "") + " (as amended)"
    conn.execute("UPDATE bills SET diffs=? WHERE id='b1'",
                 (json.dumps(payload),))
    compute_for_bill(conn, "b1")
    assert _variant(conn)["source_ops_fingerprint"] != fp_unapplied


def test_changed_block_raw_invalidates_variant(conn):
    """The proposal prompt prepends the section's raw amendment block."""
    compute_for_bill(conn, "b1")
    fp1 = _variant(conn)["source_ops_fingerprint"]
    payload = json.loads(conn.execute(
        "SELECT diffs FROM bills WHERE id='b1'").fetchone()["diffs"])
    payload["sections"][0]["block_raw"] = "SEC. 2. AMENDMENT. Section 32 is amended..."
    conn.execute("UPDATE bills SET diffs=? WHERE id='b1'",
                 (json.dumps(payload),))
    compute_for_bill(conn, "b1")
    fp2 = _variant(conn)["source_ops_fingerprint"]
    assert fp2 != fp1
    payload["sections"][0]["block_raw"] = "SEC. 2. AMENDMENT. Section 32 is amended, as follows..."
    conn.execute("UPDATE bills SET diffs=? WHERE id='b1'",
                 (json.dumps(payload),))
    compute_for_bill(conn, "b1")
    assert _variant(conn)["source_ops_fingerprint"] != fp2


def test_fingerprint_carries_the_scheme(conn):
    compute_for_bill(conn, "b1")
    assert _variant(conn)["source_ops_fingerprint"].startswith(
        f"{FINGERPRINT_SCHEME}:")


def _store_llm_draft(conn, fingerprint: str) -> None:
    conn.execute(
        "UPDATE rule_variants SET source_ops_fingerprint = ?,"
        " proposed_by = 'llm', proposed_model = 'claude',"
        " patched_yaml = 'x: 1'",
        (fingerprint,),
    )


def test_definition_change_alone_is_redrafted_without_a_superseded_note(conn):
    """A draft stored under the pre-scheme definition, for inputs that have
    not changed: its stored fingerprint equals today's inputs under that
    definition. It is redrafted, but not marked superseded."""
    compute_for_bill(conn, "b1")
    legacy = _variant(conn)["legacy_ops_fingerprint"]
    assert legacy and not legacy.startswith(f"{FINGERPRINT_SCHEME}:")
    _store_llm_draft(conn, legacy)
    compute_for_bill(conn, "b1")
    v = _variant(conn)
    assert v["proposed_by"] != "llm"          # the LLM draft was replaced
    assert v["source_ops_fingerprint"].startswith(f"{FINGERPRINT_SCHEME}:")
    assert "Superseded" not in (v["note"] or "")


def test_legacy_note_spelling_change_is_redrafted_without_supersede(conn, tmp_path):
    file_path, _ = _index_note(conn, "statutes/26/32/note/1.yaml")
    baseline_path = tmp_path / "rulespec-us" / file_path
    baseline_path.parent.mkdir(parents=True)
    baseline_path.write_text(BASELINE_YAML)
    conn.execute("UPDATE bills SET diffs=? WHERE id='b1'",
                 (_note_diffs_payload("26 USC 32 note(1)"),))
    assert compute_for_bill(conn, "b1")["structural"] == 1
    _store_llm_draft(conn, LEGACY_SPACED_NOTE_FINGERPRINT)

    compute_for_bill(conn, "b1")

    variant = _variant(conn)
    assert variant["patched_yaml"] is None
    assert "Superseded" not in variant["note"]


def test_older_scheme_draft_for_changed_inputs_is_marked_superseded(conn):
    """A pre-scheme draft whose inputs did change is still a real change,
    so the stale signal survives the scheme change."""
    compute_for_bill(conn, "b1")
    _store_llm_draft(conn, "0" * 64)
    compute_for_bill(conn, "b1")
    assert "Superseded" in (_variant(conn)["note"] or "")


def test_current_scheme_change_still_marks_superseded(conn):
    compute_for_bill(conn, "b1")
    _store_llm_draft(conn, f"{FINGERPRINT_SCHEME}:" + "0" * 64)
    compute_for_bill(conn, "b1")
    assert "Superseded" in (_variant(conn)["note"] or "")


def test_inputs_changed_rule():
    from axiom_bills._common.variants import inputs_changed
    cur = f"{FINGERPRINT_SCHEME}:" + "a" * 64
    assert inputs_changed(cur, cur, "l" * 64) is False
    assert inputs_changed(f"{FINGERPRINT_SCHEME}:" + "b" * 64, cur, None) is True
    assert inputs_changed("l" * 64, cur, "l" * 64) is False      # definition only
    assert inputs_changed("m" * 64, cur, "l" * 64) is True       # real change
    assert inputs_changed("m" * 64, cur, None) is False          # cannot tell
    assert inputs_changed(None, cur, "l" * 64) is False          # pre-056 row


def test_fingerprint_definition_is_pinned():
    """If this fails, the fingerprint's definition changed: bump
    FINGERPRINT_SCHEME (so stored drafts are redrafted without false
    'Superseded' flags) and update the literal."""
    op = Op(kind="strike-insert", target="26 USC 32(a)", needle="$600",
            payload="$750")
    assert _ops_fingerprint(
        [(op, "by striking $600", True)], "format: rulespec/v1\n",
        ("SEC. 2. AMENDMENT.",),
    ) == ("v3:198677f134eca4a4d4741c767ee71a7ba53b901103719296d4090473ef652367")


def test_legacy_fingerprint_matches_the_pre_scheme_definition():
    """Values computed by the definition at cbf7408, before the scheme
    existed; stored drafts from then carry exactly these."""
    from axiom_bills._common.variants import _legacy_ops_fingerprint
    op = Op(kind="strike-insert", target="26 USC 32(a)", needle="$600",
            payload="$750")
    ops = [(op, "any raw text", True)]
    assert _legacy_ops_fingerprint(ops, "format: rulespec/v1\n") == (
        "9f37cea446b8846d349e374f2b4afef43f37005274e19199740d074b2c0dc474")
    assert _legacy_ops_fingerprint(ops, None) == (
        "0d2e8b81316dc128cb1540238f2d23aef978e843e8b1c629baaf7bd1973accbd")

