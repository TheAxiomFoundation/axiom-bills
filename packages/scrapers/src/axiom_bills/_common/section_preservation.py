"""Keep a stored diff section when the corpus stops answering for it.

``precompute-diffs`` rebuilds every section from the live corpus. CI
starts from an empty SQLite, so a corpus miss has nothing local to fall
back on, and the following ``sync-supabase`` would overwrite a section
that an earlier run had matched to real statutory text with "no corpus
text". A miss is a real empty answer, not an outage: ``corpus_client``
raises ``CorpusUnavailable`` when the service errors, and nothing in
``precompute-diffs`` catches it, so an outage stops the run. What a
miss does mean is that the corpus serves neither the path nor any
ancestor today. That set can shrink: axiom-corpus moved US serving to
RuleSpec-cited scopes in July 2026.

This module is the pure merge. It never touches a section the fresh
run matched, and it marks everything it keeps as stale. What it keeps
depends on whether the stored diff still answers the instruction:

* the fresh parse reads the same operations as the stored one: the whole
  stored section comes back, diff included;
* the parse changed (the parser moves between runs, and an unchanged
  bill text does not mean unchanged operations): only the corpus facts
  come back, which are the current-law text, heading, path and source.
  The operations are the fresh ones, none of them applied, and there is
  no diff, because the stored diff answers a parse that no longer holds.
"""
from __future__ import annotations

import copy
import json
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable

from .amendment_blocks import is_note_edit_target, parse_bill_amendments
from .citation_scope import (
    NOTE_EDIT_REVIEW_REASON,
    is_session_law_note,
    normalize_citation,
    op_affects_indexed_encoding,
)
from .corpus_client import (
    citation_to_path, corpus_path_aliases, corpus_path_matches_note, is_corpus_note_path,
)

# Derived from the rulespec index, not from corpus text, so the fresh
# run's values are the current ones even when its corpus lookup missed.
_ENCODING_FIELDS = ("encoding", "has_rulespec", "encoding_backlog")

# What the corpus said about the section. Independent of how the bill's
# instructions parse, so they survive a changed parse.
_CORPUS_FIELDS = (
    "in_corpus", "exact_corpus_match", "sliced_subsection",
    "matched_corpus_path", "heading", "citation_path", "current_text",
    "source_url", "corpus_fetched_at",
)

# What the parser reads out of an instruction. ``scope_source`` and
# ``note`` are by-products of applying it, so they are not compared.
# ``at_end`` was first parsed on 2026-08-25 and payloads written before
# this module existed do not carry it. A missing value compares as false,
# which is how those ops were applied, so a stored diff whose op now
# parses as "at the end" does not come back.
_OP_PARSE_FIELDS = (
    "kind", "needle", "payload", "anchor", "redesignate_to",
    "at_end", "raw",
)

# The ``note`` on each operation of a text-only section. It is read after
# a lead-in, so it carries none of its own: the reconciliation prompt
# renders an unapplied op as "[could not be auto-applied: <note>] <raw>".
NOT_REAPPLIED_NOTE = "the corpus did not serve this section at this refresh"
UNVERIFIED_SCOPE = "Stored amendment scope could not be verified from the bill text."


def touch_flags(sections: list[dict]) -> tuple[bool, bool, bool]:
    """(touches_corpus, touches_rulespec, needs_new_encoding).

    Same predicate as the bill_list_summary view: a match needs >=1
    parsed amendment op. Unapplied ops count: they're real amendment
    instructions the applier couldn't verify against corpus text (drift,
    every redesignate) — excluding them made such bills silently
    invisible to the re-encode trigger.
    """
    payload = {"sections": sections}
    touches_rulespec = any(
        s.get("encoding") and _all_ops(s) and not section_rulespec_needs_review(payload, s)
        for s in sections
    )
    touches_corpus = any(
        s.get("in_corpus") and s.get("citation_path")
        and (s.get("applied_ops") or s.get("unapplied_ops"))
        for s in sections
    )
    # Amends inside an encoded program area but no existing rule file
    # is affected → new provision → encoder backlog.
    needs_new_encoding = any(
        s.get("encoding_backlog") and not s.get("scope_review") for s in sections
    )
    return bool(touches_corpus), bool(touches_rulespec), bool(needs_new_encoding)


