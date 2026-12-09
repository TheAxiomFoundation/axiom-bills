"""Compute rule_variants for every bill — Pipeline B's batch step.

For each bill, walk its applied amendment ops. For each op whose target
section is encoded in rulespec-*, fetch the on-disk YAML, fetch its
atoms from `encoded_rule_atoms`, hand both to the reencoder, and write
the resulting variant row.

Storage is SQLite; the `sync-supabase` step pushes the new rows up. The
function is idempotent — and *incremental*: each variant row records a
fingerprint of the inputs it was computed from (the ops plus the
baseline YAML). Re-running with unchanged inputs preserves LLM-proposed
patches and withdraws automatic substitutions the index no longer supports
(it never adds one to an unchanged row). When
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
from datetime import date, datetime
from pathlib import Path

from .citation_scope import (
    NOTE_EDIT_REVIEW_REASON, is_session_law_note, op_affects_encoding, op_affects_indexed_encoding,
)
from .db import DEFAULT_DB
from .encodings import find_related_encodings
from .reencoder import Atom, Op, Tier, _classify_op, reencode_rule_file
from .section_preservation import read_stored_payload


# Marker prefixing every "this proposal was superseded" note. Written
# here and by supabase_sync.hydrate_llm_proposals, and matched by
# encode_queue's stale_variant scan — keep the three in sync via this
# constant, never a bare string.
SUPERSEDED_MARKER = "Superseded"

# Prefix of every fingerprint _ops_fingerprint writes. Bump it when the
# fingerprint's definition changes: a stored fingerprint from an older
# scheme then says nothing about whether the bill changed, so the row is
# re-proposed without being marked superseded (no false stale signal to
# the encode queue, no "bill amendments changed" note).
FINGERPRINT_SCHEME = "v2"


def fingerprint_is_current_scheme(fingerprint: str | None) -> bool:
    return bool(fingerprint) and fingerprint.startswith(f"{FINGERPRINT_SCHEME}:")


def inputs_changed(stored: str | None, current: str,
                   legacy: str | None, *, scope_review: bool = False) -> bool:
    """Did the inputs behind a stored fingerprint change?

    `current` is the fingerprint of today's inputs; `legacy` is the same
    inputs under the pre-scheme definition (_legacy_ops_fingerprint).
    A current-scheme `stored` that differs means the inputs changed. An
    older-scheme `stored` is compared with `legacy`: equal means only the
    definition changed. With no `legacy` to compare, say no: a false
    "superseded" flag costs more than a missed one, since the row is
    redrafted either way.
    """
    if stored == current:
        return False
    # A reclassified target or applied flag can change the fingerprint
    # while the bill remains identical. Redraft without a stale signal.
    if scope_review:
        return False
    if fingerprint_is_current_scheme(stored):
        return True
    return bool(stored) and legacy is not None and stored != legacy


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
    return conn.execute(
        """
        SELECT id, repo, file_path, citation
          FROM axiom_encodings
         WHERE citation = ?
            OR ? LIKE citation || '(%'
            OR ? LIKE citation || '.%'
            OR citation LIKE ? || '(%'
            OR citation LIKE ? || '.%'
        """,
        (citation, citation, citation, citation, citation),
    ).fetchall()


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
    raw = row["current_status_at"]
    if not raw:
        return date.today()
    try:
        return datetime.fromisoformat(raw.split(" ")[0]).date()
    except ValueError:
        return date.today()


def _ops_fingerprint(ops: list[tuple[Op, str, bool]],
                     baseline_yaml: str | None,
                     block_raws: tuple[str, ...] = ()) -> str:
    """Stable hash of everything the variant's output depends on.

    `ops` carries each op with the verbatim bill text it was parsed from
    and its applied flag. The reencoder reads the four parsed fields;
    the LLM proposal prompt reads the verbatim text (variants_llm), so
    a parse that reads the same fields out of different text still has
    to invalidate. An op moving between applied and unapplied (corpus
    drift) changes what the variant means, so it must invalidate too.
    `block_raws` are the contributing sections' raw amendment blocks
    (`block_raw`, kept when the parse or the applier left notes); the
    proposal prompt prepends them, so they are hashed as well. Whether a
    section keeps its block can depend on the corpus (an applier note
    about heuristic scoping disappears when an exact corpus row arrives),
    so a re-ingest can move this fingerprint with the bill unchanged; the
    prompt did change, so the redraft is right.

    Not hashed: `effective_from`. It falls back to the bill's status
    date (see `_upsert_variant`), which moves with every action.
    """
    doc = {
        "ops": [
            {"kind": o.kind, "target": o.target,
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
    return f"{FINGERPRINT_SCHEME}:{digest}"


def _legacy_ops_fingerprint(ops: list[tuple[Op, str, bool]],
                            baseline_yaml: str | None) -> str:
    """The fingerprint as defined before FINGERPRINT_SCHEME existed.

    Byte for byte the old definition: the four parsed op fields and the
    applied flag, plus the baseline sha; no prefix. Kept only so a row
    stored under it can be compared (see inputs_changed).
    """
    doc = {
        "ops": [
            {"kind": o.kind, "target": o.target,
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
    payload = read_stored_payload(conn, bill_id, diffs)
    text_sha = payload.get("source_text_sha256")
    eff_from = _effective_from_for_bill(bill_row, payload)

    # Group all bill ops by their target encoded file. A single rule
    # YAML may encode multiple sections; we want every op against any of
    # those sections fed to the reencoder in one call so it can
    # cross-reference atoms. Unapplied ops (parsed instructions that
    # couldn't be applied to corpus text — including every redesignate)
    # are tracked too: they can't be auto-patched, but silently dropping
    # them meant a bill could amend an encoded rule with no variant and
    # no flag at all.
    applied_by_enc: dict[str, list[tuple[Op, str]]] = {}
    unapplied_by_enc: dict[str, list[tuple[Op, str]]] = {}
    block_raw_by_enc: dict[str, set[str]] = {}
    encoding_by_id: dict[str, sqlite3.Row] = {}
    scope_review_by_enc: dict[str, str] = {}
    for section in payload.get("sections", []):
        section_ops = (
            [(raw, True) for raw in section.get("applied_ops") or []]
            + [(raw, False) for raw in section.get("unapplied_ops") or []]
        )
        if not section_ops:
            continue
        target_citation = section["citation"]
        candidates = {enc["id"]: (enc, None) for enc in _encodings_for_section(conn, target_citation)}
        note = section.get("review_target")
        if is_session_law_note(target_citation):
            for enc in find_related_encodings(conn, target_citation):
                candidates[enc["id"]] = (enc, None)
        elif note:
            for enc in find_related_encodings(conn, note):
                candidates.setdefault(enc["id"], (enc, note))
        for enc, review_target in candidates.values():
            for raw_op, was_applied in section_ops:
                op_kind = raw_op["kind"]
                op_target = raw_op.get("target") or target_citation
                # Prefix matching finds every *related* file; only keep
                # ops that can actually *affect* this one (an add-end
                # against §2015 can't change what
                # statutes/7/2015/d/2/B.yaml encodes).
                affects = (
                    op_affects_encoding(enc["citation"], review_target, op_kind)
                    if review_target
                    else op_affects_indexed_encoding(enc["citation"], op_target, op_kind)
                    or (is_session_law_note(target_citation)
                        and op_affects_encoding(enc["citation"], op_target, op_kind))
                )
                if not affects:
                    continue
                if review_reason := section.get("scope_review"):
                    scope_review_by_enc[enc["id"]] = review_reason
                encoding_by_id[enc["id"]] = enc
                bucket = applied_by_enc if was_applied else unapplied_by_enc
                bucket.setdefault(enc["id"], []).append((Op(
                    kind=op_kind,
                    target=op_target,
                    needle=raw_op.get("needle", ""),
                    payload=raw_op.get("payload", ""),
                ), raw_op.get("raw") or ""))
                if section.get("block_raw"):
                    block_raw_by_enc.setdefault(enc["id"], set()).add(
                        section["block_raw"])

    for encoding_id in encoding_by_id:
        enc = encoding_by_id[encoding_id]
        applied_with_raw = applied_by_enc.get(encoding_id, [])
        unapplied_with_raw = unapplied_by_enc.get(encoding_id, [])
        applied_ops = [o for o, _ in applied_with_raw]
        unapplied_ops = [o for o, _ in unapplied_with_raw]
        fingerprint_ops = (
            [(o, raw, True) for o, raw in applied_with_raw]
            + [(o, raw, False) for o, raw in unapplied_with_raw]
        )
        block_raws = tuple(sorted(block_raw_by_enc.get(encoding_id, ())))
        file_path = enc["file_path"]
        repo = enc["repo"]
        repo_root = (Path(os.environ.get(
            f"{repo.upper().replace('-', '_')}_ROOT",
            str(Path.home() / repo),
        )))
        baseline_path = repo_root / file_path
        baseline_yaml = baseline_path.read_text() if baseline_path.exists() else None
        fingerprint = _ops_fingerprint(fingerprint_ops, baseline_yaml, block_raws)
        scope_note = scope_review_by_enc.get(encoding_id, "")
        if not scope_note and is_session_law_note(enc["citation"]):
            scope_note = NOTE_EDIT_REVIEW_REASON
        scope_review = bool(scope_note)
        if baseline_yaml is None:
            # Repo not checked out; record a no-op variant so the bill
            # page can show "no baseline available" rather than silently
            # dropping it.
            tier = _needs_review_tier(applied_ops + unapplied_ops) if scope_review else Tier.NO_OP
            outcome = _upsert_variant(
                conn, bill_id, encoding_id, file_path,
                tier=tier, patched_rule_names=[],
                baseline_yaml=None, patched_yaml=None,
                diff_summary=None,
                note=(f"Baseline YAML not on disk at {baseline_path}"
                      + (f". {scope_note}" if scope_note else "")),
                effective_from=eff_from,
                ops_fingerprint=fingerprint,
                legacy_fingerprint=_legacy_ops_fingerprint(
                    fingerprint_ops, None),
                text_sha256=text_sha,
                proposed_by=None,
                scope_review=scope_review,
            )
            counts["unchanged" if outcome == "unchanged" else tier.value] += 1
            continue
        if scope_review:
            tier = _needs_review_tier(applied_ops + unapplied_ops)
            patched_rules = []
            patched_yaml = None
            diff_summary = None
            note = (
                f"{len(applied_ops + unapplied_ops)} instruction(s) could not be "
                "auto-applied to RuleSpec — needs review."
            )
            if not applied_ops:
                note += " No verified applied corpus edit."

        elif applied_ops:
            atoms = _load_atoms(conn, encoding_id)
            result = reencode_rule_file(
                baseline_yaml, applied_ops, atoms, effective_from=eff_from,
            )
            tier = result.tier
            patched_rules = result.patched_rules
            patched_yaml = result.patched_yaml if tier == Tier.SUBSTITUTION else None
            diff_summary = result.diff_summary or None
            note = result.note or None
            if result.scope_review:
                scope_review = True
                scope_note = result.scope_review
                tier = _needs_review_tier(applied_ops + unapplied_ops)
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

        if scope_note:
            note = f"{note} {scope_note}" if note else scope_note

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
            ops_fingerprint=fingerprint,
            legacy_fingerprint=_legacy_ops_fingerprint(
                fingerprint_ops, baseline_yaml),
            text_sha256=text_sha,
            proposed_by="auto" if patched_yaml else None,
            scope_review=scope_review,
        )
        if outcome == "unchanged":
            counts["unchanged"] += 1
        else:
            counts["variants"] += 1
            counts[tier.value] = counts.get(tier.value, 0) + 1

    # Drop variants for files this bill's current diffs no longer touch
    # (e.g. an engrossed text dropped a section) — otherwise they'd claim
    # the bill still patches a rule it no longer amends.
    current_files = {
        encoding_by_id[eid]["file_path"] for eid in encoding_by_id
    }
    for row in conn.execute(
        "SELECT id, file_path FROM rule_variants WHERE bill_id=?",
        (bill_id,),
    ).fetchall():
        if row["file_path"] not in current_files:
            conn.execute("DELETE FROM rule_variants WHERE id=?", (row["id"],))
            counts["removed_stale"] = counts.get("removed_stale", 0) + 1

    return counts


def _store_legacy_fingerprint(conn: sqlite3.Connection, bill_id: str,
                              file_path: str, legacy: str | None) -> None:
    """Record the pre-scheme fingerprint (migration 062), when the local
    database has the column. Local only; sync never sends it."""
    if legacy is None or not any(
        r["name"] == "legacy_ops_fingerprint"
        for r in conn.execute("PRAGMA table_info(rule_variants)")
    ):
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
                    ops_fingerprint: str,
                    text_sha256: str | None,
                    proposed_by: str | None,
                    legacy_fingerprint: str | None = None,
                    scope_review: bool = False) -> str:
    """Insert/update one variant row. Returns 'inserted' | 'updated' |
    'unchanged'.

    Keep main's unchanged-input behavior, unless a review gate requires
    withdrawing a patch. A gate can change application status without a
    change in bill text or baseline.
    """
    row = conn.execute(
        """
        SELECT id, source_ops_fingerprint, proposed_by, proposed_model, tier,
               patched_rule_names, patched_yaml, diff_summary, note, effective_from
          FROM rule_variants WHERE bill_id=? AND file_path=?
        """,
        (bill_id, file_path),
    ).fetchone()
    rule_names = json.dumps(patched_rule_names)
    if row:
        was_llm = row["proposed_by"] == "llm"
        same_result = (
            row["tier"] == tier.value
            and row["proposed_by"] == proposed_by
            and row["patched_rule_names"] == rule_names
            and row["patched_yaml"] == patched_yaml
            and row["diff_summary"] == diff_summary
            and (not scope_review or row["note"] == note)
        )
        stored_effective_from = effective_from.isoformat()
        if row["source_ops_fingerprint"] == ops_fingerprint:
            if not scope_review or same_result:
                _store_legacy_fingerprint(conn, bill_id, file_path, legacy_fingerprint)
                return "unchanged"
            stored_effective_from = row["effective_from"] or stored_effective_from
        # A fingerprint from an older scheme is compared under its own
        # definition, so a definition change alone does not claim the
        # bill changed.
        superseded_llm = (was_llm
                          and inputs_changed(row["source_ops_fingerprint"],
                                             ops_fingerprint,
                                             legacy_fingerprint,
                                             scope_review=scope_review))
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
             stored_effective_from, ops_fingerprint, text_sha256,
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
