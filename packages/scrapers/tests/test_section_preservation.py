"""A corpus miss must not overwrite a section an earlier run matched.

axiom-corpus stopped serving most of the US Code in July 2026 (serving
moved to RuleSpec-cited scopes). A fresh CI run then computes "no corpus
text" for a section whose stored diff holds real statutory text. (An
outage is a different case: `corpus_client` raises `CorpusUnavailable`
and the run stops.) These tests pin the merge that keeps the stored
section, and the two places it runs: `hydrate-diffs` and the
`sync-supabase` backstop. Supabase is never contacted.
"""

from __future__ import annotations

import copy
import json
import sqlite3
from pathlib import Path

import pytest
from hypothesis import example, given, strategies as st

from axiom_bills._common import supabase_sync
from axiom_bills._common.section_preservation import (
    NOT_REAPPLIED_NOTE,
    has_corpus_miss,
    preserve_stored_sections,
    touch_flags,
)


MIGRATIONS = Path(__file__).resolve().parents[3] / "db" / "migrations"
SCHEMA_MIGRATIONS = [
    "001_init.sql",
    "004_encodings_and_citations.sql",
    "007_rule_variants.sql",             # 056 alters it
    "056_variant_source_tracking.sql",   # adds bills.diffs
    "057_bill_touch_flags.sql",          # adds bills.touches_rulespec
    "058_needs_new_encoding.sql",
]

NOTE_EDIT_REVIEW_REASON = "note edits are review-only until note scope is grammar-proven"
OSHA = "29 USC 655(b)"
OP = {"kind": "strike-insert", "target": OSHA, "needle": "30 days",
      "payload": "60 days", "scope_source": "sliced", "scope_path": None,
      "raw": "by striking “30 days” and "
                                   "inserting “60 days”"}


def _matched(citation: str = OSHA, **overrides) -> dict:
    """A section as an earlier run stored it: matched to corpus text."""
    section = {
        "citation": citation,
        "in_corpus": True,
        "exact_corpus_match": False,
        "sliced_subsection": True,
        "matched_corpus_path": "us/statute/29/655",
        "heading": "Standards",
        "citation_path": "us/statute/29/655",
        "current_text": "within 30 days after publication",
        "applied_text": "within 60 days after publication",
        "diff": [{"op": "replace"}],
        "applied_ops": [dict(OP)],
        "unapplied_ops": [],
        "parse_warnings": [],
        "block_raw": None,
        "has_rulespec": False,
        "encoding": None,
        "encoding_backlog": False,
        "axiom_url": "https://app.axiom-foundation.org/us/statute/29/655",
        "source_url": "https://uscode.house.gov/view.xhtml?req=29-655",
    }
    section.update(overrides)
    return section


def _missed(citation: str = OSHA, **overrides) -> dict:
    """The same section as a fresh run computes it on a corpus miss."""
    section = {
        "citation": citation,
        "in_corpus": False,
        "exact_corpus_match": False,
        "sliced_subsection": False,
        "matched_corpus_path": None,
        "heading": None,
        "citation_path": None,
        "current_text": None,
        "applied_text": None,
        "diff": [],
        "applied_ops": [],
        "unapplied_ops": [dict(OP)],
        "parse_warnings": [],
        "block_raw": None,
        "has_rulespec": False,
        "encoding": None,
        "encoding_backlog": False,
        "axiom_url": None,
        "source_url": None,
    }
    section.update(overrides)
    return section


def _payload(*sections: dict, sha: str | None = "sha-1") -> dict:
    return {"sections": list(sections), "source_text_sha256": sha,
            "statutory_effective_from": None}


# ---------------------------------------------------------------- pure merge


def test_keeps_stored_section_when_bill_text_is_unchanged():
    fresh, stored = _payload(_missed()), _payload(_matched())

    merged, kept = preserve_stored_sections(
        fresh, stored, stored_as_of="2026-07-02T13:58:48+00:00")

    assert kept == 1
    section = merged["sections"][0]
    assert section["in_corpus"] is True
    assert section["current_text"] == "within 30 days after publication"
    assert section["diff"] == [{"op": "replace"}]
    assert section["corpus_stale"] is True
    assert section["corpus_text_as_of"] == "2026-07-02T13:58:48+00:00"
    # The official source still stands; the Axiom page no longer exists.
    assert section["source_url"].startswith("https://uscode.house.gov/")
    assert section["axiom_url"] is None


@given(section=st.integers(min_value=1),
       fresh_marker=st.sampled_from(("(note)", " note", ", NOTE")),
       stored_marker=st.sampled_from(("(note)", " note", ", NOTE")))
@example(section=32, fresh_marker=" note", stored_marker="(note)")
@example(section=32, fresh_marker="(note)", stored_marker=" note")
def test_equivalent_note_citations_keep_corpus_context(section, fresh_marker, stored_marker):
    fresh_citation = f"26 USC {section}{fresh_marker}"
    stored_citation = f"26 USC {section}{stored_marker}"
    path = f"us/statute/26/{section}/note"
    fresh = _missed(fresh_citation, unapplied_ops=[{**OP, "target": fresh_citation}])
    stored = _matched(stored_citation, citation_path=path, matched_corpus_path=path,
                      exact_corpus_match=True, sliced_subsection=False,
                      applied_ops=[{**OP, "target": stored_citation,
                                    "scope_source": "block", "scope_path": path}])

    merged, kept = preserve_stored_sections(_payload(fresh), _payload(stored))

    assert kept == 1
    (preserved,) = merged["sections"]
    assert preserved["current_text"] == stored["current_text"]
    assert preserved["applied_text"] == stored["current_text"]
    assert preserved["applied_ops"] == preserved["diff"] == []
    assert preserved["unapplied_ops"][0]["note"] == NOTE_EDIT_REVIEW_REASON
    assert preserved["corpus_stale"] is True