def has_corpus_miss(payload: dict | None) -> bool:
    """Does this diffs payload hold any section the corpus didn't answer?"""
    return any(
        not s.get("in_corpus") for s in (payload or {}).get("sections") or []
    )


def _all_ops(section: dict) -> list[dict]:
    return (section.get("applied_ops") or []) + (section.get("unapplied_ops") or [])


def _preservation_citation(citation: str) -> str:
    return normalize_citation(citation) if is_session_law_note(citation) else citation


def _op_keys(section: dict) -> list[tuple[str, ...]]:
    return sorted(
        (_preservation_citation(str(op.get("target") or "").strip()),
         *(str(op.get(field) or "").strip() for field in _OP_PARSE_FIELDS))
        for op in _all_ops(section)
    )


def _same_instruction(fresh: dict, stored: dict, *, same_bill_text: bool) -> bool:
    """Is the stored diff still the answer to the fresh section's ops?

    The parsed operations have to match field for field. An unchanged
    bill text is not enough: the parser changes between runs, and a newer
    parse of the same text can read more operations, or different ones.

    Matching operations settle it when there are any to compare. With
    none on either side, only an unchanged bill text shows the two
    sections are the same one.
    """
    if _op_keys(fresh) != _op_keys(stored):
        return False
    has_raw = any((op.get("raw") or "").strip() for op in _all_ops(fresh))
    return same_bill_text or has_raw


def _instruction_scope(section: str, op: dict) -> tuple[str, str]:
    return _preservation_citation(section), _preservation_citation(op.get("target") or section)


def _instruction_key(op: dict) -> tuple:
    return (
        op.get("kind"), op.get("needle") or "", op.get("payload") or "",
        op.get("anchor") or "", op.get("redesignate_to") or "", bool(op.get("at_end")),
    )


def _current_codified_scope(op: dict, target: str, *, applied: bool) -> bool:
    source = op.get("scope_source")
    if not applied or source in ("sliced", "unscoped"):
        # Current serializers include a null exact path for unresolved and
        # fallback operations. Main's older serializer omitted the field.
        return "scope_path" in op and op["scope_path"] is None
    path = citation_to_path(target)
    return bool(path and source in ("block", "corpus")
                and op.get("scope_path") in corpus_path_aliases(path))


def _note_scope(section: dict) -> bool:
    if is_note_edit_target(section.get("citation") or ""):
        return True
    if any(
        is_note_edit_target(op.get("target") or "")
        or is_corpus_note_path(op.get("scope_path") or "")
        for op in _all_ops(section)
    ):
        return True
    return any(
        is_corpus_note_path(path)
        for path in (section.get("matched_corpus_path"), section.get("citation_path"))
        if path
    )


def bill_text_at_sha(conn: sqlite3.Connection, bill_id: str, sha: str | None) -> str | None:
    if not sha:
        return None
    row = conn.execute(
        "SELECT text FROM bill_texts WHERE bill_id=? AND text_sha256=? LIMIT 1",
        (bill_id, sha),
    ).fetchone()
    return row[0] if row else None


