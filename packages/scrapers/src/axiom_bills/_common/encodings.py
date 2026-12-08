"""Index local rulespec-* repos into the axiom_encodings table.

A RuleSpec file's *path* is its citation address:

  statutes/26/32.yaml         → 26 USC 32
  statutes/26/32/a/1.yaml     → 26 USC 32(a)(1)
  statutes/26/45A.yaml        → 26 USC 45A
  regulations/7-cfr/273/3.yaml → 7 CFR 273.3
  policies/usda/snap/fy-2026-cola/...   → policy (no statutory citation)

We treat the path as authoritative — same convention axiom-encode uses
when it lays files down via `--apply`. If the path encoding ever changes,
this module is the one place to update.

We also parse each YAML's rules + proof atoms into encoded_rules and
encoded_rule_atoms tables. The proof atoms are how Pipeline B detects
"this bill's amendment overlaps text that a rule is grounded in" — see
axiom-architecture's docs/corpus-encoding-mapping.md.
"""
from __future__ import annotations

import re
import sqlite3
import uuid
from collections.abc import Iterable
from pathlib import Path

import yaml

from .citation_scope import (
    RELATED_CITATIONS_SQL,
    is_session_law_note,
    normalize_citation,
    related_citations,
)
from .citations import NUMBERED_SECTION_PATTERN
from .corpus_client import citation_to_path, corpus_path_aliases, is_corpus_note_path
from .db import connect, DEFAULT_DB


# After normalization, a federal rule source should look like one of
# these. Anything else is format drift worth surfacing at index time —
# unrecognized forms silently fail every downstream prefix comparison.
_CONFORMING_SOURCE_RE = re.compile(
    r"^\d+\s+(?:USC|CFR)\s+\S+"        # 26 USC 32(a) / 7 CFR 273.3
    r"|^policy:"                        # policy:usda/snap/...
    r"|^Pub\.?\s*L\.?"                # Pub. L. 117-2 session laws
)
_CODIFIED_SOURCE_RE = re.compile(r"^\d+\s+(?:USC|CFR)(?:\s|$)")
_CFR_PART_RE = re.compile(rf"(?P<title>\d+) CFR (?P<part>{NUMBERED_SECTION_PATTERN})")
_PUBLIC_LAW_SOURCE_RE = re.compile(
    r"^(?:Pub(?:lic)?\.?\s*L(?:aw)?\.?|P\.?\s*L\.?)"
    r"\s*(?:No\.?\s*)?\d+\s*[-‐-—]\s*\d+\b",
    re.IGNORECASE,
)


def _statute_citation(parts: tuple[str, ...]) -> str | None:
    """statutes/<title>/<section>[/<sub>/<para>/...].yaml → '<title> USC <section>(...)'."""
    if not parts:
        return None
    title = parts[0]
    if not title.isdigit():
        return None
    if len(parts) == 1:
        return f"{title} USC"
    section = parts[1]
    suffix = ""
    for part in parts[2:]:
        suffix += f"({part})"
    return f"{title} USC {section}{suffix}"


def _regulation_citation(parts: tuple[str, ...]) -> str | None:
    """regulations/<title>-cfr/<part>/<section>.yaml → '<title> CFR <part>.<section>'."""
    if len(parts) < 3:
        return None
    title_part = parts[0]
    if not title_part.endswith("-cfr"):
        return None
    title = title_part.removesuffix("-cfr")
    if not title.isdigit():
        return None
    part_no = parts[1]
    section = parts[2]
    suffix = ""
    for extra in parts[3:]:
        suffix += f"({extra})"
    return f"{title} CFR {part_no}.{section}{suffix}"


def _policy_citation(parts: tuple[str, ...]) -> str | None:
    """policies/<agency>/.../<name>.yaml → 'policy:<agency>/...' for traceability."""
    if not parts:
        return None
    return "policy:" + "/".join(parts)


def parse_citation_from_path(repo_relative: Path) -> tuple[str, str] | None:
    """Return (kind, citation) for a YAML path inside a rulespec-* repo.

    Returns None for unrecognized paths (e.g. dotfiles, top-level READMEs).
    """
    parts = repo_relative.parts
    if not parts or not parts[-1].endswith(".yaml"):
        return None
    # Strip the .yaml from the leaf.
    leaf = parts[-1].removesuffix(".yaml")
    inner = (*parts[1:-1], leaf)
    top = parts[0]

    if top == "statutes":
        cite = _statute_citation(inner)
        return ("statute", cite) if cite else None
    if top == "regulations":
        cite = _regulation_citation(inner)
        return ("regulation", cite) if cite else None
    if top == "policies":
        cite = _policy_citation(inner)
        return ("policy", cite) if cite else None
    return None