@pytest.mark.parametrize(("matched_path", "citation_path"), [
    ("us/statute/26/32", "us/statute/26/32"),
    ("us/statute/26/32/a/note", "us/statute/26/32/a/note"),
    ("us/statute/26/321/note", "us/statute/26/321/note"),
    ("us/statute/26/32", "us/statute/26/32/note"),
    (None, None),
])
def test_legacy_note_diff_with_unverified_corpus_path_stays_a_miss(matched_path, citation_path):
    citation = "26 USC 32(note)"
    op = {**OP, "target": citation}
    fresh = _payload(_missed(citation, unapplied_ops=[op]))
    stored = _payload(_matched(citation, matched_corpus_path=matched_path,
                               citation_path=citation_path, applied_ops=[op]))

    merged, kept = preserve_stored_sections(fresh, stored)

    assert kept == 0
    assert not merged["sections"][0]["in_corpus"]
    assert merged["sections"][0]["unapplied_ops"][0]["note"] == NOTE_EDIT_REVIEW_REASON


def test_stored_unscoped_note_edit_preserves_only_corpus_text():
    citation = "26 USC 32 note"
    path = "us/statute/26/32/note"
    op = {**OP, "target": f"{citation}(a)(1)"}
    fresh = _payload(_missed(citation, unapplied_ops=[op]))
    stored = _payload(_matched(citation, matched_corpus_path=path,
                               citation_path=path,
                               applied_ops=[{**op, "scope_source": "unscoped"}]))

    merged, kept = preserve_stored_sections(fresh, stored)

    assert kept == 1
    (section,) = merged["sections"]
    assert section["current_text"] == stored["sections"][0]["current_text"]
    assert section["applied_text"] == section["current_text"]
    assert section["diff"] == []
    assert section["applied_ops"] == []
    assert section["scope_review"] == NOTE_EDIT_REVIEW_REASON
    assert section["unapplied_ops"] == [
        {**op, "scope_source": "", "note": NOTE_EDIT_REVIEW_REASON,
         "scope_review": NOTE_EDIT_REVIEW_REASON}
    ]
    assert section["corpus_diff_dropped"] is True


@pytest.mark.parametrize(("citation", "scope", "current_text"), [
    ("26 USC 32 note(1)", "block", "(1) Use the old rate."),
    ("26 USC 32 note", "sliced", "(a) First. (1) Use the old rate."),
], ids=("ancestor-block-scope", "nested-slice"))
def test_stored_note_strike_with_unverified_slice_drops_diff(citation, scope, current_text):
    path = "us/statute/26/32/note"
    op = {"kind": "strike-insert", "target": "26 USC 32 note(1)", "needle": "old rate",
          "payload": "new rate", "raw": 'by striking "old rate" and inserting "new rate"'}
    fresh = _missed(citation, unapplied_ops=[op])
    stored = _matched(citation, matched_corpus_path=path, citation_path=path,
                      exact_corpus_match=scope == "sliced", sliced_subsection=scope == "block",
                      current_text=current_text,
                      applied_text=current_text.replace("old rate", "new rate"),
                      applied_ops=[{**op, "scope_source": scope}])

    merged, kept = preserve_stored_sections(_payload(fresh), _payload(stored))

    assert kept == 1
    (section,) = merged["sections"]
    assert section["current_text"] == stored["current_text"]
    assert section["applied_text"] == stored["current_text"]
    assert section["diff"] == []
    assert section["applied_ops"] == []
    assert section["scope_review"] == NOTE_EDIT_REVIEW_REASON
    assert section["unapplied_ops"] == [
        {**op, "note": NOTE_EDIT_REVIEW_REASON, "scope_review": NOTE_EDIT_REVIEW_REASON}
    ]
    assert section["corpus_diff_dropped"] is True


def _historical_note_strike(*, ancestor=False, canonical=False):
    """Freeze the 859b4b6 serializer's shape, before either scope field.

    The exact-parent case is from parsing:
    Section 101 of the Example Act (26 U.S.C. 32(note)) is amended by
    striking "$600" in paragraph (1).
    Its old applier struck the unique $600 in paragraph (2) instead.
    """
    old_citation = "26 USC 32(note)"
    new_citation = "26 USC 32 note" if canonical else old_citation
    op = {
        "kind": "strike",
        "target": old_citation + "(1)",
        "needle": "$600",
        "payload": "",
        "anchor": "",
        "redesignate_to": "",
        "raw": 'by striking "$600" in paragraph (1)',
    }
    path = "us/statute/26/32/note"
    stored = _matched(
        old_citation + ("(1)" if ancestor else ""),
        exact_corpus_match=not ancestor,
        sliced_subsection=ancestor,
        matched_corpus_path=path,
        citation_path=path,
        current_text="(2) $600.",
        applied_text="(2) .",
        diff=[{"kind": "remove", "text": "(2) $600."},
              {"kind": "add", "text": "(2) ."}],
        applied_ops=[op],
    )
    fresh = _missed(
        new_citation + ("(1)" if ancestor else ""),
        unapplied_ops=[{**op, "target": new_citation + "(1)"}],
    )
    return fresh, stored


@pytest.mark.parametrize("ancestor", [False, True], ids=["exact-parent", "ancestor"])
@pytest.mark.parametrize("canonical", [False, True], ids=["same-spelling", "normalized"])
def test_historical_note_strike_without_op_scope_drops_diff(ancestor, canonical):
    fresh, stored = _historical_note_strike(ancestor=ancestor, canonical=canonical)

    merged, count = preserve_stored_sections(_payload(fresh), _payload(stored))

    assert count == 1
    section = merged["sections"][0]
    assert section["current_text"] == "(2) $600."
    assert section["applied_text"] == "(2) $600."
    assert section["diff"] == []
    assert section["applied_ops"] == []
    assert section["unapplied_ops"][0]["note"]
    assert section["corpus_diff_dropped"] is True


