"""Tests for hydrate-variants (Supabase → local SQLite) and scheme changes.

Hydration copies proposals whose fingerprints match the local inputs,
including equivalent v2 note citations. It marks changed inputs as
superseded for the encode queue and leaves unverifiable proposals for
redrafting. The tests mock Supabase.
"""

from __future__ import annotations

import sqlite3

import pytest

from axiom_bills._common import supabase_sync
from axiom_bills._common.amendment_blocks import parse_bill_amendments
from axiom_bills._common.variants import FINGERPRINT_SCHEME, compute_for_bill

from .test_hydrate_reconciliations import (
    SCHEMA_MIGRATIONS,
    _make_db as _make_reconcile_db,
    _patch_remote,
)
from .test_variants import (
    BASELINE_YAML,
    LEGACY_SPACED_NOTE_FINGERPRINT,
    V2_MIXED_CASE_NOTE_FINGERPRINT,
    V2_MULTIPLE_NOTE_CASES_FINGERPRINT,
    V2_NOTE_FINGERPRINT,
    V2_SPACED_NOTE_FINGERPRINT,
    V2_UPPERCASE_NOTE_FINGERPRINT,
    _index_note,
    _multiple_note_ops_payload,
    _note_diffs_payload,
)

# rule_variants gains proposed_by / proposed_model later than the
# reconciliation tests need.
MIGRATIONS = [*SCHEMA_MIGRATIONS, "008_rule_variant_provenance.sql",
              "062_variant_legacy_fingerprint.sql"]


def _make_db(tmp_path) -> str:
    return _make_reconcile_db(tmp_path, migrations=MIGRATIONS)

CURRENT = f"{FINGERPRINT_SCHEME}:" + "a" * 64


def _add_variant(db_path: str, fingerprint: str,
                 legacy: str | None = None) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO axiom_encodings (id, jurisdiction, repo, kind, citation,"
        " file_path) VALUES ('e1', 'us', 'rulespec-us', 'statute',"
        " '26 USC 32(a)', 'statutes/26/32.yaml')"
    )
    conn.execute(
        """
        INSERT INTO rule_variants (id, bill_id, encoding_id, file_path, tier,
                                   patched_rule_names, effective_from,
                                   source_ops_fingerprint,
                                   legacy_ops_fingerprint)
        VALUES ('v1', 'b1', 'e1', 'statutes/26/32.yaml', 'structural',
                '[]', '2026-01-01', ?, ?)
        """,
        (fingerprint, legacy),
    )
    conn.commit()
    conn.close()


def _variant(db_path: str) -> sqlite3.Row:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM rule_variants").fetchone()
    finally:
        conn.close()


def _remote(fingerprint: str, file_path: str = "statutes/26/32.yaml") -> list[dict]:
    return [{"bill_id": "remote-b1", "file_path": file_path,
             "patched_yaml": "x: 1", "proposed_by": "llm",
             "proposed_model": "claude", "source_ops_fingerprint": fingerprint}]


def test_matching_fingerprint_is_hydrated(tmp_path, monkeypatch):
    db_path = _make_db(tmp_path)
    _add_variant(db_path, CURRENT)
    _patch_remote(monkeypatch, _remote(CURRENT))

    counts = supabase_sync.hydrate_llm_proposals(db_path)

    assert counts["hydrated"] == 1
    assert _variant(db_path)["patched_yaml"] == "x: 1"