def find_related_encodings(
    conn: sqlite3.Connection, citation: str, *, match_file_path: bool = False,
) -> list[sqlite3.Row]:
    """Find files with the same citation or a containing or nested scope."""
    query = normalize_citation(citation)
    file_path = query if match_file_path and query.endswith(".yaml") else None
    # The codified stem collects path-derived note labels like 32(a)(note).
    # Include aliases with bare or comma-separated markers, then compare scope.
    note = is_session_law_note(query)
    target = query.partition(" note")[0] if note else query
    candidates = conn.execute(
        f"""
        SELECT * FROM axiom_encodings
        WHERE citation = :query OR file_path = :file_path OR {RELATED_CITATIONS_SQL}
           OR (:note AND substr(citation, 1, length(:target) + 1)
                         IN (:target || ' ', :target || ','))
        """,
        {"query": query, "file_path": file_path, "target": target, "note": note},
    )
    return [
        row for row in candidates
        if (file_path is not None and row["file_path"] == file_path)
        or related_citations(query, normalize_citation(row["citation"]))
    ]


def is_session_law_rule_source(source: str) -> bool:
    """Whether an explicit rule source identifies a note or a public law."""
    return is_session_law_note(source) or bool(_PUBLIC_LAW_SOURCE_RE.match(source.strip()))


def _related_corpus_paths(first: str, second: str) -> bool:
    return first == second or first.startswith(second + "/") or second.startswith(first + "/")


def rule_scope_matches(
    citation: str, rule_source: str, corpus_paths: Iterable[str | None],
) -> bool:
    """Compare a requested legal citation with one rule's source and provenance."""
    target = normalize_citation(citation)
    source = normalize_citation(rule_source)
    source_is_note = is_session_law_note(source)
    paths = [path for path in corpus_paths if path]
    note_paths = [path for path in paths if is_corpus_note_path(path)]
    target_path = citation_to_path(target)
    if is_session_law_note(target):
        if target_path is None:
            return False
        if source_is_note and not related_citations(target, source):
            return False
        # A direct session-law path confirms provenance, but only a statute
        # note path locates the rule within a note attached to the Code.
        located_paths = [path for path in note_paths if path.startswith("us/statute/")]
        if not located_paths:
            return source_is_note
        return any(
            _related_corpus_paths(path, candidate)
            for candidate in corpus_path_aliases(target_path)
            for path in located_paths
        )
    if note_paths or is_session_law_rule_source(source):
        return False
    if _CODIFIED_SOURCE_RE.match(source) and not related_citations(target, source):
        return False
    # CFR parts have no provision lookup path, but their prefix still
    # bounds the rule's indexed proof.
    if target_path is None and (part := _CFR_PART_RE.fullmatch(target)):
        target_path = f"us/regulation/{part['title']}/{part['part']}"
    # A section-level source can cover a finer target while the proof
    # actually points to a sibling. Require compatible codified provenance
    # whenever the index or rule file specifies it.
    located_paths = [path for path in paths if path.startswith(("us/statute/", "us/regulation/"))]
    return (
        target_path is None or not located_paths
        or any(_related_corpus_paths(path, target_path) for path in located_paths)
    )


def _index_rules(conn, encoding_id: str, yaml_doc: dict,
                 default_corpus_path: str | None,
                 file_kind: str = "statute") -> tuple[int, int, int]:
    """Parse rules + proof atoms out of a YAML doc into encoded_rules.

    The module-level `source_verification.corpus_citation_path` is
    inherited as the default for each rule's atoms, since most atoms
    just say `corpus_citation_path: us/statute/26/213` (the parent
    section row) and the granular `source` lives on the rule itself.
    """
    rules_written = 0
    atoms_written = 0
    nonconforming = 0
    rules = yaml_doc.get("rules") or []
    if not isinstance(rules, list):
        return 0, 0, 0
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        rule_id = uuid.uuid4().hex
        # Canonicalize at the ingestion boundary: rulespec files drift
        # ('20 U.S.C. 1070a' vs '20 USC 1070a'), and a raw source in the
        # DB silently fails every downstream prefix comparison.
        raw_source = rule.get("source") or ""
        source = normalize_citation(raw_source)
        # Only statute/regulation files must cite statutorily — policy
        # files legitimately cite agency documents (Rev. Proc., guides).
        if source and file_kind in ("statute", "regulation") \
                and not _CONFORMING_SOURCE_RE.match(source):
            nonconforming += 1
        conn.execute(
            """
            INSERT INTO encoded_rules
              (id, encoding_id, rule_name, rule_kind, rule_source,
               rule_dtype, module_corpus_citation_path)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rule_id,
                encoding_id,
                rule.get("name") or "",
                rule.get("kind"),
                source,
                rule.get("dtype"),
                default_corpus_path,
            ),
        )
        rules_written += 1

        atoms = (((rule.get("metadata") or {}).get("proof") or {}).get("atoms")) or []
        if not isinstance(atoms, list):
            continue
        for atom in atoms:
            if not isinstance(atom, dict):
                continue
            src = atom.get("source") or {}
            if not isinstance(src, dict):
                continue
            # The encoder has emitted the verbatim quote under two keys
            # over time: older files use source.text, current output
            # uses source.excerpt. Accept both (text wins when both are
            # present) — dropping excerpt-format atoms silently blinded
            # the bill-overlap match for newer rulespec files.
            text = src.get("text") or src.get("excerpt")
            corpus_path = src.get("corpus_citation_path") or default_corpus_path
            # Skip atoms with no quoted text — they exist (e.g. when the
            # atom is just a citation pointer, or an import) but
            # contribute nothing to the bill-overlap match.
            if not text:
                continue
            conn.execute(
                """
                INSERT INTO encoded_rule_atoms
                  (id, rule_id, atom_path, atom_kind, corpus_citation_path, text)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    uuid.uuid4().hex,
                    rule_id,
                    atom.get("path"),
                    atom.get("kind"),
                    corpus_path,
                    text,
                ),
            )
            atoms_written += 1
    return rules_written, atoms_written, nonconforming


