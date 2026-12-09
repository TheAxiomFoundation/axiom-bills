"""Reconciliation lookups against the local corpus and encoding indexes."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from hypothesis import example, given, strategies as st

from axiom_bills._common.encodings import parse_citation_from_path, rule_scope_matches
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
    result = _execute_lookup(
        conn, None, "lookup_provision", {"citation": "26 U.S.C. 32."}
    )
    assert result.startswith('No provision matching "26 USC 32"')


def test_codified_lookup_keeps_main_path_fallback(conn):
    _cache_provision(
        conn, "us/statute/26/32", "Section 32 of the IRC", "Requested section"
    )
    _cache_provision(conn, "us/statute/26/32/a", "26 USC 32(a)", "Child subsection")
    result = _execute_lookup(
        conn, None, "lookup_provision", {"citation": "26 U.S.C. 32"}
    )
    assert result.startswith("No provision matching")
    result = _execute_lookup(
        conn, None, "lookup_provision", {"citation": "26 U.S.C. 32(b)"}
    )
    assert "Requested section" in result


def test_codified_lookup_keeps_main_display_match_precedence(conn):
    _cache_provision(conn, "us/statute/26/32", "26 USC 32(a)(1)", "Whole section body")
    _cache_provision(
        conn, "us/statute/26/32/a", "26 USC 32(a)", "Closer subsection body"
    )
    assert "Whole section body" in _resolve_provision(conn, "26 USC 32(a)(1)")

    _cache_provision(conn, "us/statute/26/32/a/1", "Clause 1", "Exact clause body")
    assert "Whole section body" in _resolve_provision(conn, "26 USC 32(a)(1)")


def test_resolve_provision_refuses_wrong_path_with_matching_display_citation(conn):
    _cache_provision(conn, "us/statute/26/32/b", "26 USC 32(a)", "Wrong sibling")
    query = "26 USC 32(a)"
    assert _resolve_provision(conn, query).startswith("No provision matching")

    _cache_provision(conn, "us/statute/26/32", "26 USC 32", "Containing provision")
    assert _resolve_provision(conn, query).startswith("No provision matching")
    conn.execute("DELETE FROM corpus_provisions WHERE citation_path='us/statute/26/32/b'")
    assert "Containing provision" in _resolve_provision(conn, query)


def test_lookup_rules_accepts_dotted_title_only_citation(conn):
    _index_encoding(conn, "statutes/26.yaml")
    result = _execute_lookup(conn, None, "lookup_rules", {"citation": "26 U.S.C."})
    assert [entry["citation"] for entry in json.loads(result)] == ["26 USC"]


def test_title_lookup_keeps_matching_rule(conn):
    _index_encoding(conn, "statutes/26.yaml")
    conn.executemany(
        "INSERT INTO encoded_rules (id, encoding_id, rule_name, rule_source) "
        "VALUES (?, 'e1', ?, ?)",
        [
            ("r1", "eligibility", "26 USC 32(a)"),
            ("r2", "other_title", "260 USC 32(a)"),
        ],
    )

    result = _execute_lookup(conn, None, "lookup_rules", {"citation": "26 U.S.C."})
    (encoding,) = json.loads(result)
    assert [rule["name"] for rule in encoding["rules"]] == [
        "eligibility",
        "other_title",
    ]


@given(title=st.integers(1, 50), section=st.integers(1, 9999))
@example(title=26, section=32)
def test_title_rule_scope_requires_compatible_proof(title, section):
    citation = f"{title} U.S.C."
    source = f"{title} USC {section}(a)"
    assert rule_scope_matches(citation, source, [f"us/statute/{title}/{section}/a"])
    assert not rule_scope_matches(citation, f"{title}0 USC {section}(a)", [])
    assert not rule_scope_matches(
        citation, source, [f"us/statute/{title}0/{section}/a"]
    )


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


@pytest.mark.parametrize("provenance", ["atom", "module"])
def test_codified_lookup_keeps_all_indexed_rule_provenance(conn, provenance):
    _index_encoding(conn, "statutes/26/32.yaml")
    conn.executemany(
        "INSERT INTO encoded_rules (id, encoding_id, rule_name, rule_source) "
        "VALUES (?, 'e1', ?, ?)",
        [
            ("r1", "codified_rule", "26 USC 32(a)"),
            ("r2", "session_law_rule", "Pub. L. 117-2 § 9621"),
            ("r3", "note_rule", "26 USC 32(b)"),
        ],
    )
    paths = [("r2", "us/session-law/117-2/9621"), ("r3", "us/statute/26/32/NOTE/b")]
    if provenance == "atom":
        conn.executemany(
            "INSERT INTO encoded_rule_atoms (id, rule_id, corpus_citation_path, text) "
            "VALUES ('atom-' || ?, ?, ?, '600')",
            [(rule, rule, path) for rule, path in paths],
        )
    else:
        conn.executemany(
            "UPDATE encoded_rules SET module_corpus_citation_path = ? WHERE id = ?",
            [(path, rule) for rule, path in paths],
        )

    for query in ("26 USC 32", "statutes/26/32.yaml"):
        (encoding,) = json.loads(_resolve_rules(conn, None, query))
        assert {rule["name"] for rule in encoding["rules"]} == {
            "codified_rule",
            "session_law_rule",
            "note_rule",
        }


@pytest.mark.parametrize("provenance", ["atom", "module"])
def test_codified_lookup_returns_all_indexed_sibling_rule_proofs(conn, provenance):
    _index_encoding(conn, "statutes/26/32.yaml")
    paths = {
        "section_rule": "us/statute/26/32",
        "requested_rule": "us/statute/26/32/a/1",
        "sibling_rule": "us/statute/26/32/b",
    }
    conn.executemany(
        "INSERT INTO encoded_rules (id, encoding_id, rule_name, rule_source) "
        "VALUES (?, 'e1', ?, '26 USC 32')",
        [(rule, rule) for rule in paths],
    )
    if provenance == "atom":
        conn.executemany(
            "INSERT INTO encoded_rule_atoms (id, rule_id, corpus_citation_path, text) "
            "VALUES ('atom-' || ?, ?, ?, '600')",
            [(rule, rule, path) for rule, path in paths.items()],
        )
    else:
        conn.executemany(
            "UPDATE encoded_rules SET module_corpus_citation_path = ? WHERE id = ?",
            [(path, rule) for rule, path in paths.items()],
        )

    (encoding,) = json.loads(_resolve_rules(conn, None, "26 USC 32(a)"))

    assert {rule["name"] for rule in encoding["rules"]} == {
        "section_rule",
        "requested_rule",
        "sibling_rule",
    }


def test_cfr_part_lookup_returns_the_whole_indexed_file(conn):
    _index_encoding(conn, "regulations/7-cfr/273/3.yaml")
    conn.execute(
        "INSERT INTO encoded_rules (id, encoding_id, rule_name, rule_source) "
        "VALUES ('r1', 'e1', 'sibling_rule', '7 CFR 273.3')"
    )
    conn.execute(
        "INSERT INTO encoded_rule_atoms (id, rule_id, corpus_citation_path, text) "
        "VALUES ('a1', 'r1', 'us/regulation/7/274/1', '600')"
    )

    for citation in ("7 CFR 273.3", "7 CFR 273"):
        (encoding,) = json.loads(_resolve_rules(conn, None, citation))
        (rule,) = encoding["rules"]
        assert rule["atoms"][0]["corpus_citation_path"] == "us/regulation/7/274/1"


@given(title=st.integers(1, 50), part=st.integers(1, 9999), section=st.integers(1, 999))
@example(title=7, part=273, section=3)
def test_cfr_part_rule_scope_requires_compatible_proof(title, part, section):
    citation = f"{title} C.F.R. {part}"
    source = f"{title} CFR {part}.{section}"
    assert rule_scope_matches(
        citation, source, [f"us/regulation/{title}/{part}/{section}"]
    )

    for path in (
        f"us/regulation/{title}/{part + 1}/1",
        f"us/regulation/{title}/{part}0/1",
        f"us/regulation/{title + 1}/{part}/1",
    ):
        assert not rule_scope_matches(citation, source, [path])


def test_codified_lookup_returns_all_indexed_sibling_rule_sources(conn):
    _index_encoding(conn, "statutes/26/32.yaml")
    conn.executemany(
        "INSERT INTO encoded_rules (id, encoding_id, rule_name, rule_source) "
        "VALUES (?, 'e1', ?, ?)",
        [
            ("r1", "parent_rule", "26 USC 32"),
            ("r2", "descendant_rule", "26 USC 32(a)(1)"),
            ("r3", "sibling_rule", "26 USC 32(b)"),
        ],
    )

    (encoding,) = json.loads(_resolve_rules(conn, None, "26 USC 32(a)"))
    assert {rule["name"] for rule in encoding["rules"]} == {
        "parent_rule",
        "descendant_rule",
        "sibling_rule",
    }


def test_codified_lookup_returns_variant_for_mixed_scopes(conn):
    for migration in ("007_rule_variants.sql", "008_rule_variant_provenance.sql"):
        conn.executescript((MIGRATIONS / migration).read_text())
    file_path = "statutes/26/32.yaml"
    _index_encoding(conn, file_path)
    conn.executemany(
        "INSERT INTO encoded_rules (id, encoding_id, rule_name, rule_source) "
        "VALUES (?, 'e1', ?, ?)",
        [
            ("r1", "requested_rule", "26 USC 32(a)"),
            ("r2", "sibling_rule", "26 USC 32(b)"),
        ],
    )
    patched_yaml = "rules: [{name: requested_rule}, {name: sibling_rule}]"
    conn.execute(
        """
        INSERT INTO rule_variants
          (id, bill_id, encoding_id, file_path, tier, patched_rule_names, patched_yaml)
        VALUES ('v1', 'b1', 'e1', ?, 'substitution', '["requested_rule"]', ?)
        """,
        (file_path, patched_yaml),
    )

    for query in ("26 USC 32(a)", file_path, "26 USC 32"):
        (encoding,) = json.loads(_resolve_rules(conn, "b1", query))
        assert [rule["name"] for rule in encoding["rules"]] == [
            "requested_rule",
            "sibling_rule",
        ]
        assert encoding["bill_variant"]["patched_yaml"] == patched_yaml


def test_codified_lookup_returns_sibling_atoms_inside_a_rule(conn):
    for migration in ("007_rule_variants.sql", "008_rule_variant_provenance.sql"):
        conn.executescript((MIGRATIONS / migration).read_text())
    file_path = "statutes/26/32.yaml"
    _index_encoding(conn, file_path)
    conn.execute(
        "INSERT INTO encoded_rules (id, encoding_id, rule_name, rule_source) "
        "VALUES ('r1', 'e1', 'eligibility', '26 USC 32')"
    )
    conn.executemany(
        "INSERT INTO encoded_rule_atoms (id, rule_id, atom_path, corpus_citation_path, text) "
        "VALUES (?, 'r1', ?, ?, ?)",
        [
            ("a1", "description", "us/statute/26/32/a", "Eligibility requirement."),
            ("a2", "versions[0].formula", "us/statute/26/32/b", "Wrong sibling cap."),
        ],
    )
    patched_yaml = "rules: [{name: eligibility}]"
    conn.execute(
        """
        INSERT INTO rule_variants
          (id, bill_id, encoding_id, file_path, tier, patched_rule_names, patched_yaml)
        VALUES ('v1', 'b1', 'e1', ?, 'substitution', '["eligibility"]', ?)
        """,
        (file_path, patched_yaml),
    )

    for query in ("26 USC 32(a)", file_path, "26 USC 32"):
        (encoding,) = json.loads(_resolve_rules(conn, "b1", query))
        (rule,) = encoding["rules"]
        assert {atom["path"] for atom in rule["atoms"]} == {
            "description",
            "versions[0].formula",
        }
        assert encoding["bill_variant"]["patched_yaml"] == patched_yaml


@pytest.mark.parametrize(
    "cached_citation",
    ["26 USC 32", "26 USC 32 note"],
    ids=("section-label", "legacy-note-alias"),
)
def test_resolve_provision_does_not_use_codified_body_for_note(conn, cached_citation):
    _cache_provision(conn, "us/statute/26/32", cached_citation, "Codified section")
    result = _resolve_provision(conn, "26 U.S.C. § 32 (note)")
    assert result.startswith("No provision matching")
    # A genuine codified path remains recoverable from the legacy cache.
    result = _resolve_provision(conn, "26 USC 32")
    assert result.startswith("26 USC 32 —")
    assert "Codified section" in result

    _cache_provision(conn, "us/session-law/example/4", "26 USC 32(note)", "Session law")
    assert "Session law" in _resolve_provision(conn, "26 U.S.C. § 32 (note)")


@pytest.mark.parametrize(
    ("note_path", "doc_type"),
    [("us/statute/26/32/a/note", "statute"), ("us/statute/26/32/a", "session-law")],
    ids=("dedicated-note-path", "nonstatutory-document-type"),
)
def test_resolve_provision_does_not_use_note_body_for_codified_citation(
    conn, note_path, doc_type
):
    _cache_provision(
        conn, note_path, "26 USC 32(a)(note)", "Session law", doc_type=doc_type
    )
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
    assert _resolve_provision(conn, "26 USC 32 note(z)").startswith(
        "No provision matching"
    )
    assert "Codified section" in _resolve_provision(conn, "26 USC 32(a)(1)")


def test_resolve_provision_finds_uppercase_legacy_note_alias(conn):
    _cache_provision(
        conn,
        "us/session-law/example/4",
        "26 USC 32(NOTE)(b)",
        "Session law body",
        doc_type="session-law",
    )

    assert "Session law body" in _resolve_provision(conn, "26 USC 32 note(b)")
    assert _resolve_provision(conn, "26 USC 32 note(B)").startswith(
        "No provision matching"
    )


def test_resolve_provision_finds_uppercase_note_path_and_preserves_subdivision_case(
    conn,
):
    _cache_provision(conn, "us/statute/26/33/NOTE", "Session law", "Note root body")
    _cache_provision(
        conn, "us/statute/26/33/NOTE/b", "Paragraph b", "Note paragraph body"
    )

    assert "Note root body" in _resolve_provision(conn, "26 USC 33 note(B)(1)")
    assert "Note paragraph body" in _resolve_provision(conn, "26 USC 33 note(b)(1)")


def test_lookup_rules_accepts_hyphenated_section_citation(conn):
    _index_encoding(conn, "statutes/42/300hh-14/b.yaml")
    result = _execute_lookup(
        conn, None, "lookup_rules", {"citation": "42 U.S.C. § 300hh-14(b)"}
    )
    assert [entry["citation"] for entry in json.loads(result)] == ["42 USC 300hh-14(b)"]
    result = _execute_lookup(
        conn, None, "lookup_rules", {"citation": "42 U.S.C. § 300hh-14 (b)"}
    )
    assert result.startswith("No encoded RuleSpec file matching")


@pytest.mark.parametrize(
    ("tool", "miss"),
    [
        ("lookup_provision", "No provision matching"),
        ("lookup_rules", "No encoded RuleSpec file matching"),
    ],
)
def test_lookup_rejects_raw_invalid_subdivision_before_normalization(conn, tool, miss):
    _cache_provision(
        conn, "us/statute/26/33/note/b", "26 USC 33 note(b)", "Note b corpus text"
    )
    _index_encoding(conn, "statutes/26/33/note/b.yaml")

    for invalid in ("26 USC 33 note(b§)", "26 U.S.C. § 33(note)(b§)"):
        result = _execute_lookup(conn, None, tool, {"citation": invalid})
        assert result.startswith(miss)
        assert "Invalid subdivision" in result

    control = _execute_lookup(conn, None, tool, {"citation": "26 U.S.C. § 33 note(b)"})
    assert not control.startswith(miss)
    if tool == "lookup_provision":
        assert "Note b corpus text" in control
        path = "us/statute/26/33/note/b"
        assert "Note b corpus text" in _execute_lookup(
            conn, None, tool, {"citation": path}
        )
    else:
        (encoding,) = json.loads(control)
        assert encoding["file_path"] == "statutes/26/33/note/b.yaml"
        path = "statutes/26/33/note/b.yaml"
        (encoding,) = json.loads(_execute_lookup(conn, None, tool, {"citation": path}))
        assert encoding["file_path"] == path

        conn.execute("DELETE FROM axiom_encodings")
        _index_encoding(conn, "regulations/7-cfr/273/3.yaml")
        (encoding,) = json.loads(
            _execute_lookup(conn, None, tool, {"citation": "7 C.F.R. § 273"})
        )
        assert encoding["citation"] == "7 CFR 273.3"


def test_note_rule_lookup_waits_for_matched_atom_proof(conn):
    """The file can be identified, but note rules and whole-file YAML are gated."""
    for migration in ("007_rule_variants.sql", "008_rule_variant_provenance.sql"):
        conn.executescript((MIGRATIONS / migration).read_text())
    file_path = "statutes/26/33/note.yaml"
    _index_encoding(conn, file_path)
    conn.execute(
        "INSERT INTO encoded_rules (id, encoding_id, rule_name, rule_source) "
        "VALUES ('r1', 'e1', 'cap', '26 USC 33 note')"
    )
    conn.executemany(
        "INSERT INTO encoded_rule_atoms (id, rule_id, atom_path, corpus_citation_path, text) "
        "VALUES (?, 'r1', ?, ?, ?)",
        [
            ("a1", "versions[0].formula", "us/statute/26/33/a", "10000"),
            ("a2", "description", "us/statute/26/33/NOTE/a", "Note text"),
        ],
    )
    conn.execute(
        """
        INSERT INTO rule_variants
          (id, bill_id, encoding_id, file_path, tier, patched_rule_names, patched_yaml)
        VALUES ('v1', 'b1', 'e1', ?, 'substitution', '["cap"]', 'rules: [{name: cap}]')
        """,
        (file_path,),
    )

    for query in ("26 USC 33 note(a)", file_path):
        (encoding,) = json.loads(_resolve_rules(conn, "b1", query))
        assert encoding["rules"] == []
        assert "bill_variant" not in encoding
        assert "matched atom" in encoding["warning"]


@pytest.mark.parametrize(
    "stored_citation", [None, "26 USC 32(a)(1)"], ids=["note-citation", "note-file-identity"],
)
def test_codified_lookup_withholds_rules_from_a_matched_note_file(conn, stored_citation):
    """A Code query can reach a nested note file; its rules stay review-only.

    The file is gated by its note citation, or by its note file path when an
    older index row stored a Code citation for it.
    """
    note_path = "statutes/26/32/a/note.yaml"
    _index_encoding(conn, note_path, citation=stored_citation)
    conn.execute(
        "INSERT INTO encoded_rules (id, encoding_id, rule_name, rule_source) "
        "VALUES ('r1', 'e1', 'cap', '26 USC 32(a)')"
    )
    conn.execute(
        "INSERT INTO encoded_rule_atoms (id, rule_id, atom_path, corpus_citation_path, text) "
        "VALUES ('a1', 'r1', 'versions[0].formula', 'us/statute/26/32/a', '10000')"
    )

    (encoding,) = json.loads(_resolve_rules(conn, None, "26 USC 32(a)"))
    assert encoding["file_path"] == note_path
    assert encoding["rules"] == []
    assert "matched atom" in encoding["warning"]


def test_note_review_context_gates_rule_tools_even_for_codified_file(conn):
    file_path = "statutes/26/32.yaml"
    _index_encoding(conn, file_path)
    tool_input = {"citation": file_path}

    assert json.loads(_execute_lookup(conn, "b1", "lookup_rules", tool_input))
    assert "review-only" in _execute_lookup(
        conn,
        "b1",
        "lookup_rules",
        tool_input,
        review_only=True,
    )