def _restore_gated_instruction(section: dict, block) -> dict:
    """Recover instructions from a snapshot written by the earlier gates."""
    citation = section.get("citation") or ""
    if (not block.scope_review or citation == block.target
            or block.scope_review not in (section.get("parse_warnings") or [])
            or not (citation.startswith("unresolved:") or citation == block.review_target)):
        return section
    recovered = {
        **section,
        "citation": block.target,
        "block_raw": block.raw[:1200],
        "scope_review": block.scope_review,
        "applied_ops": [],
        "unapplied_ops": [
            {**vars(op), "note": block.scope_review} for op in block.operations
        ],
    }
    if block.review_target:
        recovered["review_target"] = block.review_target
        if section.get("in_corpus"):
            recovered["review_corpus"] = {
                name: section.get(name) for name in (
                    "exact_corpus_match", "matched_corpus_path", "heading", "current_text",
                    "source_url", "corpus_fetched_at",
                )
            }
    # The previous citation's corpus and encoding cannot describe this target.
    recovered.update(
        in_corpus=False, exact_corpus_match=False, sliced_subsection=False,
        matched_corpus_path=None, citation_path=None, heading=None, source_url=None,
        corpus_fetched_at=None, current_text=None, applied_text=None, diff=[],
        has_rulespec=False, encoding=None, encoding_backlog=False, axiom_url=None,
    )
    return recovered


def verify_stored_section_scope(
    payload: dict | None, *, bill_text_for_sha: Callable[[str], str | None] | None = None,
    mark_checked: bool = False,
) -> dict | None:
    """Classify stored instructions before using edits or assigning their scope.

    Main's serializer could omit the header and flatten a note to its Code
    section. Reparse the source version and compare both parsed targets and
    occurrence counts. Current application provenance can serve when the
    source version is unavailable. Neither kind of proof enables note edits.
    """
    if not payload:
        return payload
    sections = payload.get("sections") or []
    sha = payload.get("source_text_sha256")
    text = bill_text_for_sha(sha) if sha and bill_text_for_sha else None
    parsed = defaultdict(lambda: defaultdict(list))
    stored_counts = Counter()
    if text is not None:
        blocks = parse_bill_amendments(text)
        if len(sections) == len(blocks):
            sections = [
                _restore_gated_instruction(section, block)
                for section, block in zip(sections, blocks, strict=True)
            ]
        for block in blocks:
            for op in block.operations:
                instruction = vars(op)
                key = _instruction_key(instruction)
                scope = _instruction_scope(block.target, instruction)
                parsed[key][scope].append(block)
        stored_counts.update(
            (_instruction_key(op), _instruction_scope(section.get("citation") or "", op))
            for section in sections
            for op in _all_ops(section)
        )

    checked = []
    for section in sections:
        reason = section.get("scope_review")
        raw = section.get("block_raw")
        review_target = section.get("review_target")
        applied_ops = section.get("applied_ops") or []
        if _note_scope(section):
            reason = NOTE_EDIT_REVIEW_REASON
        elif _has_delta(section) and not applied_ops:
            reason = reason or UNVERIFIED_SCOPE
        operations = [(op, True) for op in applied_ops] + [
            (op, False) for op in section.get("unapplied_ops") or []
        ]
        for op, was_applied in operations:
            if reason and review_target:
                break
            scope = _instruction_scope(section.get("citation") or "", op)
            instruction = _instruction_key(op)
            current = _current_codified_scope(op, scope[1], applied=was_applied)
            scopes = parsed.get(instruction, {})
            matching_blocks = scopes.get(scope, ())
            by_raw = [block for block in matching_blocks if block.raw[:1200] == raw]
            gated = [block for block in (by_raw or matching_blocks) if block.scope_review]
            if not gated and len(matching_blocks) != stored_counts[instruction, scope]:
                # Older payloads could store the same note instruction under a
                # different citation. A proven exact match takes precedence.
                gated = [
                    block for blocks in scopes.values() for block in blocks
                    if block.scope_review == NOTE_EDIT_REVIEW_REASON
                ]
            if gated:
                reason = reason or gated[0].scope_review
                if len(gated) == 1:
                    raw = gated[0].raw[:1200]
                    review_target = gated[0].review_target
            elif not (current if text is None else
                      len(matching_blocks) == stored_counts[instruction, scope]):
                reason = reason or UNVERIFIED_SCOPE
            reason = reason or op.get("scope_review")
        if reason:
            section = _review_only(section, section, reason, raw=raw)
            if review_target:
                section["review_target"] = review_target
        checked.append(section)
    if mark_checked:
        return {**payload, "sections": checked, "scope_checked": True}
    return {**payload, "sections": checked} if checked != (payload.get("sections") or []) else payload