@pytest.mark.parametrize("scope", [
    {"scope_source": "unknown"},
    {"scope_source": "block", "scope_path": "us/statute/26/32/note/1"},
    {"scope_source": "corpus"},
    {"scope_source": "corpus", "scope_path": "us/statute/26/32/note/2"},
    {"scope_source": "sliced", "scope_path": "us/statute/26/32/note/1"},
], ids=["unknown", "nested-block", "missing-path", "wrong-path", "slice"])
def test_exact_parent_path_cannot_vouch_for_nested_op(scope):
    fresh, stored = _historical_note_strike()
    stored["applied_ops"][0].update(scope)
    merged, kept = preserve_stored_sections(_payload(fresh), _payload(stored))
    assert kept == 1
    assert merged["sections"][0]["corpus_diff_dropped"] is True


@pytest.mark.parametrize("ancestor", [False, True], ids=["exact-parent", "ancestor"])
def test_exact_child_proof_keeps_context_and_gates_nested_strike(ancestor):
    fresh, stored = _historical_note_strike(ancestor=ancestor, canonical=True)
    stored["current_text"] = "(1) $600." if ancestor else "(1) $600. (2) $750."
    stored["applied_text"] = "(1) ." if ancestor else "(1) . (2) $750."
    stored["applied_ops"][0].update(
        scope_source="corpus", scope_path="us/statute/26/32/NoTe/1")
    stored["diff"] = [
        {"kind": "remove", "text": stored["current_text"]},
        {"kind": "add", "text": stored["applied_text"]},
    ]

    merged, kept = preserve_stored_sections(_payload(fresh), _payload(stored))
    assert kept == 1
    section = merged["sections"][0]
    assert section["corpus_diff_dropped"]
    assert section["applied_text"] == stored["current_text"]
    assert section["applied_ops"] == section["diff"] == []
    assert section["unapplied_ops"][0]["note"] == NOTE_EDIT_REVIEW_REASON


@pytest.mark.parametrize(("applied_text", "diff", "dropped"), [
    ("$600.", [{"kind": "remove", "text": "$600."}], True),
    ("$750.", [], True),
    ("$600.", [], False),
], ids=["orphan-diff", "orphan-edit", "unchanged"])
def test_note_delta_without_any_applied_op_is_not_proven(applied_text, diff, dropped):
    citation = "26 USC 32 note"
    path = "us/statute/26/32/note"
    fresh = _missed(citation, unapplied_ops=[])
    stored = _matched(
        citation, current_text="$600.", applied_text=applied_text, diff=diff,
        citation_path=path, matched_corpus_path=path, exact_corpus_match=True,
        sliced_subsection=False, applied_ops=[], unapplied_ops=[],
    )

    merged, kept = preserve_stored_sections(_payload(fresh), _payload(stored))

    assert kept == 1
    section = merged["sections"][0]
    assert section["current_text"] == section["applied_text"] == "$600."
    assert section["diff"] == []
    assert bool(section.get("corpus_diff_dropped")) is dropped


def test_never_mutates_its_inputs():
    fresh, stored = _payload(_missed()), _payload(_matched())
    fresh_before, stored_before = copy.deepcopy(fresh), copy.deepcopy(stored)

    preserve_stored_sections(fresh, stored, stored_as_of="2026-07-02")

    assert fresh == fresh_before
    assert stored == stored_before


def test_fresh_match_always_wins():
    """A section the corpus answered is never replaced by an older one."""
    fresh_section = _matched(current_text="within 45 days after publication")
    fresh, stored = _payload(fresh_section), _payload(_matched())

    merged, kept = preserve_stored_sections(fresh, stored, stored_as_of="x")

    assert kept == 0
    assert merged is fresh
    assert "corpus_stale" not in merged["sections"][0]


def test_stale_section_clears_once_corpus_answers_again():
    stale = _matched(corpus_stale=True, corpus_text_as_of="2026-07-02")
    fresh, stored = _payload(_matched()), _payload(stale)

    merged, kept = preserve_stored_sections(fresh, stored, stored_as_of="x")

    assert kept == 0
    assert "corpus_stale" not in merged["sections"][0]


def test_stored_miss_is_not_preserved():
    """A section that never matched (new law, bad citation) stays a miss."""
    fresh, stored = _payload(_missed()), _payload(_missed())

    merged, kept = preserve_stored_sections(fresh, stored, stored_as_of="x")

    assert kept == 0
    assert merged["sections"][0]["in_corpus"] is False


NEW_OP = {**OP, "payload": "90 days",
          "raw": "by striking “30 days” and inserting “90 days”"}


def _assert_text_only(section: dict, ops: list[dict]) -> None:
    """Corpus facts from the stored section, operations from the fresh
    one, nothing applied, no diff."""
    stored = _matched()
    for field in ("in_corpus", "citation_path", "heading", "current_text",
                  "matched_corpus_path", "source_url", "sliced_subsection"):
        assert section[field] == stored[field], field
    assert section["corpus_stale"] is True
    assert section["corpus_diff_dropped"] is True
    assert section["diff"] == []
    assert section["applied_ops"] == []
    assert section["applied_text"] == stored["current_text"]
    assert section["unapplied_ops"] == [
        {**op, "note": NOT_REAPPLIED_NOTE} for op in ops
    ]
    assert section["axiom_url"] is None


def test_changed_instruction_keeps_the_text_and_drops_the_diff():
    """The stored diff answers a different instruction: showing it would
    present an amendment the bill no longer makes. The current-law text
    is still the text of this citation, so that much is kept."""
    fresh = _payload(_missed(unapplied_ops=[dict(NEW_OP)]), sha="sha-2")
    stored = _payload(_matched(), sha="sha-1")

    merged, kept = preserve_stored_sections(fresh, stored, stored_as_of="x")

    assert kept == 1
    _assert_text_only(merged["sections"][0], [NEW_OP])


