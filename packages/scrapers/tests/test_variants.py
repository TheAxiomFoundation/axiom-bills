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

import hashlib
import json
import sqlite3
from datetime import date
from pathlib import Path
from textwrap import dedent

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

from axiom_bills._common.corpus_client import citation_to_path
from axiom_bills._common.variants import FINGERPRINT_SCHEME, compute_for_bill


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
                "scope_source": "block",
                "scope_path": citation_to_path(citation),
            }],
        }],
    })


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


@settings(suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(status_date=st.dates(min_value=date(2026, 6, 2), max_value=date(2030, 1, 1)))
def test_auto_effective_date_stays_stable_on_status_update(conn, status_date):
    # Hypothesis reuses the connection. Start each example from the same variant inputs.
    conn.execute("DELETE FROM rule_variants")
    conn.execute("UPDATE bills SET current_status_at='2026-06-01 00:00:00' WHERE id='b1'")
    assert compute_for_bill(conn, "b1")["substitution"] == 1
    before = dict(_variant(conn))
    assert before["effective_from"] == "2026-06-01"

    conn.execute("UPDATE bills SET current_status_at=? WHERE id='b1'", (status_date.isoformat(),))
    counts = compute_for_bill(conn, "b1")

    assert counts["unchanged"] == 1
    assert counts["substitution"] == 0
    assert dict(_variant(conn)) == before


@pytest.mark.parametrize(
    "source", ["note", "null-path", "sibling-path", "duplicate", "missing", "codified"],
)
def test_head_does_not_auto_patch_the_misclassified_legacy_note(conn, source):
    # Old diff serialization kept the instruction without its header and
    # classified both forms as the codified section.
    instruction = 'is amended by striking "$600" and inserting "$750".'
    text = 'Section 32 of title 26, United States Code, ' + instruction
    if source in ("note", "null-path", "sibling-path"):
        text = 'Section 101 of the Example Act (26 U.S.C. 32 note) ' + instruction
    elif source == "duplicate":
        text += '\n\nSection 101(a) of the Example Act (26 U.S.C. 32 note) ' + instruction
    text_sha = hashlib.sha256(text.encode()).hexdigest()
    diffs = json.loads(_diffs_payload(text_sha=text_sha, citation="26 USC 32"))
    section = diffs["sections"][0]
    section.update(block_raw=None, citation_path="us/statute/26/32")
    del section["applied_ops"][0]["scope_path"]
    section["applied_ops"][0].update(
        raw='by striking "$600" and inserting "$750"', scope_source="block"
    )
    if source in ("null-path", "sibling-path"):
        section["applied_ops"][0]["scope_path"] = (
            None if source == "null-path" else "us/statute/26/33"
        )
    if source == "duplicate":
        diffs["sections"].append(section)
    conn.execute("UPDATE bills SET diffs=? WHERE id='b1'", (json.dumps(diffs),))
    if source != "missing":
        conn.execute(
            """INSERT INTO bill_texts
               (id, bill_id, version_label, source_url, format, text, text_sha256)
               VALUES ('text1', 'b1', 'introduced', 'https://example.gov/text', 'txt', ?, ?)""",
            (text, text_sha),
        )

    counts = compute_for_bill(conn, "b1")

    if source == "codified":
        assert counts["substitution"] == 1
        assert _variant(conn)["proposed_by"] == "auto"
    else:
        assert counts["substitution"] == 0
        assert _variant(conn)["patched_yaml"] is None
        assert _variant(conn)["proposed_by"] is None
        assert "scope" in _variant(conn)["note"]


@pytest.mark.parametrize("scope_source", ["sliced", "unscoped"])
def test_current_codified_fallback_can_auto_patch(conn, scope_source):
    diffs = json.loads(_diffs_payload())
    diffs["sections"][0]["applied_ops"][0].update(
        scope_source=scope_source, scope_path=None,
    )
    conn.execute("UPDATE bills SET diffs=? WHERE id='b1'", (json.dumps(diffs),))

    assert compute_for_bill(conn, "b1")["substitution"] == 1
    assert _variant(conn)["proposed_by"] == "auto"


def test_current_auto_patch_is_refreshed_when_indexed_scope_changes(conn):
    assert compute_for_bill(conn, "b1")["substitution"] == 1
    before = _variant(conn)
    conn.execute(
        "UPDATE encoded_rule_atoms SET corpus_citation_path='us/session-law/117-2/9621'"
    )

    assert compute_for_bill(conn, "b1")["structural"] == 1

    variant = _variant(conn)
    assert variant["source_ops_fingerprint"] == before["source_ops_fingerprint"]
    assert variant["patched_yaml"] is None
    assert variant["proposed_by"] is None


def test_unchanged_inputs_never_gain_an_automatic_substitution(conn):
    """Main keeps the stored row while the fingerprint holds; so does this branch.

    A later index change that would now allow a patch is not a bill change.
    The stored review row stays until the inputs move.
    """
    conn.execute(
        "UPDATE encoded_rule_atoms SET corpus_citation_path='us/session-law/117-2/9621'"
    )
    assert compute_for_bill(conn, "b1")["structural"] == 1
    before = dict(_variant(conn))
    conn.execute("UPDATE encoded_rule_atoms SET corpus_citation_path='us/statute/26/32/a'")

    assert compute_for_bill(conn, "b1")["unchanged"] == 1
    assert dict(_variant(conn)) == before


def test_whole_file_patch_is_withdrawn_when_codified_atom_leaves_scope(conn, tmp_path):
    baseline_yaml = BASELINE_YAML.replace(
        "The credit is $600.", "The credit is $600 and the maximum is $700."
    )
    baseline_yaml += "      - effective_from: 2021-01-01\n        formula: 700\n"
    (tmp_path / "rulespec-us/statutes/26/32.yaml").write_text(baseline_yaml)
    conn.execute(
        "UPDATE encoded_rule_atoms SET corpus_citation_path='us/statute/26/32/a' WHERE id='a1'"
    )
    conn.execute(
        """INSERT INTO encoded_rule_atoms
           (id, rule_id, atom_path, atom_kind, text, corpus_citation_path)
           VALUES ('a2', 'r1', 'versions[1].formula', 'amount', '700', 'us/statute/26/32/a')"""
    )
    diffs = json.loads(_diffs_payload())
    ops = diffs["sections"][0]["applied_ops"]
    ops.append(dict(ops[0], needle="$700", payload="$850"))
    conn.execute("UPDATE bills SET diffs=? WHERE id='b1'", (json.dumps(diffs),))
    assert compute_for_bill(conn, "b1")["substitution"] == 1
    before = _variant(conn)
    assert before["diff_summary"] == "$600 → $750; $700 → $850"
    assert "850" in before["patched_yaml"]

    conn.execute(
        "UPDATE encoded_rule_atoms SET corpus_citation_path='us/statute/26/32/b' WHERE id='a2'"
    )
    conn.execute("UPDATE bills SET current_status_at='2027-01-01' WHERE id='b1'")
    assert compute_for_bill(conn, "b1")["structural"] == 1
    updated = _variant(conn)
    assert updated["id"] == before["id"]
    assert updated["source_ops_fingerprint"] == before["source_ops_fingerprint"]
    assert updated["effective_from"] == before["effective_from"]
    assert updated["patched_rule_names"] == "[]"
    assert updated["diff_summary"] is None
    assert updated["patched_yaml"] is None
    assert updated["proposed_by"] is None
    assert "proof for a matched atom requires review" in updated["note"]
    assert compute_for_bill(conn, "b1")["unchanged"] == 1

    conn.execute("DELETE FROM rule_variants")
    conn.execute("UPDATE bills SET current_status_at='2026-06-01' WHERE id='b1'")
    assert compute_for_bill(conn, "b1")["structural"] == 1
    assert _variant(conn)["patched_yaml"] is None


def _set_note_encoding(conn, tmp_path):
    baseline_yaml = BASELINE_YAML.replace("26 USC 32(a)", "26 USC 32 note")
    baseline_yaml = baseline_yaml.replace(
        'text: "600"',
        'text: "600"\n              corpus_citation_path: us/statute/26/32/a\n'
        '          - path: description\n            kind: description\n'
        '            source:\n              text: "Note description"\n'
        '              corpus_citation_path: us/statute/26/32/note/1',
    )
    (tmp_path / "rulespec-us/statutes/26/32.yaml").write_text(baseline_yaml)
    conn.execute("UPDATE axiom_encodings SET citation='26 USC 32 note' WHERE id='e1'")
    conn.execute("UPDATE encoded_rules SET rule_source='26 USC 32 note' WHERE id='r1'")
    conn.execute(
        "UPDATE encoded_rule_atoms SET corpus_citation_path='us/statute/26/32/a' WHERE id='a1'"
    )


def _persist_note_scalar(conn):
    diffs = json.loads(_diffs_payload(citation="26 USC 32 note(1)"))
    section = diffs["sections"][0]
    path = "us/statute/26/32/note/1"
    section.update(in_corpus=True, exact_corpus_match=True, sliced_subsection=False,
                   matched_corpus_path=path, citation_path=path)
    section["applied_ops"][0].update(scope_source="block", scope_path=path)
    conn.execute("UPDATE bills SET diffs=? WHERE id='b1'", (json.dumps(diffs),))


def test_note_scalar_persisted_ops_need_review(conn, tmp_path):
    """Exact corpus edit, but the matching amount atom cites the codified sibling."""
    _set_note_encoding(conn, tmp_path)
    _persist_note_scalar(conn)
    counts = compute_for_bill(conn, "b1")
    v = _variant(conn)
    assert counts["structural"] == 1
    assert v["patched_yaml"] is None
    assert v["proposed_by"] is None
    assert "needs review" in v["note"].lower()


def test_verified_note_op_does_not_call_auto_patcher(conn, tmp_path, monkeypatch):
    from axiom_bills._common import variants

    _set_note_encoding(conn, tmp_path)
    _persist_note_scalar(conn)

    def forbidden(*args, **kwargs):
        pytest.fail("persisted note ops must not reach the automatic RuleSpec patcher")

    monkeypatch.setattr(variants, "reencode_rule_file", forbidden)
    assert compute_for_bill(conn, "b1")["structural"] == 1
    assert _variant(conn)["patched_yaml"] is None


def test_direct_historical_note_strike_is_not_verified_applied_input(conn, tmp_path):
    from .test_section_preservation import _historical_note_strike

    _set_note_encoding(conn, tmp_path)
    _, section = _historical_note_strike()
    diffs = {"sections": [section]}
    conn.execute("UPDATE bills SET diffs=? WHERE id='b1'", (json.dumps(diffs),))
    compute_for_bill(conn, "b1")
    v = _variant(conn)
    assert v["tier"] == "structural"
    assert v["patched_yaml"] is None
    assert "no verified applied corpus edit" in v["note"].lower()

    # The legacy applied flag did not confer proof: the proposal sees the
    # same inputs as an explicitly unapplied instruction.
    section["unapplied_ops"] = section.pop("applied_ops")
    conn.execute("UPDATE bills SET diffs=? WHERE id='b1'", (json.dumps(diffs),))
    compute_for_bill(conn, "b1")
    assert _variant(conn)["source_ops_fingerprint"] == v["source_ops_fingerprint"]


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


@pytest.mark.parametrize("legacy", [False, True], ids=["v2", "pre-scheme"])
def test_unverified_note_fingerprint_transition_redrafts_without_supersession(
    conn, tmp_path, legacy
):
    from axiom_bills._common.reencoder import Op
    from axiom_bills._common.variants import _legacy_ops_fingerprint, _ops_fingerprint

    _set_note_encoding(conn, tmp_path)
    _persist_note_scalar(conn)
    compute_for_bill(conn, "b1")
    before = _variant(conn)
    padded_target = Op("strike-insert", "26 USC 32 note ( 1 )", "$600", "$750")
    # v2 hashes the literal target text. The old spelling therefore has
    # a different hash although the operation represents the same edit.
    old_ops = [(padded_target, "", True)]
    old_fp = (
        _legacy_ops_fingerprint(old_ops, before["baseline_yaml"])
        if legacy else _ops_fingerprint(old_ops, before["baseline_yaml"])
    )
    assert before["source_ops_fingerprint"] != old_fp
    _store_llm_draft(conn, old_fp)

    compute_for_bill(conn, "b1")

    v = _variant(conn)
    assert v["source_ops_fingerprint"] == before["source_ops_fingerprint"]
    assert v["patched_yaml"] is None
    assert v["proposed_by"] is None
    assert "Superseded" not in (v["note"] or "")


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
    from axiom_bills._common.reencoder import Op
    from axiom_bills._common.variants import _ops_fingerprint
    op = Op(kind="strike-insert", target="26 USC 32(a)", needle="$600",
            payload="$750")
    assert _ops_fingerprint(
        [(op, "by striking $600", True)], "format: rulespec/v1\n",
        ("SEC. 2. AMENDMENT.",),
    ) == ("v2:198677f134eca4a4d4741c767ee71a7ba53b901103719296d4090473ef652367")


def test_legacy_fingerprint_matches_the_pre_scheme_definition():
    """Values computed by the definition at cbf7408, before the scheme
    existed; stored drafts from then carry exactly these."""
    from axiom_bills._common.reencoder import Op
    from axiom_bills._common.variants import _legacy_ops_fingerprint
    op = Op(kind="strike-insert", target="26 USC 32(a)", needle="$600",
            payload="$750")
    ops = [(op, "any raw text", True)]
    assert _legacy_ops_fingerprint(ops, "format: rulespec/v1\n") == (
        "9f37cea446b8846d349e374f2b4afef43f37005274e19199740d074b2c0dc474")
    assert _legacy_ops_fingerprint(ops, None) == (
        "0d2e8b81316dc128cb1540238f2d23aef978e843e8b1c629baaf7bd1973accbd")