def read_stored_payload(conn: sqlite3.Connection, bill_id: str, raw) -> dict | None:
    payload = json.loads(raw) if isinstance(raw, str) else raw
    return verify_stored_section_scope(
        payload, bill_text_for_sha=lambda sha: bill_text_at_sha(conn, bill_id, sha),
    )


def variant_scope_needs_review(
    payload: dict | None, citation: str | None, file_path: str,
) -> bool:
    """Does any review-only section of a checked payload drive this variant?"""
    if not citation or is_note_edit_target(citation):
        return True
    return any(
        section.get("scope_review")
        and (
            (section.get("encoding") or {}).get("file_path") == file_path
            or any(
                op_affects_indexed_encoding(
                    citation, op.get("target") or section.get("citation") or "",
                    op.get("kind") or "",
                )
                for op in _all_ops(section)
            )
        )
        for section in (payload or {}).get("sections") or []
    )


def section_rulespec_needs_review(payload: dict | None, section: dict) -> bool:
    """Include review instructions from every section that touches this file."""
    encoding = section.get("encoding") or {}
    return bool(section.get("scope_review")) or bool(encoding and variant_scope_needs_review(
        payload, encoding.get("citation") or section.get("citation"), encoding.get("file_path"),
    ))


def _text_only(fresh: dict, stored: dict, *, operation_note: str = NOT_REAPPLIED_NOTE) -> dict:
    """The fresh section, carrying the stored section's corpus facts.

    Same shape ``precompute-diffs`` writes when it finds the text and can
    apply nothing: every operation unapplied, ``applied_text`` equal to
    ``current_text``, no diff.
    """
    kept = copy.deepcopy(fresh)
    for field in _CORPUS_FIELDS:
        kept[field] = copy.deepcopy(stored.get(field))
    kept["applied_text"] = kept["current_text"]
    kept["diff"] = []
    kept["applied_ops"] = []
    kept["unapplied_ops"] = [
        {**op, "note": operation_note} for op in _all_ops(fresh)
    ]
    kept["corpus_diff_dropped"] = True
    return kept


def _has_delta(section: dict) -> bool:
    return bool(
        section.get("applied_ops")
        or section.get("diff")
        or (
            section.get("applied_text") is not None
            and section.get("applied_text") != section.get("current_text")
        )
    )


def _review_only(fresh: dict, stored: dict, reason: str, *, raw: str | None) -> dict:
    kept = _text_only(fresh, stored, operation_note=reason)
    if not (stored.get("corpus_diff_dropped") or _has_delta(stored)):
        kept.pop("corpus_diff_dropped")
    kept["scope_review"] = reason
    for op in kept["unapplied_ops"]:
        op["scope_review"] = reason
        if "scope_source" in op:
            op["scope_source"] = ""
        if "scope_path" in op:
            op["scope_path"] = None
    if raw:
        kept["block_raw"] = raw
    warnings = list(kept.get("parse_warnings") or [])
    if reason not in warnings:
        warnings.append(reason)
    kept["parse_warnings"] = warnings
    return kept