@pytest.mark.parametrize("payload", ["$750", "$800"], ids=["same", "changed"])
@pytest.mark.parametrize(
    ("note_path", "citation", "fingerprint"),
    [
        ("statutes/26/32/a/note.yaml", "26 USC 32(a) note", V2_NOTE_FINGERPRINT),
        ("statutes/26/32/note/1.yaml", "26 USC 32 note(1)", V2_SPACED_NOTE_FINGERPRINT),
    ],
    ids=["root-note", "spaced-subdivision"],
)
def test_v2_note_proposal_hydration(tmp_path, monkeypatch, payload, note_path, citation, fingerprint):
    db_path = _make_db(tmp_path)
    monkeypatch.setenv("RULESPEC_US_ROOT", str(tmp_path))
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        file_path, _ = _index_note(conn, note_path)
        baseline_path = tmp_path / file_path
        baseline_path.parent.mkdir(parents=True)
        baseline_path.write_text(BASELINE_YAML)
        conn.execute("UPDATE bills SET diffs=? WHERE id='b1'",
                     (_note_diffs_payload(citation, payload=payload),))
        assert compute_for_bill(conn, "b1")["structural"] == 1
    _patch_remote(monkeypatch, _remote(fingerprint, file_path))

    counts = supabase_sync.hydrate_llm_proposals(db_path)

    v = _variant(db_path)
    if payload == "$750":
        assert v["patched_yaml"] == "x: 1"
        assert v["proposed_by"] == "llm"
        assert v["proposed_model"] == "claude"
        assert counts["hydrated"] == 1
        assert counts["stale_remote"] == 0
    else:
        assert v["patched_yaml"] is None
        assert "Superseded" in v["note"]
        assert counts["stale_remote"] == 1


@pytest.mark.parametrize(
    ("note_marker", "path_marker", "fingerprint"),
    [
        ("NOTE", "NOTE", V2_UPPERCASE_NOTE_FINGERPRINT),
        ("nOtE", "note", V2_MIXED_CASE_NOTE_FINGERPRINT),
    ],
    ids=["uppercase", "mixed-case"],
)
def test_cased_v2_note_proposal_hydrates_without_supersede(
    tmp_path, monkeypatch, note_marker, path_marker, fingerprint,
):
    db_path = _make_db(tmp_path)
    monkeypatch.setenv("RULESPEC_US_ROOT", str(tmp_path))
    (block,) = parse_bill_amendments(
        f"Section 32 of the Internal Revenue Code of 1986 (26 U.S.C. 32({note_marker})) "
        "is amended by striking ``$600'' and inserting ``$750''."
    )
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        file_path, _ = _index_note(conn, f"statutes/26/32/{path_marker}.yaml")
        baseline_path = tmp_path / file_path
        baseline_path.parent.mkdir(parents=True)
        baseline_path.write_text(BASELINE_YAML)
        conn.execute("UPDATE bills SET diffs=? WHERE id='b1'",
                     (_note_diffs_payload(block.target),))
        assert compute_for_bill(conn, "b1")["structural"] == 1
    _patch_remote(monkeypatch, _remote(fingerprint, file_path))

    counts = supabase_sync.hydrate_llm_proposals(db_path)

    variant = _variant(db_path)
    assert counts["hydrated"] == 1
    assert counts["stale_remote"] == 0
    assert variant["patched_yaml"] == "x: 1"
    assert variant["proposed_by"] == "llm"
    assert "Superseded" not in (variant["note"] or "")


def test_unverifiable_v2_note_proposal_does_not_claim_supersede(tmp_path, monkeypatch):
    db_path = _make_db(tmp_path)
    monkeypatch.setenv("RULESPEC_US_ROOT", str(tmp_path))
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        file_path, _ = _index_note(conn, "statutes/26/32/note.yaml")
        baseline_path = tmp_path / file_path
        baseline_path.parent.mkdir(parents=True)
        baseline_path.write_text(BASELINE_YAML)
        conn.execute("UPDATE bills SET diffs=? WHERE id='b1'",
                     (_multiple_note_ops_payload("26 USC 32 note"),))
        assert compute_for_bill(conn, "b1")["structural"] == 1
    _patch_remote(monkeypatch, _remote(V2_MULTIPLE_NOTE_CASES_FINGERPRINT, file_path))

    counts = supabase_sync.hydrate_llm_proposals(db_path)

    variant = _variant(db_path)
    assert counts["hydrated"] == 0
    assert counts["stale_remote"] == 0
    assert counts["older_scheme"] == 1
    assert variant["patched_yaml"] is None
    assert "Superseded" not in variant["note"]