def test_unchanged_bill_text_does_not_vouch_for_a_changed_parse():
    """The parser moves between runs. Same bill text, but today's parse
    reads a second operation the stored one never saw: the stored diff
    must not come back as the answer to both."""
    second = {**OP, "needle": "December 31, 2025",
              "payload": "December 31, 2030",
              "raw": "by striking “December 31, 2025” and inserting "
                     "“December 31, 2030”"}
    fresh = _payload(_missed(unapplied_ops=[dict(OP), dict(second)]),
                     sha="sha-1")
    stored = _payload(_matched(), sha="sha-1")

    merged, kept = preserve_stored_sections(fresh, stored, stored_as_of="x")

    assert kept == 1
    _assert_text_only(merged["sections"][0], [OP, second])


def test_same_raw_text_parsed_differently_is_a_changed_parse():
    """Equal `raw` is not enough: the parse fields have to match too."""
    reparsed = {**OP, "needle": "30 days after"}
    fresh = _payload(_missed(unapplied_ops=[reparsed]), sha="sha-1")
    stored = _payload(_matched(), sha="sha-1")

    merged, _ = preserve_stored_sections(fresh, stored, stored_as_of="x")

    _assert_text_only(merged["sections"][0], [reparsed])


def test_application_by_products_do_not_count_as_a_changed_parse():
    """`note` and `scope_source` come from applying an op, not parsing it."""
    stored_section = _matched(
        applied_ops=[], diff=[], applied_text=_matched()["current_text"],
        unapplied_ops=[{**OP, "note": "needle not found",
                        "scope_source": "heuristic"}])
    fresh = _payload(_missed(), sha="sha-1")

    merged, kept = preserve_stored_sections(
        fresh, _payload(stored_section, sha="sha-1"), stored_as_of="x")

    assert kept == 1
    assert "corpus_diff_dropped" not in merged["sections"][0]
    assert merged["sections"][0]["unapplied_ops"][0]["note"] == "needle not found"


def test_a_text_only_section_survives_the_next_run_unchanged():
    fresh = _payload(_missed(unapplied_ops=[dict(NEW_OP)]), sha="sha-1")
    first, _ = preserve_stored_sections(
        fresh, _payload(_matched(), sha="sha-1"), stored_as_of="2026-07-02")

    second, kept = preserve_stored_sections(
        fresh, first, stored_as_of="2026-09-20")

    assert kept == 1
    assert second["sections"][0] == first["sections"][0]


def test_changed_bill_text_with_same_instruction_is_preserved():
    """A re-fetch that changed another part of the bill leaves this
    section's instruction, and so its diff, intact."""
    fresh = _payload(_missed(), sha="sha-2")
    stored = _payload(_matched(), sha="sha-1")

    _, kept = preserve_stored_sections(fresh, stored, stored_as_of="x")

    assert kept == 1


def test_missing_sha_falls_back_to_the_instructions():
    fresh = _payload(_missed(), sha=None)
    stored = _payload(_matched(), sha=None)

    _, kept = preserve_stored_sections(fresh, stored, stored_as_of="x")

    assert kept == 1


def test_changed_text_and_no_parsed_ops_keeps_the_text_only():
    """With nothing to compare, 'same instruction' cannot be shown, so
    the stored diff does not come back. The text still does."""
    fresh = _payload(_missed(unapplied_ops=[]), sha="sha-2")
    stored = _payload(_matched(applied_ops=[]), sha="sha-1")

    merged, kept = preserve_stored_sections(fresh, stored, stored_as_of="x")

    assert kept == 1
    _assert_text_only(merged["sections"][0], [])


def test_ops_with_empty_raw_need_an_unchanged_bill_text():
    """Ops that carry no `raw` cannot show two sections are the same one."""
    blank = {**OP, "raw": ""}
    stored = _payload(_matched(applied_ops=[dict(blank)]), sha="sha-1")

    whole, _ = preserve_stored_sections(
        _payload(_missed(unapplied_ops=[dict(blank)]), sha="sha-1"),
        stored, stored_as_of="x")
    text_only, _ = preserve_stored_sections(
        _payload(_missed(unapplied_ops=[dict(blank)]), sha="sha-2"),
        stored, stored_as_of="x")

    assert "corpus_diff_dropped" not in whole["sections"][0]
    assert text_only["sections"][0]["corpus_diff_dropped"] is True


def test_stored_match_without_text_is_not_preserved():
    for empty in (None, ""):
        fresh = _payload(_missed())
        stored = _payload(_matched(current_text=empty))

        merged, kept = preserve_stored_sections(fresh, stored, stored_as_of="x")

        assert kept == 0
        assert merged["sections"][0]["in_corpus"] is False


def test_section_without_a_citation_is_left_alone():
    fresh = _payload(_missed(citation=None))
    stored = _payload(_matched(citation=None), _matched())

    merged, kept = preserve_stored_sections(fresh, stored, stored_as_of="x")

    assert kept == 0
    assert merged == fresh


def test_corpus_fetch_time_dates_the_kept_text_exactly():
    """Not the payload's computed_at: a local cache hit can make the text
    older than the run that computed the payload."""
    stored = {**_payload(_matched(
        corpus_fetched_at="2026-07-02T13:58:48+00:00")),
        "computed_at": "2026-09-01T00:00:00+00:00"}

    for fresh in (_payload(_missed()),
                  _payload(_missed(unapplied_ops=[dict(NEW_OP)]))):
        merged, _ = preserve_stored_sections(
            fresh, stored, stored_as_of="2026-09-15T00:00:00+00:00")

        section = merged["sections"][0]
        assert section["corpus_text_as_of"] == "2026-07-02T13:58:48+00:00"
        assert section["corpus_text_as_of_exact"] is True
        assert section["corpus_fetched_at"] == "2026-07-02T13:58:48+00:00"