def preserve_stored_sections(
    fresh: dict | None,
    stored: dict | None,
    *,
    stored_as_of: str | None = None,
    bill_text_for_sha: Callable[[str], str | None] | None = None,
) -> tuple[dict | None, int]:
    """Merge ``stored`` sections into ``fresh`` where fresh missed corpus.

    Returns ``(payload, n_preserved)``. ``fresh`` is never mutated; with
    nothing to preserve it is returned as is.

    A stored section is used only when all of these hold:

    * the fresh section has a citation and ``in_corpus`` false;
    * the stored section at the same canonical citation and the same position
      among sections with that citation has ``in_corpus`` true and
      carries ``current_text``;
    * both payloads hold the same number of sections for that citation,
      so position is unambiguous;
    * a session-law note's stored corpus paths identify that note.

    When the parsed operations also match (see ``_same_instruction``)
    and the scope is verified as codified, the whole stored
    section comes back. Otherwise only its corpus facts do, under the
    fresh operations, marked ``corpus_diff_dropped``.

    ``corpus_text_as_of`` is the stored section's ``corpus_fetched_at``
    when it has one, and ``corpus_text_as_of_exact`` is then true. That
    is when the text came from the corpus, which a local cache can make
    earlier than the run that computed the payload. Sections written
    before ``corpus_fetched_at`` existed fall back to ``stored_as_of``,
    the remote row's ``last_scraped_at``. The scrape stamps that column
    before the run computes its diffs, and a run that computes no diffs
    moves it without touching the payload, so it only says the text comes from a
    refresh that started on or before that time. A section already marked
    stale keeps its original date through later runs.
    """
    if not fresh or not stored:
        return fresh, 0
    fresh = verify_stored_section_scope(fresh, bill_text_for_sha=bill_text_for_sha)
    stored = verify_stored_section_scope(stored, bill_text_for_sha=bill_text_for_sha)
    fresh_sections = fresh.get("sections") or []
    stored_sections = stored.get("sections") or []
    if not fresh_sections or not stored_sections:
        return fresh, 0

    sha = fresh.get("source_text_sha256")
    same_bill_text = bool(sha) and sha == stored.get("source_text_sha256")

    stored_by_citation: dict[str, list[dict]] = defaultdict(list)
    for section in stored_sections:
        stored_by_citation[_preservation_citation(section.get("citation") or "")].append(section)
    fresh_citations = [_preservation_citation(s.get("citation") or "") for s in fresh_sections]
    fresh_counts = Counter(fresh_citations)

    merged: list[dict] = []
    seen: Counter[str] = Counter()
    preserved = 0
    for section, citation in zip(fresh_sections, fresh_citations, strict=True):
        position = seen[citation]
        seen[citation] += 1
        candidates = stored_by_citation.get(citation) or []
        keep = (
            bool(citation)
            and not section.get("in_corpus")
            and len(candidates) == fresh_counts[citation]
            and candidates[position].get("in_corpus")
            and candidates[position].get("current_text")
        )
        if not keep:
            merged.append(section)
            continue
        source = candidates[position]
        if is_session_law_note(citation):
            paths = {source.get("matched_corpus_path"), source.get("citation_path")} - {None, ""}
            if not paths or not all(corpus_path_matches_note(citation, path) for path in paths):
                merged.append(section)
                continue
        scope_review = section.get("scope_review") or source.get("scope_review")
        if scope_review:
            kept = _review_only(section, source, scope_review,
                                raw=section.get("block_raw") or source.get("block_raw"))
        elif _same_instruction(section, source, same_bill_text=same_bill_text):
            kept = copy.deepcopy(source)
            for field in _ENCODING_FIELDS:
                if field in section:
                    kept[field] = section[field]
        else:
            kept = _text_only(section, source)
        kept["corpus_stale"] = True
        if source.get("corpus_text_as_of"):
            kept["corpus_text_as_of"] = source["corpus_text_as_of"]
            kept["corpus_text_as_of_exact"] = bool(
                source.get("corpus_text_as_of_exact"))
        elif source.get("corpus_fetched_at"):
            kept["corpus_text_as_of"] = source["corpus_fetched_at"]
            kept["corpus_text_as_of_exact"] = True
        else:
            kept["corpus_text_as_of"] = stored_as_of
            kept["corpus_text_as_of_exact"] = False
        # The corpus no longer serves this path, so the Axiom link would
        # land on a not-found page. ``source_url`` (the official source)
        # still stands.
        kept["axiom_url"] = None
        merged.append(kept)
        preserved += 1

    if not preserved:
        return fresh, 0
    return {**fresh, "sections": merged}, preserved