def test_changed_inputs_under_the_current_scheme_mark_superseded(
        tmp_path, monkeypatch):
    db_path = _make_db(tmp_path)
    _add_variant(db_path, CURRENT)
    _patch_remote(monkeypatch, _remote(f"{FINGERPRINT_SCHEME}:" + "b" * 64))

    counts = supabase_sync.hydrate_llm_proposals(db_path)

    assert counts["stale_remote"] == 1
    v = _variant(db_path)
    assert v["patched_yaml"] is None
    assert "Superseded" in v["note"]


def test_definition_change_alone_raises_no_stale_signal(tmp_path, monkeypatch):
    """The remote draft was fingerprinted under the pre-scheme definition,
    and today's inputs give the same value under it."""
    db_path = _make_db(tmp_path)
    _add_variant(db_path, CURRENT, legacy="c" * 64)
    _patch_remote(monkeypatch, _remote("c" * 64))

    counts = supabase_sync.hydrate_llm_proposals(db_path)

    assert counts["older_scheme"] == 1
    assert counts["stale_remote"] == 0
    v = _variant(db_path)
    assert v["patched_yaml"] is None
    assert not v["note"]


def test_legacy_note_spelling_change_raises_no_stale_signal(tmp_path, monkeypatch):
    db_path = _make_db(tmp_path)
    monkeypatch.setenv("RULESPEC_US_ROOT", str(tmp_path))
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        file_path, _ = _index_note(conn, "statutes/26/32/note/1.yaml")
        baseline_path = tmp_path / file_path
        baseline_path.parent.mkdir(parents=True)
        baseline_path.write_text(BASELINE_YAML)
        conn.execute("UPDATE bills SET diffs=? WHERE id='b1'",
                     (_note_diffs_payload("26 USC 32 note(1)"),))
        assert compute_for_bill(conn, "b1")["structural"] == 1
    _patch_remote(monkeypatch, _remote(LEGACY_SPACED_NOTE_FINGERPRINT, file_path))

    counts = supabase_sync.hydrate_llm_proposals(db_path)

    variant = _variant(db_path)
    assert counts["older_scheme"] == 1
    assert counts["stale_remote"] == 0
    assert counts["hydrated"] == 0
    assert variant["patched_yaml"] is None
    assert "Superseded" not in variant["note"]


def test_older_scheme_draft_for_changed_inputs_is_stamped(tmp_path, monkeypatch):
    db_path = _make_db(tmp_path)
    _add_variant(db_path, CURRENT, legacy="d" * 64)
    _patch_remote(monkeypatch, _remote("c" * 64))

    counts = supabase_sync.hydrate_llm_proposals(db_path)

    assert counts["stale_remote"] == 1
    assert "Superseded" in _variant(db_path)["note"]


def test_older_scheme_without_a_legacy_value_is_not_stamped(tmp_path, monkeypatch):
    db_path = _make_db(tmp_path)
    _add_variant(db_path, CURRENT, legacy=None)
    _patch_remote(monkeypatch, _remote("c" * 64))

    counts = supabase_sync.hydrate_llm_proposals(db_path)

    assert counts["older_scheme"] == 1
    assert not _variant(db_path)["note"]


def test_local_row_on_an_older_scheme_is_not_compared(tmp_path, monkeypatch):
    """A local database that has not recomputed variants since the scheme
    changed cannot be compared with a current remote draft."""
    db_path = _make_db(tmp_path)
    _add_variant(db_path, "e" * 64)
    _patch_remote(monkeypatch, _remote(CURRENT))

    counts = supabase_sync.hydrate_llm_proposals(db_path)

    assert counts["older_scheme"] == 1
    assert not _variant(db_path)["note"]
