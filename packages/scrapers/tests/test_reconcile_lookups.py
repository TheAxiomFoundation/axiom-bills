"""Reconciliation lookups against the local corpus and encoding indexes."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from axiom_bills._common.encodings import parse_citation_from_path
from axiom_bills._common.reconcile_llm import (
    _execute_lookup,
    _resolve_provision,
    _resolve_rules,
)

MIGRATIONS = Path(__file__).resolve().parents[3] / "db" / "migrations"


@pytest.fixture
def conn():
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        for migration in (
            "004_encodings_and_citations.sql",
            "005_corpus_provisions.sql",
            "006_encoded_rules.sql",
        ):
            conn.executescript((MIGRATIONS / migration).read_text())
        yield conn


def _cache_provision(conn, path, citation, body, *, doc_type="statute"):
    conn.execute(
        """
        INSERT INTO corpus_provisions (citation_path, citation, jurisdiction, doc_type, body)
        VALUES (?, ?, 'us', ?, ?)
        """,
        (path, citation, doc_type, body),
    )


def _index_encoding(conn, file_path, *, citation=None):
    kind, path_citation = parse_citation_from_path(Path(file_path))
    conn.execute(
        """
        INSERT INTO axiom_encodings (id, jurisdiction, repo, kind, citation, file_path)
        VALUES ('e1', 'us', 'rulespec-us', ?, ?, ?)
        """,
        (kind, citation or path_citation, file_path),
    )


@pytest.mark.parametrize(
    ("path", "citation"),
    [("us/statute/26/321", "26 USC 321"), ("us/statute/26/32/a", "26 USC 32(a)")],
    ids=("neighboring-section", "descendant-subsection"),
)
def test_lookup_provision_misses_in_sparse_cache(conn, path, citation):
    _cache_provision(conn, path, citation, "Other provision")
    result = _execute_lookup(conn, None, "lookup_provision", {"citation": "26 U.S.C. 32."})
    assert result.startswith('No provision matching "26 USC 32"')


def test_lookup_provision_prefers_exact_canonical_path(conn):
    _cache_provision(conn, "us/statute/26/32", "Section 32 of the IRC", "Requested section")
    _cache_provision(conn, "us/statute/26/32/a", "26 USC 32(a)", "Child subsection")
    result = _execute_lookup(conn, None, "lookup_provision", {"citation": "26 U.S.C. 32"})
    assert "Requested section" in result
    result = _execute_lookup(conn, None, "lookup_provision", {"citation": "26 U.S.C. 32(b)"})
    assert "Requested section" in result


def test_resolve_provision_prefers_closest_path_over_display_alias(conn):
    _cache_provision(conn, "us/statute/26/32", "26 USC 32(a)(1)", "Whole section body")
    _cache_provision(conn, "us/statute/26/32/a", "26 USC 32(a)", "Closer subsection body")
    assert "Closer subsection body" in _resolve_provision(conn, "26 USC 32(a)(1)")

    _cache_provision(conn, "us/statute/26/32/a/1", "Clause 1", "Exact clause body")
    assert "Exact clause body" in _resolve_provision(conn, "26 USC 32(a)(1)")


def test_lookup_rules_accepts_dotted_title_only_citation(conn):
    _index_encoding(conn, "statutes/26.yaml")
    result = _execute_lookup(conn, None, "lookup_rules", {"citation": "26 U.S.C."})
    assert [entry["citation"] for entry in json.loads(result)] == ["26 USC"]


@pytest.mark.parametrize(
    ("tool", "miss"),
    [
        ("lookup_provision", "No provision matching"),
        ("lookup_rules", "No encoded RuleSpec file matching"),
    ],
)
def test_lookup_does_not_use_codified_section_for_session_law_note(conn, tool, miss):
    _cache_provision(conn, "us/statute/26/32", "26 USC 32", "Codified section")
    _index_encoding(conn, "statutes/26/32.yaml")
    result = _execute_lookup(conn, None, tool, {"citation": "26 U.S.C. § 32 (a) note"})
    assert result.startswith(miss)


@pytest.mark.parametrize(
    ("query", "indexed_citation"),
    [
        ("26 U.S.C. § 32 (note)", "26 USC 32"),
        ("26 U.S.C. § 32 (a), note", "26 USC 32"),
        ("26 USC 32", "26 USC 32(a) note"),
        ("26 USC 32", "26 USC 32(a)(note)"),
    ],
    ids=("parenthesized-query", "comma-query", "bare-index", "parenthesized-index"),
)
def test_resolve_rules_does_not_cross_note_boundary(conn, query, indexed_citation):
    _index_encoding(conn, "statutes/26/32.yaml", citation=indexed_citation)
    assert _resolve_rules(conn, None, query).startswith(
        "No encoded RuleSpec file matching"
    )


def test_resolve_rules_accepts_equivalent_path_derived_note_citation(conn):
    _index_encoding(conn, "statutes/26/32/a/note.yaml")
    result = _resolve_rules(conn, None, "26 U.S.C. § 32 (a), note")
    assert [entry["citation"] for entry in json.loads(result)] == ["26 USC 32(a)(note)"]


def test_resolve_rules_filters_mixed_sources_within_an_encoding(conn):
    _index_encoding(conn, "statutes/26/32.yaml")
    conn.executemany(
        "INSERT INTO encoded_rules (id, encoding_id, rule_name, rule_source) "
        "VALUES (?, 'e1', ?, ?)",
        [("r1", "statute_rule", "26 USC 32(a)"), ("r2", "note_rule", "26 USC 32(a) note")],
    )
    (encoding,) = json.loads(_resolve_rules(conn, None, "26 USC 32"))
    assert [rule["name"] for rule in encoding["rules"]] == ["statute_rule"]

    conn.execute("UPDATE axiom_encodings SET citation = '26 USC 32(a) note'")
    (encoding,) = json.loads(_resolve_rules(conn, None, "26 USC 32(a)(note)"))
    assert [rule["name"] for rule in encoding["rules"]] == ["note_rule"]


@pytest.mark.parametrize(
    "cached_citation",
    ["26 USC 32", "26 USC 32 note"],
    ids=("section-label", "legacy-note-alias"),
)
def test_resolve_provision_does_not_use_codified_body_for_note(conn, cached_citation):
    _cache_provision(conn, "us/statute/26/32", cached_citation, "Codified section")
    result = _resolve_provision(conn, "26 U.S.C. § 32 (note)")
    assert result.startswith("No provision matching")

    _cache_provision(conn, "us/session-law/example/4", "26 USC 32(note)", "Session law")
    assert "Session law" in _resolve_provision(conn, "26 U.S.C. § 32 (note)")


@pytest.mark.parametrize(
    ("note_path", "doc_type"),
    [("us/statute/26/32/a/note", "statute"), ("us/statute/26/32/a", "session-law")],
    ids=("dedicated-note-path", "nonstatutory-document-type"),
)
def test_resolve_provision_does_not_use_note_body_for_codified_citation(conn, note_path, doc_type):
    _cache_provision(conn, note_path, "26 USC 32(a)(note)", "Session law", doc_type=doc_type)
    for query in ("26 USC 32(a)", "26 USC 32(a)(1)", "us/statute/26/32/a"):
        assert _resolve_provision(conn, query).startswith("No provision matching")

    _cache_provision(conn, "us/statute/26/32", "26 USC 32", "Codified section")
    assert "Codified section" in _resolve_provision(conn, "26 USC 32(a)(1)")


@pytest.mark.parametrize(
    ("path", "citation", "descendant"),
    [
        ("us/statute/26/32/a/note", "26 USC 32(a)(note)", "26 USC 32(a) note(1)"),
        ("us/statute/26/32/note/b", "26 USC 32(note)(b)", "26 USC 32 note(b)(1)"),
    ],
    ids=("subsection-note", "subdivision-of-note"),
)
def test_resolve_provision_hits_genuine_note_paths(conn, path, citation, descendant):
    _cache_provision(conn, "us/statute/26/32", "26 USC 32", "Codified section")
    # A path returned by corpus can carry a display label unlike the query.
    _cache_provision(conn, path, "Session law provision", "Session law body")

    for query in (path, citation, descendant):
        assert "Session law body" in _resolve_provision(conn, query)
    assert _resolve_provision(conn, "26 USC 32 note(z)").startswith("No provision matching")
    assert "Codified section" in _resolve_provision(conn, "26 USC 32(a)(1)")


def test_resolve_provision_finds_uppercase_legacy_note_alias(conn):
    _cache_provision(conn, "us/session-law/example/4", "26 USC 32(NOTE)(b)", "Session law body",
                     doc_type="session-law")

    assert "Session law body" in _resolve_provision(conn, "26 USC 32 note(b)")
    assert _resolve_provision(conn, "26 USC 32 note(B)").startswith("No provision matching")


def test_lookup_rules_accepts_hyphenated_section_citation(conn):
    _index_encoding(conn, "statutes/42/300hh-14/b.yaml")
    result = _execute_lookup(conn, None, "lookup_rules", {"citation": "42 U.S.C. § 300hh-14 (b)"})
    assert [entry["citation"] for entry in json.loads(result)] == ["42 USC 300hh-14(b)"]
