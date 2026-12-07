"""Compute rule_variants for every bill — Pipeline B's batch step.

For each bill, walk its applied amendment ops. For each op whose target
section is encoded in rulespec-*, fetch the on-disk YAML, fetch its
atoms from `encoded_rule_atoms`, hand both to the reencoder, and write
the resulting variant row.

Storage is SQLite; the `sync-supabase` step pushes the new rows up. The
function is idempotent — and *incremental*: each variant row records a
fingerprint of the inputs it was computed from (the ops plus the
baseline YAML). Re-running with unchanged inputs preserves LLM-proposed
patches and still reevaluates automatic patches against the index. When
a newer bill text changes the ops (or the baseline moves), the row is
recomputed and any prior LLM proposal is cleared so
`propose-llm-variants` re-proposes against the new inputs.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from itertools import product
from pathlib import Path

from .citation_scope import is_session_law_note, normalize_citation, op_affects_encoding
from .db import DEFAULT_DB
from .encodings import find_related_encodings
from .reencoder import Atom, Op, Tier, _classify_op, reencode_rule_file


# Marker prefixing every "this proposal was superseded" note. Written
# here and by supabase_sync.hydrate_llm_proposals, and matched by
# encode_queue's stale_variant scan — keep the three in sync via this
# constant, never a bare string.
SUPERSEDED_MARKER = "Superseded"

# v3 hashes canonical operation targets. Retain the v2 definition to
# verify proposals that already cover the same inputs.
FINGERPRINT_SCHEME = "v3"
_RAW_TARGET_SCHEME = "v2"
_FingerprintOp = tuple[Op, str, bool]


def fingerprint_is_current_scheme(fingerprint: str | None) -> bool:
    return bool(fingerprint) and fingerprint.startswith(f"{FINGERPRINT_SCHEME}:")


def fingerprint_is_v2(fingerprint: str | None) -> bool:
    return bool(fingerprint) and fingerprint.startswith(f"{_RAW_TARGET_SCHEME}:")


def fingerprint_is_legacy(fingerprint: str | None) -> bool:
    return bool(fingerprint) and ":" not in fingerprint


def inputs_changed(stored: str | None, current: str, legacy: str | None,
                   *, aliases: _FingerprintAliases | None = None) -> bool:
    """Did the inputs behind a stored fingerprint change?

    `current` is the fingerprint of today's inputs; `legacy` is the same
    inputs under the pre-scheme definition. `aliases`, when available,
    represents those inputs under the stored scheme and its historical
    spellings. A mismatch proves a change only for comparable inputs.
    """
    if stored == current:
        return False
    if fingerprint_is_current_scheme(stored):
        return True
    if aliases is not None:
        return aliases.matches(stored) is False
    return fingerprint_is_legacy(stored) and legacy is not None and stored != legacy


def _needs_review_tier(ops: list[Op]) -> Tier:
    """Tier for a variant driven by unapplied instructions.

    Never SUBSTITUTION/NO_OP — nothing was verified against corpus
    text, so a human (or the LLM pass) has to look regardless.
    """
    tiers = {_classify_op(op) for op in ops}
    if Tier.STRUCTURAL in tiers:
        return Tier.STRUCTURAL
    if Tier.LIST in tiers:
        return Tier.LIST
    return Tier.STRUCTURAL


# Where the rulespec-us checkout lives on disk. The frontend will hit
# Supabase for the variant; the writer needs the baseline file. Override
# via env when running in a different layout (e.g. CI).
RULESPEC_ROOT = Path(
    os.environ.get("RULESPEC_US_ROOT", str(Path.home() / "rulespec-us"))
)


def _load_atoms(conn: sqlite3.Connection, encoding_id: str) -> list[Atom]:
    rows = conn.execute(
        """
        SELECT r.rule_name, r.rule_source, a.atom_path, a.atom_kind, a.text,
               COALESCE(a.corpus_citation_path, r.module_corpus_citation_path) AS corpus_path
          FROM encoded_rules r
          JOIN encoded_rule_atoms a ON a.rule_id = r.id
         WHERE r.encoding_id = ?
        """,
        (encoding_id,),
    ).fetchall()
    out: list[Atom] = []
    for row in rows:
        out.append(Atom(
            rule_name=row["rule_name"],
            path=row["atom_path"] or "",
            kind=row["atom_kind"] or "",
            text=row["text"] or "",
            rule_source=row["rule_source"] or "",
            corpus_citation_path=row["corpus_path"],
        ))
    return out


def _encodings_for_section(conn: sqlite3.Connection, citation: str) -> list[sqlite3.Row]:
    return find_related_encodings(conn, citation)


def _effective_from_for_bill(row: sqlite3.Row,
                             payload: dict | None = None) -> date:
    """Pick the effective date the variant should claim.

    Best: the statutory effective date extracted from the bill text
    ("shall apply to taxable years beginning after..."), stored in the
    diffs payload by precompute-diffs. Fallback: the bill's most recent
    status change; then today. Rulespec just needs *some* date and this
    is a proposed variant, not law yet — but when the bill states its
    date, the patched version must carry it.
    """
    statutory = (payload or {}).get("statutory_effective_from")
    if statutory:
        try:
            return date.fromisoformat(statutory)
        except ValueError:
            pass
    raw = row["current_status_at"] if "current_status_at" in row.keys() else None
    if not raw:
        return date.today()
    try:
        return datetime.fromisoformat(raw.split(" ")[0]).date()
    except ValueError:
        return date.today()


def _ops_fingerprint(ops: list[_FingerprintOp],
                     baseline_yaml: str | None,
                     block_raws: tuple[str, ...] = ()) -> str:
    """Stable hash of everything the variant's output depends on.

    `ops` carries each op with the verbatim bill text it was parsed from
    and its applied flag. Hash the target's canonical citation and the
    verbatim text the LLM prompt reads. Invalidate when the text changes
    or the corpus moves an op between applied and unapplied.
    `block_raws` are the contributing sections' raw amendment blocks
    (`block_raw`, kept when the parse or the applier left notes); the
    proposal prompt prepends them, so they are hashed as well. Whether a
    section keeps its block can depend on the corpus (an applier note
    about heuristic scoping disappears when an exact corpus row arrives),
    so a re-ingest can move this fingerprint with the bill unchanged; the
    prompt did change, so the redraft is right.

    A status date change does not invalidate a matching LLM draft.
    Automatic patches include the effective date in their generated YAML.
    """
    return _hash_ops(ops, baseline_yaml, block_raws, FINGERPRINT_SCHEME, normalize_citation)


def _hash_ops(ops: list[_FingerprintOp], baseline_yaml: str | None,
              block_raws: tuple[str, ...], scheme: str,
              format_target: Callable[[str], str]) -> str:
    doc = {
        "ops": [
            {"kind": o.kind, "target": format_target(o.target),
             "needle": o.needle, "payload": o.payload,
             "raw": raw, "applied": applied}
            for o, raw, applied in ops
        ],
        "block_raw_sha256": (
            hashlib.sha256(
                "\n---\n".join(sorted(set(block_raws))).encode()
            ).hexdigest()
            if block_raws else None
        ),
        "baseline_sha256": (
            hashlib.sha256(baseline_yaml.encode()).hexdigest()
            if baseline_yaml is not None else None
        ),
    }
    digest = hashlib.sha256(
        json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return f"{scheme}:{digest}"


def _historical_note_target(target: str, marker: str, *, spaced_labels: bool = False) -> str:
    citation = normalize_citation(target)
    if is_session_law_note(citation):
        stem, _, suffix = citation.partition(" note")
        if spaced_labels:
            suffix = suffix.replace(")(", ") (")
        return f"{stem}{marker}{suffix.lstrip()}".rstrip()
    return citation


@dataclass(frozen=True)
class _FingerprintAliases:
    values: set[str]
    complete: bool

    def matches(self, stored: str | None) -> bool | None:
        if stored in self.values:
            return True
        return False if self.complete else None


def _fingerprint_spelling_aliases(
    ops: list[_FingerprintOp], fingerprint: Callable[[Callable[[str], str]], str],
) -> _FingerprintAliases:
    aliases = {fingerprint(str), fingerprint(normalize_citation)}
    note_suffixes = [
        normalize_citation(op.target).partition(" note")[2]
        for op, _, _ in ops if is_session_law_note(op.target)
    ]
    nested = any(suffix.count("(") > 1 for suffix in note_suffixes)
    if note_suffixes:
        # Before note subdivisions were normalized, the canonical note
        # marker and its first subdivision were separated by a space.
        aliases.add(fingerprint(lambda target: _historical_note_target(target, " note ")))
        if nested:
            aliases.add(fingerprint(
                lambda target: _historical_note_target(target, " note ", spaced_labels=True)
            ))
        # The old parser retained the case of a parenthesized marker.
        for letters in product(*((char, char.upper()) for char in "note")):
            marker = f"({''.join(letters)})"
            aliases.add(fingerprint(lambda target: _historical_note_target(target, marker)))
    # Older payloads could mix marker spellings across operations and preserve
    # irregular spacing in nested labels. Such inputs may have other aliases.
    return _FingerprintAliases(aliases, complete=len(note_suffixes) < 2 and not nested)


def _v2_fingerprints(ops: list[_FingerprintOp], baseline_yaml: str | None,
                     block_raws: tuple[str, ...]) -> _FingerprintAliases:
    return _fingerprint_spelling_aliases(
        ops, lambda target: _hash_ops(ops, baseline_yaml, block_raws, _RAW_TARGET_SCHEME, target),
    )


def _legacy_ops_fingerprint(ops: list[_FingerprintOp], baseline_yaml: str | None,
                            format_target: Callable[[str], str] = str) -> str:
    """The fingerprint as defined before FINGERPRINT_SCHEME existed.

    Byte for byte the old definition: the four parsed op fields and the
    applied flag, plus the baseline sha; no prefix. Kept only so a row
    stored under it can be compared (see inputs_changed).
    """
    doc = {
        "ops": [
            {"kind": o.kind, "target": format_target(o.target),
             "needle": o.needle, "payload": o.payload, "applied": applied}
            for o, _raw, applied in ops
        ],
        "baseline_sha256": (
            hashlib.sha256(baseline_yaml.encode()).hexdigest()
            if baseline_yaml is not None else None
        ),
    }
    return hashlib.sha256(
        json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def historical_fingerprint_aliases(
    stored: str | None, ops: list[_FingerprintOp], baseline_yaml: str | None,
    block_raws: tuple[str, ...],
) -> _FingerprintAliases | None:
    if fingerprint_is_v2(stored):
        return _v2_fingerprints(ops, baseline_yaml, block_raws)
    if fingerprint_is_legacy(stored):
        return _fingerprint_spelling_aliases(
            ops, lambda target: _legacy_ops_fingerprint(ops, baseline_yaml, target),
        )
    return None


def _variant_inputs(
    conn: sqlite3.Connection, payload: dict,
) -> dict[str, tuple[sqlite3.Row, list[_FingerprintOp], set[str]]]:
    # Group all bill ops by their target encoded file. A single rule
    # YAML may encode multiple sections; we want every op against any of
    # those sections fed to the reencoder in one call so it can
    # cross-reference atoms. Unapplied ops (parsed instructions that
    # couldn't be applied to corpus text — including every redesignate)
    # are tracked too: they can't be auto-patched, but silently dropping
    # them meant a bill could amend an encoded rule with no variant and
    # no flag at all.
    inputs: dict[str, tuple[sqlite3.Row, list[_FingerprintOp], set[str]]] = {}
    for section in payload.get("sections", []):
        section_ops = (
            [(raw, True) for raw in section.get("applied_ops") or []]
            + [(raw, False) for raw in section.get("unapplied_ops") or []]
        )
        if not section_ops:
            continue
        target_citation = section["citation"]
        for enc in _encodings_for_section(conn, target_citation):
            for raw_op, was_applied in section_ops:
                op_kind = raw_op["kind"]
                op_target = raw_op.get("target") or target_citation
                # Prefix matching finds every *related* file; only keep
                # ops that can actually *affect* this one (an add-end
                # against §2015 can't change what
                # statutes/7/2015/d/2/B.yaml encodes).
                if not op_affects_encoding(enc["citation"], op_target, op_kind):
                    continue
                _, ops, block_raws = inputs.setdefault(enc["id"], (enc, [], set()))
                ops.append((Op(
                    kind=op_kind,
                    target=op_target,
                    needle=raw_op.get("needle", ""),
                    payload=raw_op.get("payload", ""),
                ), raw_op.get("raw") or "", was_applied))
                if section.get("block_raw"):
                    block_raws.add(section["block_raw"])
    for _, ops, _ in inputs.values():
        # Preserve the previous order within each status, with applied ops first.
        ops.sort(key=lambda op: not op[2])
    return inputs


def variant_fingerprint_inputs(
    conn: sqlite3.Connection, bill_id: str,
) -> dict[tuple[str, str], tuple[list[_FingerprintOp], str | None, tuple[str, ...]]]:
    """Recover inputs keyed by local variant ID and verified current fingerprint."""
    bill = conn.execute("SELECT diffs FROM bills WHERE id = ?", (bill_id,)).fetchone()
    if not bill or not bill["diffs"]:
        return {}
    inputs = _variant_inputs(conn, json.loads(bill["diffs"]))
    rows = conn.execute(
        """SELECT id, encoding_id, baseline_yaml, source_ops_fingerprint
           FROM rule_variants
           WHERE bill_id = ? AND patched_yaml IS NULL AND tier IN ('list', 'structural')""",
        (bill_id,),
    )
    reconstructed = {}
    for row in rows:
        if row["encoding_id"] not in inputs:
            continue
        _, ops, raw_blocks = inputs[row["encoding_id"]]
        block_raws = tuple(raw_blocks)
        baseline = row["baseline_yaml"]
        current = row["source_ops_fingerprint"]
        # Confirm the local row still represents the inputs we reconstructed.
        if current == _ops_fingerprint(ops, baseline, block_raws):
            reconstructed[row["id"], current] = (ops, baseline, block_raws)
    return reconstructed


def compute_for_bill(conn: sqlite3.Connection, bill_id: str) -> dict[str, int]:
    """Compute and persist rule_variants for one bill. Idempotent."""
    counts = {"variants": 0, "substitution": 0, "list": 0,
              "structural": 0, "no_op": 0, "unchanged": 0}

    bill_row = conn.execute(
        "SELECT id, current_status_at, diffs FROM bills WHERE id=?",
        (bill_id,),
    ).fetchone()
    if not bill_row:
        return counts
    diffs = bill_row["diffs"]
    if not diffs:
        return counts
    payload = json.loads(diffs) if isinstance(diffs, str) else diffs
    text_sha = payload.get("source_text_sha256")
    eff_from = _effective_from_for_bill(bill_row, payload)

    inputs = _variant_inputs(conn, payload)
    for encoding_id, (enc, fingerprint_ops, raw_blocks) in inputs.items():
        applied_ops = [op for op, _, applied in fingerprint_ops if applied]
        unapplied_ops = [op for op, _, applied in fingerprint_ops if not applied]
        block_raws = tuple(raw_blocks)
        file_path = enc["file_path"]
        repo = enc["repo"]
        repo_root = (Path(os.environ.get(
            f"{repo.upper().replace('-', '_')}_ROOT",
            str(Path.home() / repo),
        )))
        baseline_path = repo_root / file_path
        if not baseline_path.exists():
            # Repo not checked out; record a no-op variant so the bill
            # page can show "no baseline available" rather than silently
            # dropping it.
            outcome = _upsert_variant(
                conn, bill_id, encoding_id, file_path,
                tier=Tier.NO_OP, patched_rule_names=[],
                baseline_yaml=None, patched_yaml=None,
                diff_summary=None,
                note=f"Baseline YAML not on disk at {baseline_path}",
                effective_from=eff_from,
                fingerprint_ops=fingerprint_ops,
                block_raws=block_raws,
                text_sha256=text_sha,
                proposed_by=None,
            )
            counts["unchanged" if outcome == "unchanged" else "no_op"] += 1
            continue
        baseline_yaml = baseline_path.read_text()
        if applied_ops:
            atoms = _load_atoms(conn, encoding_id)
            result = reencode_rule_file(
                baseline_yaml, applied_ops, atoms, effective_from=eff_from,
            )
            tier = result.tier
            patched_rules = result.patched_rules
            patched_yaml = result.patched_yaml if tier == Tier.SUBSTITUTION else None
            diff_summary = result.diff_summary or None
            note = result.note or None
            if unapplied_ops:
                extra = (f"{len(unapplied_ops)} additional instruction(s) "
                         "could not be auto-applied to corpus text — "
                         "needs review.")
                note = f"{note} {extra}" if note else extra
                # A partially-understood amendment isn't a clean no-op.
                if tier == Tier.NO_OP:
                    tier = _needs_review_tier(unapplied_ops)
        else:
            # Unapplied-only: the bill's parsed instructions target this
            # encoded file but couldn't be applied mechanically. Record
            # a needs-review variant so Pipeline B (and the LLM pass)
            # still sees it.
            tier = _needs_review_tier(unapplied_ops)
            patched_rules = []
            patched_yaml = None
            diff_summary = None
            note = (f"{len(unapplied_ops)} amendment instruction(s) parsed "
                    "but could not be auto-applied to corpus text — "
                    "needs review.")

        outcome = _upsert_variant(
            conn, bill_id, encoding_id, file_path,
            tier=tier, patched_rule_names=patched_rules,
            # Always store the baseline — the bill page wants to render a
            # "current" tab for every variant, not just auto-patchable ones.
            baseline_yaml=baseline_yaml,
            patched_yaml=patched_yaml,
            diff_summary=diff_summary,
            note=note,
            effective_from=eff_from,
            fingerprint_ops=fingerprint_ops,
            block_raws=block_raws,
            text_sha256=text_sha,
            proposed_by="auto" if patched_yaml else None,
        )
        if outcome == "unchanged":
            counts["unchanged"] += 1
        else:
            counts["variants"] += 1
            counts[tier.value] = counts.get(tier.value, 0) + 1

    # Drop variants for files this bill's current diffs no longer touch
    # (e.g. an engrossed text dropped a section) — otherwise they'd claim
    # the bill still patches a rule it no longer amends.
    current_files = {enc["file_path"] for enc, _, _ in inputs.values()}
    for row in conn.execute(
        "SELECT id, file_path FROM rule_variants WHERE bill_id=?",
        (bill_id,),
    ).fetchall():
        if row["file_path"] not in current_files:
            conn.execute("DELETE FROM rule_variants WHERE id=?", (row["id"],))
            counts["removed_stale"] = counts.get("removed_stale", 0) + 1

    return counts


def _has_legacy_fingerprint_column(conn: sqlite3.Connection) -> bool:
    return any(
        r["name"] == "legacy_ops_fingerprint"
        for r in conn.execute("PRAGMA table_info(rule_variants)")
    )


def _store_legacy_fingerprint(conn: sqlite3.Connection, bill_id: str,
                              file_path: str, legacy: str | None) -> None:
    """Record the pre-scheme fingerprint locally when migration 062 is present."""
    if legacy is None or not _has_legacy_fingerprint_column(conn):
        return
    conn.execute(
        "UPDATE rule_variants SET legacy_ops_fingerprint = ?"
        " WHERE bill_id = ? AND file_path = ?",
        (legacy, bill_id, file_path),
    )


def _upsert_variant(conn: sqlite3.Connection, bill_id: str, encoding_id: str,
                    file_path: str, *, tier: Tier,
                    patched_rule_names: list[str],
                    baseline_yaml: str | None, patched_yaml: str | None,
                    diff_summary: str | None, note: str | None,
                    effective_from: date,
                    fingerprint_ops: list[_FingerprintOp],
                    block_raws: tuple[str, ...],
                    text_sha256: str | None,
                    proposed_by: str | None) -> str:
    """Insert/update one variant row. Returns 'inserted' | 'updated' |
    'unchanged'.

    Preserve LLM proposals and their effective dates when the inputs
    match. Recompute automatic results when indexed rule scope changes.
    Changed inputs replace the row so propose-llm-variants can regenerate
    a stale proposal.
    """
    ops_fingerprint = _ops_fingerprint(fingerprint_ops, baseline_yaml, block_raws)
    legacy_fingerprint = _legacy_ops_fingerprint(fingerprint_ops, baseline_yaml)
    rule_names = json.dumps(patched_rule_names)
    row = conn.execute(
        """
        SELECT id, source_ops_fingerprint, proposed_by, proposed_model, tier,
               patched_rule_names, patched_yaml, diff_summary
          FROM rule_variants WHERE bill_id=? AND file_path=?
        """,
        (bill_id, file_path),
    ).fetchone()
    if row:
        stored = row["source_ops_fingerprint"]
        was_llm = row["proposed_by"] == "llm"
        aliases = (
            historical_fingerprint_aliases(stored, fingerprint_ops, baseline_yaml, block_raws)
            if was_llm else None
        )
        # Changes in scope rules can invalidate an automatic patch even
        # when the op and baseline hashes still match the old scheme.
        if (fingerprint_is_v2(stored) and aliases is not None and aliases.matches(stored)
                and row["patched_yaml"] and row["tier"] == tier.value
                and tier in (Tier.LIST, Tier.STRUCTURAL)):
            assignments = "source_ops_fingerprint=?"
            values = (ops_fingerprint,)
            if _has_legacy_fingerprint_column(conn):
                assignments += ", legacy_ops_fingerprint=?"
                values += (legacy_fingerprint,)
            conn.execute(
                f"UPDATE rule_variants SET {assignments}"
                " WHERE id=? AND source_ops_fingerprint=?",
                (*values, row["id"], stored),
            )
            return "unchanged"
        # The indexed provenance can change which rules are eligible for
        # automatic patching even when the operation and YAML hashes agree.
        same_result = (
            row["tier"] == tier.value
            and row["proposed_by"] == proposed_by
            and row["patched_rule_names"] == rule_names
            and row["patched_yaml"] == patched_yaml
            and row["diff_summary"] == diff_summary
        )
        if stored == ops_fingerprint and (was_llm or same_result):
            _store_legacy_fingerprint(conn, bill_id, file_path,
                                      legacy_fingerprint)
            return "unchanged"
        # A fingerprint from an older scheme is compared under its own
        # definition, so a definition change alone does not claim the
        # bill changed.
        superseded_llm = was_llm and inputs_changed(
            stored, ops_fingerprint, legacy_fingerprint, aliases=aliases,
        )
        if superseded_llm:
            stale = (f"{SUPERSEDED_MARKER} {row['proposed_model'] or 'LLM'} "
                     "proposal: bill amendments or baseline changed since "
                     "it was drafted.")
            note = f"{note}; {stale}" if note else stale
        conn.execute(
            """
            UPDATE rule_variants
               SET encoding_id=?, tier=?, patched_rule_names=?,
                   baseline_yaml=?, patched_yaml=?, diff_summary=?, note=?,
                   effective_from=?, source_ops_fingerprint=?,
                   source_text_sha256=?, proposed_by=?, proposed_model=NULL,
                   computed_at=datetime('now')
             WHERE id=?
            """,
            (encoding_id, tier.value, rule_names,
             baseline_yaml, patched_yaml, diff_summary, note,
             effective_from.isoformat(), ops_fingerprint, text_sha256,
             proposed_by, row["id"]),
        )
        _store_legacy_fingerprint(conn, bill_id, file_path, legacy_fingerprint)
        return "updated"
    conn.execute(
        """
        INSERT INTO rule_variants
            (id, bill_id, encoding_id, file_path, tier, patched_rule_names,
             baseline_yaml, patched_yaml, diff_summary, note, effective_from,
             source_ops_fingerprint, source_text_sha256, proposed_by)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(bill_id, file_path) DO UPDATE SET
            encoding_id=excluded.encoding_id, tier=excluded.tier,
            patched_rule_names=excluded.patched_rule_names,
            baseline_yaml=excluded.baseline_yaml,
            patched_yaml=excluded.patched_yaml,
            diff_summary=excluded.diff_summary, note=excluded.note,
            effective_from=excluded.effective_from,
            source_ops_fingerprint=excluded.source_ops_fingerprint,
            source_text_sha256=excluded.source_text_sha256,
            proposed_by=excluded.proposed_by, proposed_model=NULL,
            computed_at=datetime('now')
        """,
        (uuid.uuid4().hex, bill_id, encoding_id, file_path,
         tier.value, rule_names,
         baseline_yaml, patched_yaml, diff_summary, note,
         effective_from.isoformat(), ops_fingerprint, text_sha256,
         proposed_by),
    )
    _store_legacy_fingerprint(conn, bill_id, file_path, legacy_fingerprint)
    return "inserted"


def compute_all(db_path: str = DEFAULT_DB,
                jurisdiction: str | None = None) -> dict[str, int]:
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")

    where = ""
    params: tuple = ()
    if jurisdiction:
        where = "WHERE jurisdiction = ?"
        params = (jurisdiction,)
    bill_ids = [r["id"] for r in conn.execute(
        f"SELECT id FROM bills {where}", params,
    ).fetchall()]

    totals: dict[str, int] = {}
    for bill_id in bill_ids:
        counts = compute_for_bill(conn, bill_id)
        for k, v in counts.items():
            totals[k] = totals.get(k, 0) + v
    conn.close()
    return totals
