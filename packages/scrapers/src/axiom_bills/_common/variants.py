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
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path

from .amendment_blocks import parse_bill_amendments
from .citation_scope import is_session_law_note, normalize_citation, op_affects_encoding
from .corpus_client import citation_to_path, corpus_path_aliases
from .db import DEFAULT_DB
from .encodings import find_related_encodings
from .reencoder import Atom, Op, Tier, _classify_op, reencode_rule_file
from .section_preservation import stored_note_scope_proven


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
                   legacy: str | None, *, note_target: bool = False) -> bool:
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
    # v2 hashes the literal op target. A changed hash for a note may
    # reflect only its spelling or a previously unverified applied flag,
    # not a change in the bill. Until historical inputs can be verified,
    # redraft such proposals without emitting a supersession signal.
    if note_target:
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
    return find_related_encodings(conn, citation)


def _iso_date(raw: str | None) -> date | None:
    try:
        return date.fromisoformat(raw) if raw else None
    except (TypeError, ValueError):
        return None


def _fallback_effective_date(row: sqlite3.Row) -> date:
    raw = row["current_status_at"]
    try:
        return datetime.fromisoformat(raw.split(" ")[0]).date() if raw else date.today()
    except ValueError:
        return date.today()


def _instruction_key(op: dict) -> tuple:
    return (
        op["kind"], op.get("needle") or "", op.get("payload") or "",
        op.get("anchor") or "", op.get("redesignate_to") or "", bool(op.get("at_end")),
    )


def _has_current_codified_scope(op: dict, target: str) -> bool:
    source = op.get("scope_source")
    if source in ("sliced", "unscoped"):
        # Current codified fallbacks deliberately carry a null exact path.
        return "scope_path" in op and op["scope_path"] is None
    path = citation_to_path(target)
    return bool(path and source in ("block", "corpus")
                and op.get("scope_path") in corpus_path_aliases(path))


def _legacy_instruction_scopes(conn: sqlite3.Connection, bill_id: str,
                               text_sha: str | None) -> dict:
    """Classify instructions from the bill text version that produced the diff."""
    if not text_sha:
        return {}
    row = conn.execute(
        "SELECT text FROM bill_texts WHERE bill_id=? AND text_sha256=? LIMIT 1",
        (bill_id, text_sha),
    ).fetchone()
    if row is None:
        return {}
    scopes = defaultdict(Counter)
    for block in parse_bill_amendments(row["text"]):
        for op in block.operations:
            scope = (normalize_citation(block.target), normalize_citation(op.target))
            scopes[_instruction_key(vars(op))][scope] += 1
    return scopes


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
    payload = json.loads(diffs) if isinstance(diffs, str) else diffs
    text_sha = payload.get("source_text_sha256")
    statutory_date = _iso_date(payload.get("statutory_effective_from"))
    fallback_date = _fallback_effective_date(bill_row)
    legacy_scopes = None
    stored_instructions = None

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
    unverified_legacy_encodings: set[str] = set()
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
                # A persisted "applied" flag does not establish note
                # scope. Recompute can consume historical diffs directly,
                # without a corpus refresh or preservation step.
                if was_applied and (
                    is_session_law_note(target_citation) or is_session_law_note(op_target)
                ):
                    was_applied = stored_note_scope_proven(section, raw_op)
                elif was_applied and not _has_current_codified_scope(raw_op, op_target):
                    # The old serializer retained the operation prose but could
                    # omit the header that distinguished a note from the Code.
                    if legacy_scopes is None:
                        legacy_scopes = _legacy_instruction_scopes(conn, bill_id, text_sha)
                        stored_instructions = Counter(
                            (_instruction_key(op), normalize_citation(stored["citation"]),
                             normalize_citation(op.get("target") or stored["citation"]))
                            for stored in payload.get("sections", [])
                            for op in (stored.get("applied_ops") or [])
                            + (stored.get("unapplied_ops") or [])
                        )
                    instruction = _instruction_key(raw_op)
                    scope = (normalize_citation(target_citation), normalize_citation(op_target))
                    scopes = legacy_scopes.get(instruction, {})
                    # One parsed codified occurrence cannot prove duplicate
                    # historical rows when a different header is now refused.
                    was_applied = (
                        scopes.get(scope) == stored_instructions[(instruction, *scope)]
                        and not any(is_session_law_note(citation) for candidate in scopes
                                    for citation in candidate)
                    )
                    if not was_applied:
                        unverified_legacy_encodings.add(enc["id"])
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
        eff_from = statutory_date or fallback_date
        if statutory_date is None:
            previous = conn.execute(
                """SELECT effective_from FROM rule_variants
                   WHERE bill_id=? AND file_path=? AND source_ops_fingerprint=?""",
                (bill_id, file_path, fingerprint),
            ).fetchone()
            if previous:
                eff_from = _iso_date(previous["effective_from"]) or eff_from

        scope_note = (
            "Stored amendment scope could not be verified from the bill text."
            if encoding_id in unverified_legacy_encodings else ""
        )
        if baseline_yaml is None:
            # Repo not checked out; record a no-op variant so the bill
            # page can show "no baseline available" rather than silently
            # dropping it.
            outcome = _upsert_variant(
                conn, bill_id, encoding_id, file_path,
                tier=Tier.NO_OP, patched_rule_names=[],
                baseline_yaml=None, patched_yaml=None,
                diff_summary=None,
                note=f"Baseline YAML not on disk at {baseline_path}. {scope_note}".rstrip(),
                effective_from=eff_from,
                ops_fingerprint=fingerprint,
                legacy_fingerprint=_legacy_ops_fingerprint(
                    fingerprint_ops, None),
                text_sha256=text_sha,
                proposed_by=None,
                note_target=is_session_law_note(enc["citation"]),
            )
            counts["unchanged" if outcome == "unchanged" else "no_op"] += 1
            continue
        if any(is_session_law_note(op.target) for op in applied_ops + unapplied_ops):
            # Even corpus-proven note edits need separate matched-atom
            # proof before an automatic RuleSpec substitution is safe.
            # Do not feed persisted note instructions into the auto-patcher.
            tier = _needs_review_tier(applied_ops + unapplied_ops)
            patched_rules = []
            patched_yaml = None
            diff_summary = None
            note = ("Automatic RuleSpec substitution for note amendments requires "
                    "proof for the matched atom — needs review.")
            if unapplied_ops:
                note += (f" {len(unapplied_ops)} instruction(s) have no verified "
                         "applied corpus edit.")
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
            note_target=is_session_law_note(enc["citation"]),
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
                    note_target: bool = False) -> str:
    """Insert/update one variant row. Returns 'inserted' | 'updated' |
    'unchanged'.

    Preserve LLM proposals and their effective dates when the inputs
    match. Recompute automatic results when indexed rule scope changes.
    Changed inputs replace the row so propose-llm-variants can regenerate
    a stale proposal.
    """
    row = conn.execute(
        """
        SELECT id, source_ops_fingerprint, proposed_by, proposed_model, tier,
               patched_rule_names, patched_yaml, diff_summary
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
        )
        if row["source_ops_fingerprint"] == ops_fingerprint and (was_llm or same_result):
            _store_legacy_fingerprint(conn, bill_id, file_path,
                                      legacy_fingerprint)
            return "unchanged"
        # A fingerprint from an older scheme is compared under its own
        # definition, so a definition change alone does not claim the
        # bill changed.
        superseded_llm = (was_llm
                          and inputs_changed(row["source_ops_fingerprint"],
                                             ops_fingerprint,
                                             legacy_fingerprint,
                                             note_target=note_target))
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
