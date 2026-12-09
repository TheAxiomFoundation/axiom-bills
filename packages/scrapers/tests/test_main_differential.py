"""Whole-bill differential from main's parsing through each output reader.

The invariant this branch keeps for codified behaviour:

* Every bill retains main's ordered blocks and instructions. Gates can
  mark instructions for review and suppress automatic output.
* A bill outside the gates produces main's section payloads and v2
  fingerprints. Its downstream readers receive the same bill inputs.

Main is loaded from the reviewed commit into an isolated package (see
main_reference.py). Generated bills mix bare, prefixed and whole-act
headers, headers within main's 80- and 300-character suppression
windows, "Sec." citations, en dashes, three-letter labels, chains,
"such title" and "such Code", context titles, numbered items and
parentheses inside quoted bodies.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import date
from types import SimpleNamespace

import pytest
import yaml
from axiom_bills._common import (
    amendment_blocks,
    corpus_client,
    diff_precompute,
    encode_queue,
    reconcile_llm,
    reencoder,
    section_preservation,
    supabase_sync,
    variants,
    variants_llm,
)
from axiom_bills._common.citation_scope import is_session_law_note
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from .main_reference import (
    MIGRATIONS,
    add_bill_text,
    add_encoding,
    compute_payload,
    load_main_common,
    schema_db,
    unload,
)

HERE = SimpleNamespace(
    amendment_blocks=amendment_blocks,
    corpus_client=corpus_client,
    diff_precompute=diff_precompute,
    encode_queue=encode_queue,
    reconcile_llm=reconcile_llm,
    reencoder=reencoder,
    section_preservation=section_preservation,
    supabase_sync=supabase_sync,
    variants=variants,
    variants_llm=variants_llm,
)

IRC_CONTEXT = (
    "SEC. 1. AMENDMENT OF 1986 CODE.\n"
    "Except as otherwise expressly provided, whenever in this Act an amendment is "
    "expressed in terms of an amendment to a section, the reference shall be "
    "considered to be made to a section of the Internal Revenue Code of 1986.\n"
)
PREAMBLES = (
    "",
    IRC_CONTEXT,
    "SEC. 1. SHORT TITLE.\nThis Act may be cited as the Example Act.\n",
)
SEPARATORS = (
    "\n",
    "\nSEC. {k}. AMENDMENTS.\n",
    "\n(b) Conforming amendment.--\n",
    "\nThe following applies.\n",
    "\nAmendment of title 42, United States Code.\n",
)
SECTIONS = ("24", "32", "36B", "1395x", "300hh-14", "1396u\u20131")
USC_PARENTHETICALS = (" (as amended)", " (IV 2A)")
LABELS = (
    "",
    "(a)",
    "(b)(1)",
    "(aaa)",
    "(bbb)(2)",
    "(A)",
    "(2A)",
    "(earned income credit)",
    *USC_PARENTHETICALS,
)
# Subdivision-shaped parentheticals main cannot attach to the section.
MALFORMED = (" (a b)", " (IV 2A)", "(b-1 aa)", " ()", " (unfinished")
TITLES = ("26", "42", "7")

CODE_HEADERS = {
    "irc": "Section {s}{l} of the Internal Revenue Code of 1986",
    "title": "Section {s}{l} of title {t}, United States Code,",
    "paren": "Section 5 of the Example Act ({t} U.S.C. {s}{l})",
    "paren-sec": "Section 5 of the Example Act ({t} U.S.C. Sec. {s}{l})",
    "prefixed-irc": "Subsection (b) of section {s} of the Internal Revenue Code of 1986",
    "prefixed-title": "Paragraph (1) of subsection (b) of section {s} of title {t}, United States Code,",
    "caption": "Section {s} (relating to the special credit) of the Internal Revenue Code of 1986",
    "such-title": "Section {s}{l} of such title",
    "such-code": "Section {s}{l} of such Code",
    "context": "Section {s}{l}",
    "whole-act": "The Example Act ({t} U.S.C. 1 et seq.)",
}
NOTE_HEADERS = {
    "note": "Section 101 of the Example Act ({t} U.S.C. {s} note)",
    "note-prefixed": "Subsection (a) of section 101 of the Example Act ({t} U.S.C. {s} note)",
    "note-of-title": "Section {s} note of title {t}, United States Code,",
    "note-stat": "Section 101 of Public Law 110-1 (123 Stat. 45; {t} U.S.C. {s} note)",
    "note-under": (
        "Section 101 of Public Law 110-1 (set out as a note under section {s} of "
        "title {t}, United States Code)"
    ),
    "note-nested": (
        "Section 101 of Public Law 110-1 (as amended by section 5 of Public Law "
        "111-2 ({t} U.S.C. {s} note))"
    ),
    "note-as-amended": (
        "Section {s}(a) of the Internal Revenue Code of 1986, as amended by section "
        "101 of the Example Act (26 U.S.C. {s} note),"
    ),
    "note-coordinated": "Section 101 of the Example Act ({t} U.S.C. 40, and {t} U.S.C. {s} note)",
    "note-incidental": "Section 5 of the Example Act ({t} U.S.C. {s}; see also ({t} U.S.C. 321 note))",
}
VERBS = (
    'is amended by striking "{n}" and inserting "{p}".',
    "is amended by striking ``{n}'' and inserting ``{p}''.",
    "is amended by adding at the end the following: ``(z) New text (1) here.''.",
    (
        'is amended--\n    (1) in subsection (a), by striking "{n}" and inserting "{p}"; and\n'
        "    (2) by adding at the end the following:\n``(c) New rule.''."
    ),
    "is amended to read as follows: ``(a) Revised text.''.",
    'is amended by striking "(other than {n}" and inserting "(except {p}".',
    "is amended by striking subsection (c).",
)
WHOLE_ACT_BODY = (
    "is amended by adding at the end the following new section:\n``SEC. 9. NEW RULE.''."
)


@st.composite
def bills(draw, *, notes: bool, malformed: bool = False):
    """A bill text plus the corpus and encodings it touches."""
    families = list(CODE_HEADERS)
    if notes:
        families += list(NOTE_HEADERS) * 2
    count = draw(st.integers(1, 5))
    text = draw(st.sampled_from(PREAMBLES))
    sections: set[tuple[str, str]] = set()
    needles = []
    for i in range(count):
        family = draw(st.sampled_from(families))
        title = (
            "26"
            if family in ("irc", "prefixed-irc", "caption", "note-as-amended")
            else draw(st.sampled_from(TITLES))
        )
        section = draw(st.sampled_from(SECTIONS))
        labels = (
            LABELS if family.startswith("paren") else LABELS[: -len(USC_PARENTHETICALS)]
        )
        label = draw(st.sampled_from(labels + MALFORMED if malformed else labels))
        needle, payload = f"${100 + i}", f"${500 + i}"
        needles.append(needle)
        template = CODE_HEADERS.get(family) or NOTE_HEADERS[family]
        header = template.format(s=section, l=label, t=title)
        verb = WHOLE_ACT_BODY if family == "whole-act" else draw(st.sampled_from(VERBS))
        if i:
            text += draw(st.sampled_from(SEPARATORS)).format(k=i + 1) * draw(
                st.integers(0, 2)
            )
            text += " " if draw(st.booleans()) else "\n"
        text += f"{header} {verb.format(n=needle, p=payload)}"
        sections.add((title, section.split("\u2013")[0]))
        sections.add(("26", section.split("\u2013")[0]))
    rows = draw(st.lists(st.sampled_from(("a", "b", "b/1")), unique=True, max_size=3))
    encoded = draw(st.lists(st.sampled_from(sorted(sections)), unique=True, max_size=3))
    note_encoded = (
        draw(st.lists(st.sampled_from(sorted(sections)), unique=True, max_size=1))
        if notes
        else []
    )
    return SimpleNamespace(
        text=text + "\n",
        sections=sorted(sections),
        rows=rows,
        encoded=encoded,
        note_encoded=note_encoded,
        needles=needles,
    )


def _corpus(bill) -> dict[str, str]:
    """Synthetic corpus: each section names every needle once, in subsection (a)."""
    amounts = " ".join(
        f"Amount {i} is {needle}." for i, needle in enumerate(bill.needles)
    )
    sub_a = f"(a) In general.--{amounts}"
    sub_b1 = "(1) In general.--The limit is fixed."
    sub_b = f"(b) Limitation.--\n{sub_b1}"
    bodies = {}
    for title, section in bill.sections:
        root = f"us/statute/{title}/{section}"
        bodies[root] = f"{sub_a}\n\n{sub_b}\n\n(c) Other rule.--Reserved."
        bodies[f"{root}/note"] = f"Transition rule. {amounts} Reserved."
        for row in bill.rows:
            bodies[f"{root}/{row}"] = {"a": sub_a, "b": sub_b, "b/1": sub_b1}[row]
    return bodies


@pytest.fixture(scope="module")
def main(tmp_path_factory):
    namespace = load_main_common(tmp_path_factory.mktemp("main-package"))
    if namespace is None:
        pytest.skip("requires the reviewed main commit locally")
    yield namespace
    unload(namespace)


@pytest.fixture(scope="module")
def template():
    db = schema_db()
    for migration in (
        "057_bill_touch_flags.sql",
        "058_needs_new_encoding.sql",
        "060_bill_reconciliations.sql",
    ):
        db.executescript((MIGRATIONS / migration).read_text())
    yield db
    db.close()


@pytest.fixture(scope="module")
def counts():
    tally = Counter()
    yield tally
    for family in sorted({family for family, _ in tally}):
        print(
            f"\nMain differential ({family}): "
            + str(
                {
                    metric: tally[family, metric]
                    for group, metric in sorted(tally)
                    if group == family
                }
            )
        )


def _encoding_inputs(bill):
    for title, section in bill.encoded:
        yield (
            f"{title} USC {section}",
            f"statutes/{title}/{section}.yaml",
            f"{title} USC {section}(a)",
        )
    for title, section, label in getattr(bill, "nested_encoded", []):
        citation = f"{title} USC {section}({label})"
        yield citation, f"statutes/{title}/{section}/{label}.yaml", citation
    for title, section in getattr(bill, "note_encoded", []):
        citation = f"{title} USC {section} note"
        yield citation, f"statutes/{title}/{section}/note.yaml", citation


def _database(bill, template):
    db = sqlite3.connect(":memory:")
    template.backup(db)
    db.row_factory = sqlite3.Row
    add_bill_text(db, bill.text)
    for index, (citation, file_path, source) in enumerate(_encoding_inputs(bill)):
        add_encoding(db, index, citation, file_path)
        db.execute(
            "UPDATE encoded_rules SET rule_source=? WHERE id=?", (source, f"r{index}")
        )
    return db


def _variant_rows(db):
    return {
        row["file_path"]: dict(row) for row in db.execute("SELECT * FROM rule_variants")
    }


def _published(side, db, payload, rows, monkeypatch):
    """Reach the same write-boundary helpers as sync with no remote history."""
    monkeypatch.setattr(side.supabase_sync, "_stored_diffs_by_bill", lambda *_: {})
    touches_corpus, touches_rulespec, needs_new = side.section_preservation.touch_flags(
        payload["sections"]
    )
    bill_row = {
        "id": "b1",
        "diffs": payload,
        "touches_corpus": touches_corpus,
        "touches_rulespec": touches_rulespec,
        "needs_new_encoding": needs_new,
    }
    published_rows = {path: dict(row) for path, row in rows.items()}
    if side is HERE:
        side.supabase_sync._preserve_into_rows(
            None,
            [bill_row],
            bill_text_for_row=lambda row, sha: (
                side.section_preservation.bill_text_at_sha(db, row["id"], sha)
            ),
        )
        checked = bill_row["diffs"]
        side.supabase_sync._publish_checked_diffs(bill_row)
        citations = dict(db.execute("SELECT id, citation FROM axiom_encodings"))
        for path, row in list(published_rows.items()):
            if (
                side.supabase_sync._gate_variant_publication(
                    row, checked, citations[row["encoding_id"]]
                )
                is False
            ):
                del published_rows[path]
    else:
        side.supabase_sync._preserve_into_rows(None, [bill_row])
    return bill_row, published_rows


def _proposal_inputs(side, db, rows, monkeypatch):
    """Capture actual proposer inputs at the SDK boundary, keyed by file."""
    by_baseline = {row["baseline_yaml"]: path for path, row in rows.items()}
    calls = []

    def capture(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(side.variants_llm, "propose_via_anthropic", capture)
    monkeypatch.setattr(
        side.variants_llm, "print", lambda *_, **__: None, raising=False
    )
    side.variants_llm.propose_for_bill(db, "b1", dry_run=True)
    by_path = {by_baseline[call["baseline_yaml"]]: call for call in calls}
    assert len(by_path) == len(calls)
    return by_path


def _reconcile_inputs(side, db, monkeypatch):
    """Capture both analyst prompts, including the indexed evidence JSON."""
    calls = []

    def capture(*_, **kwargs):
        kwargs.setdefault("review_only", False)
        calls.append(kwargs)
        return {}  # any non-None verdict enables the second analyst

    monkeypatch.setattr(side.reconcile_llm, "_run_analyst", capture)
    monkeypatch.setattr(
        side.reconcile_llm, "print", lambda *_, **__: None, raising=False
    )
    side.reconcile_llm.reconcile_for_bill(db, "b1", get_client=lambda: None)
    sections = [
        row[0]
        for row in db.execute(
            "SELECT section_citation FROM bill_reconciliations ORDER BY rowid"
        )
    ]
    return dict(zip(sections, zip(calls[::2], calls[1::2], strict=True), strict=True))


def _queue_inputs(side, db, flags):
    db.execute(
        "UPDATE bills SET current_status='enacted', touches_rulespec=?, needs_new_encoding=? WHERE id='b1'",
        (flags["touches_rulespec"], flags["needs_new_encoding"]),
    )
    queue = side.encode_queue
    candidates = set(
        queue._candidates_needs_new_encoding(db, None)
        + queue._candidates_enacted_touches(db, None)
    )
    # Exercise a historically stamped row as well as the fresh recompute.
    db.execute("SAVEPOINT historical_variant")
    db.execute(
        "UPDATE rule_variants SET note=?",
        (side.variants.SUPERSEDED_MARKER + " synthetic earlier draft",),
    )
    candidates.update(queue._candidates_stale_variants(db, None))
    db.execute("ROLLBACK TO historical_variant")
    db.execute("RELEASE historical_variant")
    return candidates


def _run(side, db, bill, monkeypatch):
    """Parse one bill and exercise each reader with the same indexed inputs."""
    blocks = side.amendment_blocks.parse_bill_amendments(bill.text)
    payload = compute_payload(side, db, _corpus(bill), monkeypatch)
    side.variants.compute_for_bill(db, "b1")
    rows = _variant_rows(db)
    published, published_rows = _published(side, db, payload, rows, monkeypatch)
    return SimpleNamespace(
        blocks=blocks,
        payload=payload,
        rows=rows,
        published=published,
        published_rows=published_rows,
        proposals=_proposal_inputs(side, db, rows, monkeypatch),
        reconciliations=_reconcile_inputs(side, db, monkeypatch),
        queue=_queue_inputs(
            side,
            db,
            {
                "touches_rulespec": side.section_preservation.touch_flags(
                    payload["sections"]
                )[1],
                "needs_new_encoding": side.section_preservation.touch_flags(
                    payload["sections"]
                )[2],
            },
        ),
    )


def _block(block):
    return (
        block.target,
        [
            (
                op.kind,
                op.target,
                op.needle,
                op.payload,
                op.anchor,
                op.redesignate_to,
                op.at_end,
                op.raw,
            )
            for op in block.operations
        ],
        block.raw,
    )


def _ops(section):
    return section["applied_ops"] + section["unapplied_ops"]


def _instruction(op):
    return tuple(
        op.get(key)
        for key in (
            "target",
            "kind",
            "needle",
            "payload",
            "anchor",
            "redesignate_to",
            "at_end",
            "raw",
        )
    )


def _instructions(section):
    return Counter(_instruction(op) for op in _ops(section))


def _applied(payload):
    return [
        (section["citation"], op["target"], op["kind"], op["needle"], op["payload"])
        for section in payload["sections"]
        for op in section["applied_ops"]
    ]


def _is_subsequence(short, long):
    remaining = iter(long)
    return all(item in remaining for item in short)


def _write_baselines(root, bill):
    for _, file_path, source in _encoding_inputs(bill):
        path = root / file_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"# Synthetic baseline for {file_path}\n"
            "format: rulespec/v1\n"
            "rules:\n  - name: amount\n    kind: parameter\n"
            f"    source: {source}\n    versions:\n      - formula: 100\n"
        )


def _patches(rows, *, automatic=False):
    return {
        (path, row["patched_yaml"])
        for path, row in rows.items()
        if row["patched_yaml"] is not None
        and (not automatic or row["proposed_by"] == "auto")
    }


def _fingerprints(rows):
    return {path: row["source_ops_fingerprint"] for path, row in rows.items()}


def _variant_outputs(rows):
    return {
        path: tuple(
            row[field] for field in ("tier", "proposed_by", "patched_yaml", "note")
        )
        for path, row in rows.items()
    }


def _summary_inputs(bill):
    """Rows eligible for the two bill_list_summary lateral aggregations."""
    sections = bill["diffs"]["sections"]
    encodings = {
        tuple(sorted(section["encoding"].items()))
        for section in sections
        if section["encoding"]
        and _ops(section)
        and (
            "scope_checked" not in bill["diffs"]
            or (
                bill["diffs"]["scope_checked"] is True
                and not section.get("scope_review")
            )
        )
    }
    corpus = {
        (
            section["citation"],
            section["citation_path"],
            section.get("heading"),
            section.get("axiom_url"),
        )
        for section in sections
        if section["in_corpus"] and section["citation_path"] and _ops(section)
    }
    return encodings, corpus


def _tabs(sections):
    """Project the publication inputs used by the web tab predicates."""
    candidates = {
        index
        for index, section in enumerate(sections)
        if section["in_corpus"]
        or section["encoding"]
        or section.get("rulespec_withheld")
    }
    touched = {
        index
        for index in candidates
        if _ops(sections[index])
        or sections[index]["encoding"]
        or sections[index].get("rulespec_withheld")
    }
    return candidates, touched or candidates


def _assert_reconciliation_inputs(head, old):
    assert head.keys() <= old.keys()
    for citation, (bill_prompt, model_prompt) in head.items():
        main_bill_prompt, main_model_prompt = old[citation]
        assert bill_prompt == main_bill_prompt
        assert not model_prompt["review_only"]
        assert {**model_prompt, "user": None} == {**main_model_prompt, "user": None}
        prefix, model = model_prompt["user"].split("<encoded-model", 1)
        main_prefix, main_model = main_model_prompt["user"].split("<encoded-model", 1)
        assert prefix == main_prefix
        # Lookup may withhold a file's bill_variant evidence. The rest of
        # the indexed evidence and the prompt's scope stay main's.
        header, model = model.split(">\n", 1)
        main_header, main_model = main_model.split(">\n", 1)
        assert header == main_header
        data, footer = model.split("\n</encoded-model>", 1)
        main_data, main_footer = main_model.split("\n</encoded-model>", 1)
        assert footer == main_footer
        evidence = json.loads(data)
        main_evidence = json.loads(main_data)
        variant = evidence.pop("bill_variant", None)
        main_variant = main_evidence.pop("bill_variant", None)
        assert evidence == main_evidence
        if variant is not None and variant["patched_yaml"] is not None:
            assert variant == main_variant


def _redraft(db, payload, old_rows, monkeypatch):
    """Seed main-era LLM drafts and recompute against the same bill text."""
    db.execute("DELETE FROM rule_variants")
    for old in old_rows.values():
        draft = {
            **old,
            "proposed_by": "llm",
            "patched_yaml": "rules: []\n",
            "proposed_model": "synthetic-model",
        }
        columns = ", ".join(draft)
        values = ", ".join(f":{column}" for column in draft)
        db.execute(f"INSERT INTO rule_variants ({columns}) VALUES ({values})", draft)
    _, published_drafts = _published(HERE, db, payload, _variant_rows(db), monkeypatch)
    variants.compute_for_bill(db, "b1")
    return _variant_rows(db), published_drafts


def _compare_outputs(main, bill, template, counts, root, family):
    _write_baselines(root, bill)
    with (
        closing(_database(bill, template)) as db,
        pytest.MonkeyPatch.context() as patch,
    ):
        patch.setenv("RULESPEC_US_ROOT", str(root))
        old = _run(main, db, bill, patch)
    with (
        closing(_database(bill, template)) as db,
        pytest.MonkeyPatch.context() as patch,
    ):
        patch.setenv("RULESPEC_US_ROOT", str(root))
        head = _run(HERE, db, bill, patch)
        drafted, published_drafts = _redraft(db, head.payload, old.rows, patch)

    assert [_block(block) for block in head.blocks] == [
        _block(block) for block in old.blocks
    ]
    old_sections, sections = old.payload["sections"], head.payload["sections"]
    published = head.published["diffs"]["sections"]
    reviewed_files = set()
    reviewed_citations = set()
    for block, old_block, before, after, shown in zip(
        head.blocks, old.blocks, old_sections, sections, published, strict=True
    ):
        assert before["citation"] == after["citation"] == shown["citation"]
        assert _is_subsequence(old_block.parse_warnings, block.parse_warnings)
        assert _instructions(before) == _instructions(after) == _instructions(shown)
        if reason := after.get("scope_review"):
            assert not after["applied_ops"] and not after["diff"]
            assert not shown["applied_ops"] and not shown["diff"]
            expected_order = [_instruction(vars(op)) for op in block.operations]
            for section in (after, shown):
                assert [
                    _instruction(op) for op in section["unapplied_ops"]
                ] == expected_order
                assert all(
                    op.get("scope_review") == op.get("note") == reason
                    for op in section["unapplied_ops"]
                )
            counts[family, "marked instructions"] += len(after["unapplied_ops"])
            for citation, file_path, _ in _encoding_inputs(bill):
                if any(
                    main.diff_precompute.op_affects_encoding(
                        citation, op["target"], op["kind"]
                    )
                    for op in _ops(before)
                ):
                    reviewed_files.add(file_path)
                    reviewed_citations.add(citation)
        else:
            for status in ("applied_ops", "unapplied_ops"):
                expected_order = [_instruction(op) for op in before[status]]
                assert [_instruction(op) for op in after[status]] == expected_order
                assert [_instruction(op) for op in shown[status]] == expected_order
    assert set(getattr(bill, "review_files", ())) <= reviewed_files
    assert _is_subsequence(_applied(head.payload), _applied(old.payload))

    clean = not amendment_blocks._NOTE_PHRASE_RE.search(bill.text) and not any(
        section.get("scope_review") for section in sections
    )
    if family == "no-note":
        assert clean
    if clean:
        assert head.payload == old.payload
        assert _fingerprints(head.rows) == _fingerprints(old.rows)
        assert _variant_outputs(head.rows) == _variant_outputs(old.rows)
        counts[family, "equal payload/fingerprint bills"] += 1
    assert _patches(head.rows, automatic=True) <= _patches(old.rows, automatic=True)
    assert all(
        row["tier"] in {"list", "structural"}
        and row["proposed_by"] is None
        and row["patched_yaml"] is None
        and row["note"]
        for path, row in head.rows.items()
        if path in reviewed_files
    )
    assert old.rows.keys() <= head.rows.keys(), (
        "main's files must remain represented in local variants"
    )
    assert all(
        is_session_law_note(citation)
        for citation, path, _ in _encoding_inputs(bill)
        if path in head.rows.keys() - old.rows.keys()
    )
    assert old.rows.keys() <= drafted.keys()
    assert all(
        variants.SUPERSEDED_MARKER not in (row["note"] or "")
        for row in drafted.values()
    )
    assert all(
        drafted[path]["patched_yaml"] is None and drafted[path]["proposed_by"] is None
        for path in old.rows.keys() & reviewed_files
    )
    assert not {path for path, _ in _patches(published_drafts)} & reviewed_files
    if clean:
        assert all(drafted[path]["proposed_by"] == "llm" for path in old.rows)

    assert head.published["diffs"]["scope_checked"] is True
    assert head.published_rows.keys() <= old.published_rows.keys()
    assert _patches(head.published_rows) <= _patches(old.published_rows)
    assert not {path for path, _ in _patches(head.published_rows)} & reviewed_files
    assert all(
        head.published[field] <= old.published[field]
        for field in (
            "touches_rulespec",
            "touches_corpus",
            "needs_new_encoding",
        )
    )
    for actual, reference in zip(
        _summary_inputs(head.published), _summary_inputs(old.published), strict=True
    ):
        assert actual <= reference
    old_tabs, old_visible = _tabs(old_sections)
    tabs, visible = _tabs(published)
    assert tabs <= old_tabs
    assert visible <= old_visible
    assert all(index in tabs or not _ops(old_sections[index]) for index in old_tabs)

    assert head.proposals.keys() <= old.proposals.keys()
    assert all(prompt == old.proposals[path] for path, prompt in head.proposals.items())
    assert not head.proposals.keys() & reviewed_files
    _assert_reconciliation_inputs(head.reconciliations, old.reconciliations)
    assert all(
        (section.get("encoding") or {}).get("file_path") not in reviewed_files
        for section in old_sections
        if section["citation"] in head.reconciliations
    )
    assert head.queue <= old.queue
    assert not {citation for _, citation, _ in head.queue} & reviewed_citations
    if clean:
        assert head.proposals == old.proposals
        assert head.reconciliations.keys() == old.reconciliations.keys()
        assert head.queue == old.queue

    counts.update(
        {
            (family, key): value
            for key, value in {
                "bills": 1,
                "blocks": len(head.blocks),
                "instructions retained": sum(
                    len(_ops(section)) for section in sections
                ),
                "applied instructions main": len(_applied(old.payload)),
                "applied instructions head": len(_applied(head.payload)),
                "variant rows main": len(old.rows),
                "variant rows head": len(head.rows),
                "auto patches main": len(_patches(old.rows, automatic=True)),
                "auto patches head": len(_patches(head.rows, automatic=True)),
                "main-era drafts checked": len(old.rows),
                "published variant rows main": len(old.published_rows),
                "published variant rows head": len(head.published_rows),
                "current_rule_patches main": len(_patches(old.published_rows)),
                "current_rule_patches head": len(_patches(head.published_rows)),
                "bill_list_summary encodings main": len(
                    _summary_inputs(old.published)[0]
                ),
                "bill_list_summary encodings head": len(
                    _summary_inputs(head.published)[0]
                ),
                "bill_list_summary corpus main": len(_summary_inputs(old.published)[1]),
                "bill_list_summary corpus head": len(
                    _summary_inputs(head.published)[1]
                ),
                "touches_rulespec bills main": old.published["touches_rulespec"],
                "touches_rulespec bills head": head.published["touches_rulespec"],
                "web tabs main": len(old_tabs),
                "web tabs head": len(tabs),
                "proposal inputs main": len(old.proposals),
                "proposal inputs head": len(head.proposals),
                "reconcile inputs main": len(old.reconciliations),
                "reconcile inputs head": len(head.reconciliations),
                "encode queue inputs main": len(old.queue),
                "encode queue inputs head": len(head.queue),
            }.items()
        }
    )


SETTINGS = settings(
    max_examples=250,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)


def _mixed_bill(gate, *, section="32", note_section="24", malformed=" (c d)"):
    clean = (
        f"SEC. 2. CREDIT.\nSection {section}(a) of the Internal Revenue Code of 1986 is amended by "
        'striking "$100" and inserting "$500".\n'
    )
    note = "SEC. 3. TRANSITION.\nSection 101 of the Example Act (26 U.S.C. {section} note) is amended by "
    structural = 'striking "Reserved" and inserting "Kept".\n'
    if gate == "note-family":
        gated = note.format(section=section) + structural
    elif gate == "malformed":
        gated = (
            f"SEC. 3. CONFORMING.\nSection {section}{malformed} of the Internal Revenue Code of 1986 "
            "is amended by " + structural
        )
    else:
        gated = (
            note.format(section=note_section) + 'striking "$7" and inserting "$8".\n'
            f"SEC. 4. CONFORMING.\nSection {section} of such Code is amended by "
            + structural
        )
    sections = [("26", section)]
    if gate == "context-after-note" and section != note_section:
        sections.append(("26", note_section))
    return SimpleNamespace(
        text=clean + gated,
        sections=sections,
        rows=["a"],
        encoded=[("26", section)],
        nested_encoded=[("26", section, "a")] if gate == "malformed" else [],
        note_encoded=[("26", section)] if gate == "note-family" else [],
        review_files=[f"statutes/26/{section}.yaml"]
        + ([f"statutes/26/{section}/a.yaml"] if gate == "malformed" else []),
        needles=["$100"],
    )


@SETTINGS
@given(bill=bills(notes=False))
@example(
    bill=SimpleNamespace(
        text=(
            "SEC. 2. NEW RULE.\nSection 32 of the Internal Revenue Code of 1986 "
            "is amended by adding at the end the following: ``(z) New text.''.\n"
        ),
        sections=[("26", "32")],
        rows=["a"],
        encoded=[],
        nested_encoded=[("26", "32", "a")],
        needles=["$100"],
    )
)
@example(
    bill=SimpleNamespace(
        text=(
            "SEC. 2. A.\nSection 24(earned income credit) of the Internal Revenue Code of 1986 "
            'is amended by striking "$100" and inserting "$500".\n'
        ),
        sections=[("26", "24")],
        rows=["a"],
        encoded=[("26", "24")],
        needles=["$100"],
    )
)
@example(
    bill=SimpleNamespace(
        # review-r3 finding 1: a bare header before a prefixed one.
        text=(
            "SEC. 2. FIRST.\nSection 32(a) of the Internal Revenue Code of 1986 is amended by "
            'striking "$100" and inserting "$500".\nSEC. 3. SECOND.\nSubsection (b) of section '
            '32 of the Internal Revenue Code of 1986 is amended by striking "$101" and inserting "$501".\n'
        ),
        sections=[("26", "32")],
        rows=["a", "b"],
        encoded=[("26", "32")],
        needles=["$100", "$101"],
    )
)
def test_bills_without_note_phrases_match_main(
    main, template, counts, tmp_path_factory, bill
):
    assert not amendment_blocks._NOTE_PHRASE_RE.search(bill.text)
    _compare_outputs(
        main, bill, template, counts, tmp_path_factory.mktemp("rulespec"), "no-note"
    )


@SETTINGS
@given(bill=bills(notes=True))
@example(bill=_mixed_bill("note-family"))
@example(
    bill=SimpleNamespace(
        # review-r3 finding 3 (C1): "such Code" after a note and a title 38 heading.
        text=(
            "SEC. 2. CREDIT.\nSection 24 of the Internal Revenue Code of 1986 is amended by "
            'striking "$100" and inserting "$500".\nSEC. 3. NOTE.\nSection 101 of Public Law '
            '110-1 (26 U.S.C. 32 note) is amended by striking "$101" and inserting "$501".\n'
            "(c) Coordination with title 38, United States Code.--\nSection 33 of such Code is "
            'amended by striking "$102" and inserting "$502".\n'
        ),
        sections=[("26", "24"), ("26", "32"), ("26", "33"), ("38", "33")],
        rows=[],
        encoded=[("26", "33")],
        needles=["$100", "$101", "$102"],
    )
)
def test_note_family_bills_retain_main_instructions(
    main, template, counts, tmp_path_factory, bill
):
    counts["note-family", "bills with a note phrase"] += bool(
        amendment_blocks._NOTE_PHRASE_RE.search(bill.text)
    )
    _compare_outputs(
        main, bill, template, counts, tmp_path_factory.mktemp("rulespec"), "note-family"
    )


@SETTINGS
@given(bill=bills(notes=False, malformed=True))
@example(bill=_mixed_bill("malformed"))
def test_malformed_subdivisions_retain_main_instructions(
    main, template, counts, tmp_path_factory, bill
):
    _compare_outputs(
        main, bill, template, counts, tmp_path_factory.mktemp("rulespec"), "malformed"
    )


@SETTINGS
@given(
    section=st.sampled_from(SECTIONS[:-1]),
    note_section=st.sampled_from(SECTIONS[:-1]),
    introduction=st.sampled_from(PREAMBLES),
    rows=st.lists(st.sampled_from(("a", "b", "b/1")), unique=True, max_size=3),
)
@example(section="32", note_section="24", introduction="", rows=["a"])
def test_context_after_note_restricts_each_output(
    main, template, counts, tmp_path_factory, section, note_section, introduction, rows
):
    bill = _mixed_bill("context-after-note", section=section, note_section=note_section)
    bill.text = introduction + bill.text
    bill.rows = rows
    _compare_outputs(
        main,
        bill,
        template,
        counts,
        tmp_path_factory.mktemp("rulespec"),
        "context-after-note",
    )


REENCODE_TARGETS = (
    "26 USC 32",
    "26 USC 32(a)",
    "26 USC 32(b)",
    "26 USC 32(a)(1)",
    "26 USC 24",
)
REENCODE_SOURCES = (
    "",
    "26 USC 32",
    "26 USC 32(a)",
    "26 USC 32 (a)",
    "26 U.S.C. 32(a)",
    "26 U.S.C 32(b)",
    "IRC section 32(a)",
    "26 USC 24",
    "26 USC",
    "Pub. L. 117-2",
    "policy:irs/x",
    "26 USC 32(b)(1)",
)
REENCODE_PATHS = (
    None,
    "us/statute/26/32",
    "us/statute/26/32/a",
    "us/statute/26/32/b",
    "us/statute/26/24",
    "us/statute/42/32/a",
    "us/statute/26/32/note",
)


@settings(max_examples=400, derandomize=True, database=None, deadline=None)
@given(
    target=st.sampled_from(REENCODE_TARGETS),
    source=st.sampled_from(REENCODE_SOURCES),
    yaml_source=st.sampled_from(REENCODE_SOURCES),
    proof=st.sampled_from(REENCODE_PATHS),
    atom_path=st.sampled_from(REENCODE_PATHS),
    module=st.sampled_from(REENCODE_PATHS),
    extra_target=st.none() | st.sampled_from(REENCODE_TARGETS),
    extra_scalar=st.booleans(),
)
@example(
    target="26 USC 32(a)",
    source="26 USC 32 (a)",
    yaml_source="",
    proof=None,
    atom_path=None,
    module=None,
    extra_target=None,
    extra_scalar=False,
)
@example(
    target="26 USC 32(a)",
    source="26 USC 24",
    yaml_source="26 USC 24",
    proof=None,
    atom_path=None,
    module=None,
    extra_target="26 USC 32(a)",
    extra_scalar=True,
)
def test_automatic_substitution_never_patches_more_than_main(
    main,
    counts,
    target,
    source,
    yaml_source,
    proof,
    atom_path,
    module,
    extra_target,
    extra_scalar,
):
    rule = {"name": "cap", "source": yaml_source, "versions": [{"formula": "10000"}]}
    if proof:
        rule["metadata"] = {
            "proof": {
                "atoms": [
                    {
                        "path": "versions[0].formula",
                        "source": {"corpus_citation_path": proof},
                    },
                ]
            }
        }
    doc = {"rules": [rule]}
    if extra_target and extra_scalar:
        doc["rules"].append(
            {
                "name": "threshold",
                "source": extra_target,
                "versions": [{"formula": "20000"}],
            }
        )
    if module:
        doc["module"] = {"source_verification": {"corpus_citation_path": module}}
    text = yaml.safe_dump(doc, sort_keys=False)

    def run(side, **atom_extra):
        op = side.amendment_blocks.Op(
            kind="strike-insert", target=target, needle="$10,000", payload="$12,000"
        )
        ops = [op]
        if extra_target:
            ops.append(
                side.amendment_blocks.Op(
                    kind="strike-insert",
                    target=extra_target,
                    needle="$20,000" if extra_scalar else "Reserved",
                    payload="$24,000" if extra_scalar else "Kept",
                )
            )
        atom = side.reencoder.Atom(
            rule_name="cap",
            path="versions[0].formula",
            kind="amount",
            text="10000",
            rule_source=source,
            **atom_extra,
        )
        atoms = [atom]
        if extra_target and extra_scalar:
            atoms.append(
                side.reencoder.Atom(
                    rule_name="threshold",
                    path="versions[0].formula",
                    kind="amount",
                    text="20000",
                    rule_source=extra_target,
                )
            )
        return side.reencoder.reencode_rule_file(
            text, ops, atoms, effective_from=date(2027, 1, 1)
        )

    old = run(main)
    new = run(HERE, corpus_citation_path=atom_path)
    assert set(new.patched_rules) <= set(old.patched_rules)
    if new.patched_rules:
        assert new.patched_yaml == old.patched_yaml
    counts["reencode", "cases"] += 1
    counts["reencode", "multi-operation files"] += bool(extra_target)
    counts["reencode", "multi-scalar files"] += bool(extra_target and extra_scalar)
    counts["reencode", "patched on both"] += bool(new.patched_rules)
    counts["reencode", "patched on main only"] += (
        bool(old.patched_rules) and not new.patched_rules
    )