def test_an_op_that_now_parses_at_the_end_drops_a_legacy_diff():
    """Payloads from before `at_end` was parsed applied every op to the
    first occurrence. The applier now takes the last one for such an op,
    so the stored diff no longer answers it."""
    fresh = _payload(_missed(unapplied_ops=[{**OP, "at_end": True}]))
    stored = _payload(_matched())          # legacy: no at_end key at all

    merged, _ = preserve_stored_sections(fresh, stored, stored_as_of="x")

    assert merged["sections"][0]["corpus_diff_dropped"] is True


def test_at_end_is_compared_in_both_directions():
    stored_true = _payload(_matched(applied_ops=[{**OP, "at_end": True}]))
    stored_false = _payload(_matched(applied_ops=[{**OP, "at_end": False}]))
    fresh_false = _payload(_missed(unapplied_ops=[{**OP, "at_end": False}]))
    fresh_true = _payload(_missed(unapplied_ops=[{**OP, "at_end": True}]))

    def dropped(fresh, stored):
        merged, _ = preserve_stored_sections(fresh, stored, stored_as_of="x")
        return bool(merged["sections"][0].get("corpus_diff_dropped"))

    assert dropped(fresh_false, stored_true) is True
    assert dropped(fresh_true, stored_false) is True
    assert dropped(fresh_false, stored_false) is False
    assert dropped(fresh_true, stored_true) is False


def test_a_legacy_op_matches_one_that_does_not_parse_at_the_end():
    fresh = _payload(_missed(unapplied_ops=[{**OP, "at_end": False}]))

    merged, _ = preserve_stored_sections(
        fresh, _payload(_matched()), stored_as_of="x")

    assert "corpus_diff_dropped" not in merged["sections"][0]


def test_an_earlier_stale_date_beats_a_fetch_time_and_keeps_its_exactness():
    """A kept section's own date is the oldest thing known about its
    text. Nothing later may replace it, and an inexact one stays inexact."""
    for exact in (False, True):
        already_stale = _matched(
            corpus_stale=True, axiom_url=None,
            corpus_text_as_of="2026-07-02T13:58:48+00:00",
            corpus_text_as_of_exact=exact,
            corpus_fetched_at="2026-08-30T00:00:00+00:00")
        for fresh in (_payload(_missed()),
                      _payload(_missed(unapplied_ops=[dict(NEW_OP)]))):
            merged, _ = preserve_stored_sections(
                fresh, _payload(already_stale),
                stored_as_of="2026-09-20T00:00:00+00:00")

            section = merged["sections"][0]
            assert section["corpus_text_as_of"] == "2026-07-02T13:58:48+00:00"
            assert section["corpus_text_as_of_exact"] is exact


def test_without_a_fetch_time_the_row_stamp_is_only_a_bound():
    merged, _ = preserve_stored_sections(
        _payload(_missed()), _payload(_matched()),
        stored_as_of="2026-08-15T00:00:00+00:00")

    section = merged["sections"][0]
    assert section["corpus_text_as_of"] == "2026-08-15T00:00:00+00:00"
    assert section["corpus_text_as_of_exact"] is False


def test_repeated_citation_matches_by_position():
    first = _matched(current_text="first block")
    second = _matched(current_text="second block")
    fresh = _payload(_missed(), _missed())
    stored = _payload(first, second)

    merged, kept = preserve_stored_sections(fresh, stored, stored_as_of="x")

    assert kept == 2
    assert [s["current_text"] for s in merged["sections"]] == [
        "first block", "second block"]


def test_repeated_citation_with_different_counts_is_ambiguous():
    """A parser change that re-splits the blocks leaves no safe pairing."""
    fresh = _payload(_missed(), _missed())
    stored = _payload(_matched())

    _, kept = preserve_stored_sections(fresh, stored, stored_as_of="x")

    assert kept == 0


def test_only_the_missed_sections_are_replaced():
    ctc = _matched("26 USC 24(h)", citation_path="us/statute/26/24/h",
                   current_text="fresh CTC text")
    fresh = _payload(ctc, _missed())
    stored = _payload(
        _matched("26 USC 24(h)", current_text="old CTC text"), _matched())

    merged, kept = preserve_stored_sections(fresh, stored, stored_as_of="x")

    assert kept == 1
    assert merged["sections"][0]["current_text"] == "fresh CTC text"
    assert merged["sections"][1]["corpus_stale"] is True


def test_encoding_fields_come_from_the_fresh_run():
    """They derive from the rulespec index, not from corpus text."""
    encoding = {"repo": "rulespec-us", "kind": "statute", "citation": OSHA,
                "file_path": "statutes/29/655/b.yaml", "github_url": "u"}
    fresh = _payload(_missed(encoding=encoding, has_rulespec=True,
                             encoding_backlog=True))
    stored = _payload(_matched(encoding=None, has_rulespec=False,
                               encoding_backlog=False))

    merged, _ = preserve_stored_sections(fresh, stored, stored_as_of="x")

    assert merged["sections"][0]["encoding"] == encoding
    assert merged["sections"][0]["has_rulespec"] is True
    assert merged["sections"][0]["encoding_backlog"] is True


def test_original_as_of_date_survives_later_runs():
    already_stale = _matched(corpus_stale=True,
                             corpus_text_as_of="2026-07-02T13:58:48+00:00",
                             axiom_url=None)
    fresh, stored = _payload(_missed()), _payload(already_stale)

    merged, kept = preserve_stored_sections(
        fresh, stored, stored_as_of="2026-09-20T00:00:00+00:00")

    assert kept == 1
    assert (merged["sections"][0]["corpus_text_as_of"]
            == "2026-07-02T13:58:48+00:00")


def test_empty_inputs_pass_through():
    fresh = _payload(_missed())
    assert preserve_stored_sections(fresh, None) == (fresh, 0)
    assert preserve_stored_sections(None, _payload(_matched())) == (None, 0)
    assert preserve_stored_sections(fresh, {"sections": []}) == (fresh, 0)


