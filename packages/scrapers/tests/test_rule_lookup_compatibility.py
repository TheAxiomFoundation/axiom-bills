"""Rule lookup returns the indexed file's evidence as on main."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
import yaml

from axiom_bills._common.encodings import _index_rules
from axiom_bills._common.reconcile_llm import _resolve_rules


@pytest.mark.parametrize(
    ("case", "extra_path", "quoted", "query"),
    [
        ("sibling", "us/statute/26/32/b", True, "26 USC 32(a)"),
        ("title", "us/statute/260/32/a", True, "26 U.S.C."),
        ("note-atom", "us/statute/26/32/note/a", True, "26 USC 32(a)"),
        ("unindexed-pointer", "us/statute/26/32/b", False, "26 USC 32(a)"),
        ("mixed-index", "us/statute/26/32/b", True, "26 USC 32(a)"),
    ],
    ids=["sibling", "title", "note-atom", "unindexed-pointer", "mixed-index"],
)
def test_codified_lookup_returns_whole_file(case, extra_path, quoted, query):
    migrations = Path(__file__).resolve().parents[3] / "db" / "migrations"
    file_path = "statutes/26.yaml" if case == "title" else "statutes/26/32.yaml"
    citation = "26 USC" if case == "title" else "26 USC 32"
    matching = {
        "path": "description",
        "source": {
            "corpus_citation_path": "us/statute/26/32/a",
            "text": "Eligibility.",
        },
    }
    extra_source = {"corpus_citation_path": extra_path}
    if quoted:
        extra_source["text"] = "Another cap."
    extra = {"path": "versions[0].formula", "source": extra_source}
    rules = [
        {
            "name": "eligibility",
            "source": "26 USC 32(a)" if case == "title" else "26 USC 32",
            "metadata": {"proof": {"atoms": [matching]}},
        },
    ]
    if case == "title":
        rules.append(
            {
                "name": "other_title",
                "source": "260 USC 32(a)",
                "metadata": {"proof": {"atoms": [extra]}},
            }
        )
    else:
        rules[0]["metadata"]["proof"]["atoms"].append(extra)
    if case == "mixed-index":
        rules[0]["metadata"]["proof"]["atoms"].append(
            {
                "path": "reference",
                "source": {"corpus_citation_path": "us/statute/26/32/c"},
            }
        )
    patched_yaml = yaml.safe_dump({"rules": rules})

    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        for migration in (
            "004_encodings_and_citations.sql",
            "006_encoded_rules.sql",
            "007_rule_variants.sql",
            "008_rule_variant_provenance.sql",
        ):
            conn.executescript((migrations / migration).read_text())
        conn.execute(
            """
            INSERT INTO axiom_encodings (id, jurisdiction, repo, kind, citation, file_path)
            VALUES ('e1', 'us', 'rulespec-us', 'statute', ?, ?)
            """,
            (citation, file_path),
        )
        _index_rules(conn, "e1", {"rules": rules}, None)
        conn.execute(
            """
            INSERT INTO rule_variants
              (id, bill_id, encoding_id, file_path, tier, patched_rule_names, patched_yaml)
            VALUES ('v1', 'b1', 'e1', ?, 'substitution', '["eligibility"]', ?)
            """,
            (file_path, patched_yaml),
        )

        (encoding,) = json.loads(_resolve_rules(conn, "b1", query))
        (full_file,) = json.loads(_resolve_rules(conn, "b1", file_path))

    assert encoding == full_file
    assert [rule["name"] for rule in encoding["rules"]] == [
        rule["name"] for rule in rules
    ]
    assert [atom["path"] for rule in encoding["rules"] for atom in rule["atoms"]] == (
        ["description", "versions[0].formula"] if quoted else ["description"]
    )
    assert encoding["bill_variant"]["patched_yaml"] == patched_yaml
