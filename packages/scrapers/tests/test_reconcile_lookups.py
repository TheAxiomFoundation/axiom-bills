"""Reconciliation lookups against the local corpus and encoding indexes."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from axiom_bills._common.encodings import parse_citation_from_path
from axiom_bills._common.reconcile_llm import _execute_lookup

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


def _cache_provision(conn, path, citation, body):
    conn.execute(
        """
        INSERT INTO corpus_provisions (citation_path, citation, jurisdiction, doc_type, body)
        VALUES (?, ?, 'us', 'statute', ?)
        """,
        (path, citation, body),
    )


def _index_encoding(conn, file_path):
    kind, citation = parse_citation_from_path(Path(file_path))
    conn.execute(
        """
        INSERT INTO axiom_encodings (id, jurisdiction, repo, kind, citation, file_path)
        VALUES ('e1', 'us', 'rulespec-us', ?, ?, ?)
        """,
        (kind, citation, file_path),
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
def test_lookup_rejects_session_law_note(conn, tool, miss):
    _cache_provision(conn, "us/statute/26/32", "26 USC 32", "Codified section")
    _index_encoding(conn, "statutes/26/32.yaml")
    result = _execute_lookup(conn, None, tool, {"citation": "26 U.S.C. § 32 (a) note"})
    assert result.startswith(miss)


def test_lookup_rules_accepts_hyphenated_section_citation(conn):
    _index_encoding(conn, "statutes/42/300hh-14/b.yaml")
    result = _execute_lookup(conn, None, "lookup_rules", {"citation": "42 U.S.C. § 300hh-14 (b)"})
    assert [entry["citation"] for entry in json.loads(result)] == ["42 USC 300hh-14(b)"]