def test_has_corpus_miss():
    assert has_corpus_miss(_payload(_matched(), _missed())) is True
    assert has_corpus_miss(_payload(_matched())) is False
    assert has_corpus_miss(None) is False
    assert has_corpus_miss({"sections": []}) is False


def test_touch_flags_see_a_preserved_section():
    missed = touch_flags([_missed()])
    merged, _ = preserve_stored_sections(
        _payload(_missed()), _payload(_matched()), stored_as_of="x")

    assert missed == (False, False, False)
    assert touch_flags(merged["sections"]) == (True, False, False)


# ------------------------------------------------------------- hydrate-diffs


def _make_db(tmp_path, diffs: dict, migrations=SCHEMA_MIGRATIONS) -> str:
    path = tmp_path / "bills.sqlite"
    conn = sqlite3.connect(path)
    for name in migrations:
        conn.executescript((MIGRATIONS / name).read_text())
    conn.execute(
        "INSERT OR IGNORE INTO jurisdictions (code, name, level, source_url)"
        " VALUES ('us', 'US', 'federal', 'https://example.gov')"
    )
    conn.execute(
        "INSERT INTO sessions (id, jurisdiction, name) VALUES ('s1', 'us', '119')"
    )
    conn.execute(
        """
        INSERT INTO bills (id, jurisdiction, session_id, chamber, number,
                           source_url, diffs)
        VALUES ('b1', 'us', 's1', 'lower', 'HR1', 'https://example.gov/hr1', ?)
        """,
        (json.dumps(diffs),),
    )
    conn.commit()
    conn.close()
    return str(path)


class _FakeClientCM:
    def __enter__(self):
        return object()

    def __exit__(self, *args):
        return False


def _patch_remote(monkeypatch, stored: dict[str, dict]) -> list:
    """Patch every remote lookup; returns the list of requested id sets."""
    requested: list = []
    monkeypatch.setattr(supabase_sync, "_client", lambda: _FakeClientCM())
    monkeypatch.setattr(
        supabase_sync, "_remote_session_ids",
        lambda client, rows: (
            {r["id"]: f"remote-{r['id']}" for r in rows},
            {f"remote-{r['id']}" for r in rows},
        ),
    )
    monkeypatch.setattr(
        supabase_sync, "_remote_bill_ids",
        lambda client, rows, known_remote_sessions: {
            r["id"]: f"remote-{r['id']}" for r in rows
        },
    )

    def fake_stored(client, remote_bill_ids):
        ids = sorted(remote_bill_ids)
        requested.append(ids)
        return {i: stored[i] for i in ids if i in stored}

    monkeypatch.setattr(supabase_sync, "_stored_diffs_by_bill", fake_stored)
    return requested


def _local_bill(db_path: str) -> sqlite3.Row:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM bills WHERE id = 'b1'").fetchone()
    finally:
        conn.close()


def test_hydrate_writes_preserved_section_and_flags(tmp_path, monkeypatch):
    db_path = _make_db(tmp_path, _payload(_missed()))
    _patch_remote(monkeypatch, {"remote-b1": {
        "id": "remote-b1", "diffs": _payload(_matched()),
        "last_scraped_at": "2026-07-02T13:58:48+00:00",
    }})

    counts = supabase_sync.hydrate_stored_sections(db_path)

    assert counts == {"candidates": 1, "bills_hydrated": 1,
                      "sections_preserved": 1, "sections_text_only": 0}
    bill = _local_bill(db_path)
    section = json.loads(bill["diffs"])["sections"][0]
    assert section["corpus_stale"] is True
    assert section["current_text"] == "within 30 days after publication"
    assert bill["touches_corpus"] == 1


def test_hydrate_counts_text_only_keeps_and_clears_the_diff(tmp_path, monkeypatch):
    db_path = _make_db(tmp_path, _payload(_missed(unapplied_ops=[dict(NEW_OP)])))
    _patch_remote(monkeypatch, {"remote-b1": {
        "id": "remote-b1", "diffs": _payload(_matched()),
        "last_scraped_at": "2026-07-02T13:58:48+00:00"}})

    counts = supabase_sync.hydrate_stored_sections(db_path)

    assert counts == {"candidates": 1, "bills_hydrated": 1,
                      "sections_preserved": 1, "sections_text_only": 1}
    bill = _local_bill(db_path)
    _assert_text_only(json.loads(bill["diffs"])["sections"][0], [NEW_OP])
    assert bill["touches_corpus"] == 1


def test_hydrate_historical_note_strike_is_text_only(tmp_path, monkeypatch):
    fresh, stored = _historical_note_strike(canonical=True)
    db_path = _make_db(tmp_path, _payload(fresh))
    _patch_remote(monkeypatch, {"remote-b1": {
        "id": "remote-b1", "diffs": _payload(stored),
        "last_scraped_at": "2026-07-02T13:58:48+00:00",
    }})

    counts = supabase_sync.hydrate_stored_sections(db_path)

    assert counts["sections_text_only"] == 1
    bill = _local_bill(db_path)
    section = json.loads(bill["diffs"])["sections"][0]
    assert section["applied_text"] == section["current_text"] == "(2) $600."
    assert section["applied_ops"] == []
    assert section["diff"] == []


def test_hydrate_closes_the_database_when_credentials_are_missing(
        tmp_path, monkeypatch):
    db_path = _make_db(tmp_path, _payload(_missed()))
    opened: list[sqlite3.Connection] = []
    real_local = supabase_sync._local

    def tracking_local(path):
        conn = real_local(path)
        opened.append(conn)
        return conn

    def no_credentials():
        raise RuntimeError("Set SUPABASE_URL and SUPABASE_SERVICE_KEY")

    monkeypatch.setattr(supabase_sync, "_local", tracking_local)
    monkeypatch.setattr(supabase_sync, "_client", no_credentials)

    with pytest.raises(RuntimeError, match="SUPABASE_URL"):
        supabase_sync.hydrate_stored_sections(db_path)

    with pytest.raises(sqlite3.ProgrammingError):
        opened[0].execute("SELECT 1")


