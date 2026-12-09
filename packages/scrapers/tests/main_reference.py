"""Load the reviewed main commit's scraper package for differential tests.

Every module of main's ``axiom_bills._common`` is written to a scratch
directory under a separate top-level package name and imported from
there, so main's parser, applier, corpus client, citation helpers and
variant code run together and never mix with this branch's modules.
A shallow checkout without the commit gets ``None``; callers skip.

The fixture helpers below build the same synthetic database and corpus
for either side, so main and this branch compute from identical inputs.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[3]
REVIEWED_MAIN = "f136d678deba96053dc8ed6d86892f7902a2089a"
PACKAGE = "packages/scrapers/src/axiom_bills"
MIGRATIONS = ROOT / "db" / "migrations"
SCHEMA_MIGRATIONS = (
    "001_init.sql",
    "004_encodings_and_citations.sql",
    "006_encoded_rules.sql",
    "007_rule_variants.sql",
    "008_rule_variant_provenance.sql",
    "056_variant_source_tracking.sql",
    "062_variant_legacy_fingerprint.sql",
)


def _git(*args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, check=False)


def main_ref() -> str | None:
    """Prefer origin/main while it is the reviewed commit; else the commit itself."""
    current = (
        _git("rev-parse", "--verify", "--quiet", "origin/main").stdout.decode().strip()
    )
    ref = "origin/main" if current == REVIEWED_MAIN else REVIEWED_MAIN
    return None if _git("cat-file", "-e", f"{ref}^{{commit}}").returncode else ref


def main_source(path: str) -> str | None:
    ref = main_ref()
    if ref is None:
        return None
    shown = _git("show", f"{ref}:{path}")
    return None if shown.returncode else shown.stdout.decode()


def load_main_common(scratch: Path) -> SimpleNamespace | None:
    """Import main's ``_common`` package from ``scratch``; None if main is absent."""
    ref = main_ref()
    if ref is None:
        return None
    listed = _git(
        "ls-tree",
        "-r",
        "--name-only",
        ref,
        "--",
        f"{PACKAGE}/__init__.py",
        f"{PACKAGE}/_common",
    )
    paths = [p for p in listed.stdout.decode().splitlines() if p.endswith(".py")]
    name = f"_main_axiom_bills_{uuid.uuid4().hex[:8]}"
    for path in paths:
        target = scratch / name / Path(path).relative_to(PACKAGE)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(_git("show", f"{ref}:{path}").stdout)
    sys.path.insert(0, str(scratch))
    try:
        modules = {
            short: importlib.import_module(f"{name}._common.{short}")
            for short in (
                "amendment_blocks",
                "corpus_client",
                "diff_precompute",
                "encode_queue",
                "reconcile_llm",
                "reencoder",
                "section_preservation",
                "supabase_sync",
                "variants",
                "variants_llm",
            )
        }
    finally:
        sys.path.remove(str(scratch))
    return SimpleNamespace(package=name, **modules)


def unload(namespace: SimpleNamespace | None) -> None:
    if namespace is None:
        return
    for module in [
        m
        for m in sys.modules
        if m == namespace.package or m.startswith(namespace.package + ".")
    ]:
        del sys.modules[module]


def schema_db() -> sqlite3.Connection:
    """An in-memory database with the bill and variant schema and bill b1."""
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    for name in SCHEMA_MIGRATIONS:
        db.executescript((MIGRATIONS / name).read_text())
    db.execute(
        "INSERT OR IGNORE INTO jurisdictions (code,name,level,source_url) "
        "VALUES ('us','US','federal','https://example.gov')"
    )
    db.execute("INSERT INTO sessions (id,jurisdiction,name) VALUES ('s1','us','119')")
    db.execute(
        "INSERT INTO bills (id,jurisdiction,session_id,chamber,number,source_url,current_status_at) "
        "VALUES ('b1','us','s1','lower','HR1','https://example.gov/hr1','2026-06-01 00:00:00')"
    )
    db.commit()
    return db


def add_bill_text(db: sqlite3.Connection, text: str) -> None:
    db.execute(
        "INSERT INTO bill_texts (id,bill_id,version_label,source_url,format,text,text_sha256) "
        "VALUES ('t1','b1','introduced','https://example.test','txt',?,?)",
        (text, hashlib.sha256(text.encode()).hexdigest()),
    )


def add_encoding(
    db: sqlite3.Connection,
    index: int,
    citation: str,
    file_path: str,
    *,
    atom_text: str = "100",
) -> None:
    """Index one rule file whose single rule carries a scalar amount atom."""
    db.execute(
        "INSERT INTO axiom_encodings (id,jurisdiction,repo,kind,citation,file_path) "
        "VALUES (?,'us','rulespec-us','statute',?,?)",
        (f"e{index}", citation, file_path),
    )
    db.execute(
        "INSERT INTO encoded_rules (id,encoding_id,rule_name,rule_source) VALUES (?,?,?,?)",
        (f"r{index}", f"e{index}", "amount", f"{citation}(a)"),
    )
    db.execute(
        "INSERT INTO encoded_rule_atoms (id,rule_id,atom_path,atom_kind,text) "
        "VALUES (?,?,'versions[0].formula','amount',?)",
        (f"a{index}", f"r{index}", atom_text),
    )


def corpus_fetch(corpus_client, corpus: dict[str, str]):
    """Emulate the corpus fetch with one side's own path mapping and fallback.

    ``corpus`` maps citation paths to bodies. A request walks the requested
    path and then its ancestors, as the real fetch does.
    """
    provision = corpus_client.CorpusProvision

    def fetch(citation, **_):
        path = corpus_client.citation_to_path(citation)
        if path is None:
            return None
        for depth, candidate in enumerate([path, *corpus_client._parent_paths(path)]):
            if candidate in corpus:
                return provision(
                    citation_path=candidate,
                    citation=citation,
                    jurisdiction="us",
                    doc_type="statute",
                    heading=f"Synthetic {candidate}",
                    body=corpus[candidate],
                    effective_date=None,
                    source_url=f"https://example.test/{candidate}",
                    has_rulespec=False,
                    is_exact_match=depth == 0,
                    fetched_at="2026-12-01T00:00:00+00:00",
                )
        return None

    return fetch


def compute_payload(
    side, db: sqlite3.Connection, corpus: dict[str, str], monkeypatch
) -> dict:
    """compute_one_bill for bill b1 with one side's modules; stores the payload."""
    monkeypatch.setattr(
        side.diff_precompute, "fetch_corpus", corpus_fetch(side.corpus_client, corpus)
    )
    payload = side.diff_precompute.compute_one_bill(db, "b1")
    payload["computed_at"] = "frozen"
    db.execute("UPDATE bills SET diffs=? WHERE id='b1'", (json.dumps(payload),))
    return payload