def index_repo(repo_path: Path, jurisdiction: str, repo_name: str,
               db_path: str = DEFAULT_DB) -> dict[str, int]:
    """Walk a rulespec-* clone and upsert its YAML inventory + rules."""
    counts = {
        "scanned": 0, "indexed": 0, "skipped": 0,
        "rules": 0, "atoms": 0, "nonconforming_sources": 0,
    }
    with connect(db_path) as conn:
        # Keep encoding ids stable across re-index runs: rule_variants
        # references them (ON DELETE CASCADE), and the Supabase sync
        # upserts by id against a unique file_path — churning ids either
        # wipes computed variants locally or collides remotely. Only
        # file_paths that vanished from the repo are deleted.
        existing_ids = {
            row["file_path"]: row["id"]
            for row in conn.execute(
                "SELECT id, file_path FROM axiom_encodings"
                " WHERE jurisdiction = ? AND repo = ?",
                (jurisdiction, repo_name),
            )
        }
        seen_paths: set[str] = set()
        for yaml_path in repo_path.rglob("*.yaml"):
            if yaml_path.name.endswith(".test.yaml"):
                continue
            if any(p.startswith(".") for p in yaml_path.relative_to(repo_path).parts):
                continue

            counts["scanned"] += 1
            rel = yaml_path.relative_to(repo_path)
            parsed = parse_citation_from_path(rel)
            if parsed is None:
                counts["skipped"] += 1
                continue
            kind, citation = parsed
            encoding_id = existing_ids.get(str(rel)) or uuid.uuid4().hex
            seen_paths.add(str(rel))
            conn.execute(
                """
                INSERT INTO axiom_encodings
                  (id, jurisdiction, repo, kind, citation, file_path)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                  kind = excluded.kind,
                  citation = excluded.citation,
                  file_path = excluded.file_path
                """,
                (encoding_id, jurisdiction, repo_name, kind, citation, str(rel)),
            )
            # Rule-level rows are re-derived from the YAML each run;
            # atoms cascade off the deleted rules.
            conn.execute(
                "DELETE FROM encoded_rules WHERE encoding_id = ?",
                (encoding_id,),
            )
            counts["indexed"] += 1

            # Parse the YAML for rules + proof atoms. Failures here
            # don't abort the indexing — the file-level entry is the
            # baseline; rule-level enrichment is best-effort.
            try:
                with yaml_path.open() as f:
                    doc = yaml.safe_load(f)
            except (yaml.YAMLError, OSError):
                continue
            if not isinstance(doc, dict):
                continue
            module = doc.get("module") or {}
            corpus_path = (
                ((module.get("source_verification") or {})
                 .get("corpus_citation_path"))
            )
            r, a, nc = _index_rules(conn, encoding_id, doc, corpus_path,
                                    file_kind=kind)
            counts["rules"] += r
            counts["atoms"] += a
            counts["nonconforming_sources"] += nc

        # Drop encodings whose YAML no longer exists in the repo (renames,
        # deletions). Their encoded_rules/atoms/rule_variants cascade —
        # correct here, since the baseline file is genuinely gone.
        vanished = set(existing_ids) - seen_paths
        for path in vanished:
            conn.execute(
                "DELETE FROM axiom_encodings WHERE id = ?",
                (existing_ids[path],),
            )
    return counts