def test_hydrate_skips_the_network_when_nothing_missed(tmp_path, monkeypatch):
    db_path = _make_db(tmp_path, _payload(_matched()))
    requested = _patch_remote(monkeypatch, {})

    counts = supabase_sync.hydrate_stored_sections(db_path)

    assert counts == {"candidates": 0, "bills_hydrated": 0,
                      "sections_preserved": 0, "sections_text_only": 0}
    assert requested == []


def test_hydrate_leaves_a_new_bill_alone(tmp_path, monkeypatch):
    """No remote row: the miss is all anyone knows about this section."""
    db_path = _make_db(tmp_path, _payload(_missed()))
    _patch_remote(monkeypatch, {})

    counts = supabase_sync.hydrate_stored_sections(db_path)

    assert counts["sections_preserved"] == 0
    section = json.loads(_local_bill(db_path)["diffs"])["sections"][0]
    assert section["in_corpus"] is False


def test_hydrate_tolerates_a_db_without_diffs(tmp_path, monkeypatch):
    path = tmp_path / "old.sqlite"
    conn = sqlite3.connect(path)
    conn.executescript((MIGRATIONS / "001_init.sql").read_text())
    conn.close()
    _patch_remote(monkeypatch, {})

    assert supabase_sync.hydrate_stored_sections(str(path)) == {
        "candidates": 0, "bills_hydrated": 0, "sections_preserved": 0,
        "sections_text_only": 0}


# ------------------------------------------------------ sync-supabase backstop


def test_sync_backstop_restores_section_and_flags(monkeypatch):
    monkeypatch.setattr(
        supabase_sync, "_stored_diffs_by_bill",
        lambda client, ids: {"remote-b1": {
            "id": "remote-b1", "diffs": _payload(_matched()),
            "last_scraped_at": "2026-07-02T13:58:48+00:00"}},
    )
    rows = [{"id": "remote-b1",
             "diffs": _payload(_missed(encoding_backlog=True)),
             "touches_corpus": False, "touches_rulespec": False,
             "needs_new_encoding": False}]

    kept = supabase_sync._preserve_into_rows(object(), rows)

    assert kept == 1
    assert rows[0]["diffs"]["sections"][0]["corpus_stale"] is True
    assert rows[0]["touches_corpus"] is True
    assert rows[0]["needs_new_encoding"] is True


def test_sync_backstop_historical_note_strike_is_text_only(monkeypatch):
    fresh, stored = _historical_note_strike()
    monkeypatch.setattr(
        supabase_sync, "_stored_diffs_by_bill",
        lambda client, ids: {"remote-b1": {
            "id": "remote-b1", "diffs": _payload(stored),
            "last_scraped_at": "2026-07-02T13:58:48+00:00"}},
    )
    rows = [{"id": "remote-b1", "diffs": _payload(fresh)}]

    kept = supabase_sync._preserve_into_rows(object(), rows)

    assert kept == 1
    section = rows[0]["diffs"]["sections"][0]
    assert section["corpus_diff_dropped"]
    assert section["applied_text"] == section["current_text"] == "(2) $600."
    assert section["applied_ops"] == []
    assert section["diff"] == []


@given(scope=st.sampled_from(["missing", "sliced", "sibling", "exact"]))
def test_sync_local_historical_note_delta(scope):
    _, stored = _historical_note_strike(canonical=True)
    op = stored["applied_ops"][0]
    if scope == "exact":
        stored["current_text"] = "(1) $600."
        stored["applied_text"] = "(1) ."
        stored["diff"] = [{"kind": "remove", "text": "(1) $600."},
                          {"kind": "add", "text": "(1) ."}]
        op.update(scope_source="corpus", scope_path="us/statute/26/32/note/1")
    elif scope != "missing":
        op.update(
            scope_source="sliced" if scope == "sliced" else "corpus",
            scope_path="us/statute/26/32/note/2",
        )
    rows = [{"id": "remote-b1", "diffs": _payload(stored)}]

    assert supabase_sync._preserve_into_rows(object(), rows) == 0

    section = rows[0]["diffs"]["sections"][0]
    assert section["current_text"] == stored["current_text"]
    assert section["corpus_diff_dropped"]
    assert section["applied_text"] == section["current_text"]
    assert section["applied_ops"] == section["diff"] == []
    assert section["unapplied_ops"][0]["note"] == NOTE_EDIT_REVIEW_REASON
    assert section["parse_warnings"][-1] == NOTE_EDIT_REVIEW_REASON


def test_sync_backstop_fails_when_the_stored_rows_cannot_be_read(monkeypatch):
    """A run that cannot read the stored sections must not replace them."""
    def unreadable(client, ids):
        raise RuntimeError("Supabase read from bills failed (500)")

    monkeypatch.setattr(supabase_sync, "_stored_diffs_by_bill", unreadable)
    rows = [{"id": "remote-b1", "diffs": _payload(_missed())}]

    with pytest.raises(RuntimeError, match="failed"):
        supabase_sync._preserve_into_rows(object(), rows)


def test_sync_backstop_does_not_add_flag_columns_it_was_not_given(monkeypatch):
    """A pre-057 local DB syncs without touch flags; keep it that way."""
    monkeypatch.setattr(
        supabase_sync, "_stored_diffs_by_bill",
        lambda client, ids: {"remote-b1": {
            "id": "remote-b1", "diffs": _payload(_matched()),
            "last_scraped_at": None}},
    )
    rows = [{"id": "remote-b1", "diffs": _payload(_missed())}]

    supabase_sync._preserve_into_rows(object(), rows)

    assert set(rows[0]) == {"id", "diffs"}


def test_sync_backstop_is_a_noop_after_hydration(monkeypatch):
    def fail(client, ids):
        raise AssertionError("no remote read expected")

    monkeypatch.setattr(supabase_sync, "_stored_diffs_by_bill", fail)
    rows = [{"id": "remote-b1", "diffs": _payload(_matched())},
            {"id": "remote-b2", "diffs": None}]

    assert supabase_sync._preserve_into_rows(object(), rows) == 0


def test_stored_diffs_fetch_is_chunked_and_skips_null_diffs(monkeypatch):
    calls: list[dict] = []

    def fake_select_all(client, table, params):
        calls.append(params)
        ids = params["id"][4:-1].split(",")
        return [{"id": i, "diffs": None if i == "b00" else {"sections": []},
                 "last_scraped_at": "t"} for i in ids]

    monkeypatch.setattr(supabase_sync, "_select_all", fake_select_all)
    ids = [f"b{n:02d}" for n in range(45)]

    stored = supabase_sync._stored_diffs_by_bill(object(), ids + ids[:3] + [""])

    assert len(calls) == 3                      # 45 unique ids, 20 per request
    assert all(c["select"] == "id,diffs,last_scraped_at" for c in calls)
    assert "b00" not in stored and len(stored) == 44



# ------------------------------------------- reconciliation of kept sections


REDESIGNATE = {"kind": "redesignate", "target": OSHA, "needle": "", "scope_path": None,
               "payload": "", "anchor": "", "redesignate_to": "(b)",
               "raw": "by redesignating paragraph (1) as subsection (b)"}


def test_text_only_section_does_not_keep_a_verdict_for_a_changed_instruction():
    """On a plain miss the before/after text is lost, so the verdict
    fingerprint moves and the section is analysed again. Text-only keeps
    that text, so the fingerprint has to see the op fields itself: here
    only `redesignate_to` and `raw` change."""
    from axiom_bills._common.reconcile_llm import section_fingerprint

    stored_section = _matched(
        applied_ops=[], diff=[], applied_text="within 30 days after publication",
        unapplied_ops=[{**REDESIGNATE, "note": "redesignate not applied"}])
    changed = {**REDESIGNATE, "redesignate_to": "(c)",
               "raw": "by redesignating paragraph (1) as subsection (c)"}
    fresh = _payload(_missed(unapplied_ops=[changed]))

    merged, _ = preserve_stored_sections(
        fresh, _payload(stored_section), stored_as_of="x")
    kept = merged["sections"][0]

    assert kept["corpus_diff_dropped"] is True
    assert kept["current_text"] == stored_section["current_text"]
    assert section_fingerprint(kept) != section_fingerprint(stored_section)

    third = {**changed, "raw": "by redesignating paragraph (1) as (c)"}
    again, _ = preserve_stored_sections(
        _payload(_missed(unapplied_ops=[third])), merged, stored_as_of="x")
    assert section_fingerprint(again["sections"][0]) != section_fingerprint(kept)


def test_merged_candidate_sees_a_text_only_section_behind_a_whole_one():
    """Two bill sections amend one citation and merge into one verdict
    candidate, built from the first. The first comes back whole, the
    second text-only with a changed instruction: the candidate's
    fingerprint has to move all the same."""
    from axiom_bills._common.reconcile_llm import (
        candidate_sections, section_fingerprint)

    encoding = {"repo": "rulespec-us", "kind": "statute", "citation": OSHA,
                "file_path": "statutes/29/655/b.yaml", "github_url": "u"}
    first = _matched(encoding=encoding, has_rulespec=True)
    second = _matched(
        encoding=encoding, has_rulespec=True, applied_ops=[], diff=[],
        applied_text="within 30 days after publication",
        unapplied_ops=[dict(REDESIGNATE)])
    stored = _payload(first, second)
    changed = {**REDESIGNATE, "redesignate_to": "(c)",
               "raw": "by redesignating paragraph (1) as subsection (c)"}
    fresh = _payload(
        _missed(encoding=encoding, has_rulespec=True),
        _missed(encoding=encoding, has_rulespec=True,
                unapplied_ops=[changed]))

    merged, kept = preserve_stored_sections(fresh, stored, stored_as_of="x")

    assert kept == 2
    assert "corpus_diff_dropped" not in merged["sections"][0]
    assert merged["sections"][1]["corpus_diff_dropped"] is True
    (before,), (after,) = candidate_sections(stored), candidate_sections(merged)
    assert section_fingerprint(after) != section_fingerprint(before)


def test_every_section_hashes_the_full_op_identity():
    """Even a matched section: the rule is unconditional, because a
    section the corpus never served applies nothing, so its op fields
    (and the heading the prompt reads) are all that can move."""
    from axiom_bills._common.reconcile_llm import section_fingerprint

    plain = _matched()
    for changed in ({"anchor": "a"}, {"at_end": True}, {"raw": "different"},
                    {"redesignate_to": "(c)"}, {"note": "needle not found"}):
        other = _matched(applied_ops=[{**OP, **changed}])
        assert section_fingerprint(plain) != section_fingerprint(other), changed
    assert section_fingerprint(plain) != section_fingerprint(
        _matched(heading="Other heading"))

    merged, _ = preserve_stored_sections(
        _payload(_missed()), _payload(plain), stored_as_of="x")
    assert section_fingerprint(merged["sections"][0]) == section_fingerprint(plain)


def test_reconciliation_prompt_renders_the_text_only_note():
    from axiom_bills._common.reconcile_llm import _ops_block

    merged, _ = preserve_stored_sections(
        _payload(_missed(unapplied_ops=[dict(NEW_OP)])),
        _payload(_matched()), stored_as_of="x")

    assert _ops_block(merged["sections"][0]) == (
        "[could not be auto-applied: the corpus did not serve this section "
        "at this refresh] " + NEW_OP["raw"])

