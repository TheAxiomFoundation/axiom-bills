"""Regression checks for payloads serialized before note targets were recognized."""

import copy
import hashlib
import inspect
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from axiom_bills._common import encode_queue, reconcile_llm, supabase_sync, variants_llm
from axiom_bills._common.section_preservation import (
    preserve_stored_sections, verify_stored_section_scope,
)
from axiom_bills._common.variants import FINGERPRINT_SCHEME, compute_for_bill

from .test_hydrate_reconciliations import _patch_remote as patch_reconcile_remote
from .test_hydrate_llm_proposals import (
    CURRENT,
    _add_variant,
    _make_db as make_proposal_db,
    _patch_remote as patch_proposal_remote,
    _remote,
    _variant as proposal_variant,
)
from .test_variants import _store_llm_draft, _variant
from .test_variants import conn as variant_conn  # noqa: F401

ROOT = Path(__file__).resolve().parents[3]
MAIN_SERIALIZER_REV = "f136d678deba96053dc8ed6d86892f7902a2089a"
CITATION = "26 USC 32"
INSTRUCTION = 'is amended by striking "$600" and inserting "$750".'


@pytest.fixture(scope="module")
def main_compute():
    # Keep the historical reproduction stable when main moves. Shallow
    # CI checkouts can still exercise readers with a frozen serializer result.
    reviewed_main = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "origin/main"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    ).stdout.strip()
    ref = "origin/main" if reviewed_main == MAIN_SERIALIZER_REV else MAIN_SERIALIZER_REV
    if subprocess.run(
        ["git", "cat-file", "-e", f"{ref}^{{commit}}"],
        cwd=ROOT,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode:
        yield None
        return

    # Execute both main modules once without replacing the worktree modules.
    main_blocks, main_compute = [
        ModuleType(f"axiom_bills._common._r3_main_{name}")
        for name in ("amendment_blocks", "diff_precompute")
    ]
    with pytest.MonkeyPatch.context() as patch:
        for module in (main_blocks, main_compute):
            name = module.__name__.split("_r3_main_")[-1]
            path = f"packages/scrapers/src/axiom_bills/_common/{name}.py"
            source = subprocess.check_output(
                ["git", "show", f"{ref}:{path}"], cwd=ROOT, text=True
            )
            patch.setitem(sys.modules, module.__name__, module)
            exec(compile(source, f"{ref}:{path}", "exec"), module.__dict__)
        patch.setattr(
            main_compute, "parse_bill_amendments", main_blocks.parse_bill_amendments
        )
        patch.setattr(main_compute, "apply_block", main_blocks.apply_block)
        patch.setattr(
            main_compute,
            "fetch_corpus",
            lambda citation, **kwargs: SimpleNamespace(
                citation_path="us/statute/26/32",
                heading="Synthetic credit",
                body="The credit is $600.",
                is_exact_match=True,
                source_url="https://example.test/synthetic",
            ),
        )
        yield main_compute.compute_one_bill


def _synthetic_main_snapshot(text):
    return {
        "source_text_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "sections": [
            {
                "citation": CITATION,
                "in_corpus": True,
                "exact_corpus_match": True,
                "sliced_subsection": False,
                "matched_corpus_path": "us/statute/26/32",
                "citation_path": "us/statute/26/32",
                "heading": "Synthetic credit",
                "current_text": "The credit is $600.",
                "applied_text": "The credit is $750.",
                "diff": [
                    {"kind": "remove", "text": "The credit is $600."},
                    {"kind": "add", "text": "The credit is $750."},
                ],
                "applied_ops": [
                    {
                        "target": CITATION,
                        "kind": "strike-insert",
                        "needle": "$600",
                        "payload": "$750",
                        "raw": INSTRUCTION.removeprefix("is amended ").removesuffix(
                            "."
                        ),
                        "scope_source": "block",
                    }
                ],
                "unapplied_ops": [],
                "parse_warnings": [],
                "block_raw": None,
                "has_rulespec": True,
                "encoding": {"citation": CITATION, "file_path": "statutes/26/32.yaml"},
            }
        ],
    }


@pytest.fixture
def main_payload(variant_conn, main_compute, note):  # noqa: F811
    conn = variant_conn
    header = (
        "Section 101 of the Example Act (26 U.S.C. 32 note)"
        if note
        else "Section 32 of title 26, United States Code,"
    )
    text = f"{header} {INSTRUCTION}"
    _store_source_text(conn, text)
    conn.execute("UPDATE axiom_encodings SET citation=?", (CITATION,))
    payload = (
        main_compute(conn, "b1") if main_compute else _synthetic_main_snapshot(text)
    )
    (section,) = payload["sections"]
    assert section["citation"] == CITATION
    assert section["block_raw"] is None
    assert section["applied_ops"]
    assert section["applied_text"] == "The credit is $750."
    assert section["encoding"]
    return payload, text


def _store_source_text(conn, text):
    conn.execute(
        """INSERT INTO bill_texts
           (id, bill_id, version_label, source_url, format, text, text_sha256)
           VALUES ('r3-text', 'b1', 'introduced', 'https://example.test/text', 'txt', ?, ?)""",
        (text, hashlib.sha256(text.encode()).hexdigest()),
    )


def _replace_local_diffs(conn, payload):
    conn.execute("UPDATE bills SET diffs=? WHERE id='b1'", (json.dumps(payload),))


def _check_delta(section, note):
    assert section["current_text"] == "The credit is $600."
    assert bool(section["applied_ops"]) is not note
    assert bool(section["diff"]) is not note
    if note:
        assert section["applied_text"] == section["current_text"]
        assert section["unapplied_ops"][0]["note"]
    else:
        assert section["applied_text"] == "The credit is $750."


@pytest.mark.parametrize("note", [True, False], ids=["legacy-note", "genuine-code"])
@pytest.mark.parametrize(
    "consumer",
    [
        "sync-matched",
        "sync-preservation",
        "section-preservation",
        "hydrate-sections",
        "auto-patch",
        "local-supersession",
        "proposal-hydration",
        "proposal-hydration-matching",
        "reconcile",
        "reconciliation-hydration",
        "variant-lookup",
        "variant-publication",
        "llm-variant-publication",
        "variant-proposal",
        "encode-queue",
    ],
)
def test_main_payload_scope_across_consumers(
    consumer,
    note,
    main_payload,
    variant_conn,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    conn = variant_conn
    payload, text = main_payload
    _replace_local_diffs(conn, payload)
    if consumer in ("auto-patch", "local-supersession"):
        if consumer == "local-supersession":
            compute_for_bill(conn, "b1")
            _store_llm_draft(conn, f"{FINGERPRINT_SCHEME}:" + "c" * 64)
        compute_for_bill(conn, "b1")
        row = _variant(conn)
        assert bool(row["patched_yaml"]) is not note
        assert ("Superseded" in (row["note"] or "")) is (
            not note and consumer == "local-supersession"
        )
        assert ("bill amendments or baseline changed" in (row["note"] or "")) is (
            not note and consumer == "local-supersession"
        )
        return

    if consumer.startswith("proposal-hydration"):
        path = make_proposal_db(tmp_path)
        with sqlite3.connect(path) as db:
            _store_source_text(db, text)
            _replace_local_diffs(db, payload)
        _add_variant(path, CURRENT, legacy="d" * 64, citation=CITATION)
        matched = consumer == "proposal-hydration-matching"
        fingerprint = CURRENT if matched else f"{FINGERPRINT_SCHEME}:" + "b" * 64
        patch_proposal_remote(monkeypatch, _remote(fingerprint))
        counts = supabase_sync.hydrate_llm_proposals(path)
        assert counts["stale_remote"] == int(not note and not matched)
        row = proposal_variant(path)
        assert bool(row["patched_yaml"]) is (not note and matched)
        assert ("Superseded" in (row["note"] or "")) is (not note and not matched)
        return

    if consumer == "reconciliation-hydration":
        path = make_proposal_db(tmp_path)
        with sqlite3.connect(path) as db:
            _store_source_text(db, text)
            _replace_local_diffs(db, payload)
        section = payload["sections"][0]
        patch_reconcile_remote(
            monkeypatch,
            [
                {
                    "bill_id": "remote-b1",
                    "section_citation": CITATION,
                    "fingerprint": reconcile_llm.section_fingerprint(section),
                    "payload": {"topic": "Synthetic credit"},
                    "model": "fixture",
                    "computed_at": "2026-08-01",
                }
            ],
        )
        counts = supabase_sync.hydrate_reconciliations(path)
        assert counts["hydrated"] == int(not note)
        return

    if consumer in (
        "variant-lookup",
        "variant-publication",
        "llm-variant-publication",
        "variant-proposal",
        "encode-queue",
    ):
        compute_for_bill(conn, "b1")
        conn.execute(
            """UPDATE rule_variants
                  SET proposed_by=?, patched_yaml='legacy patch',
                      note='Superseded draft: bill amendments or baseline changed since it was drafted.'""",
            ("llm" if consumer == "llm-variant-publication" else "auto",),
        )
        if consumer == "variant-lookup":
            (encoding,) = json.loads(reconcile_llm._resolve_rules(conn, "b1", CITATION))
            assert bool(encoding.get("bill_variant")) is not note
        elif consumer.endswith("variant-publication"):
            rows = [{"id": "b1", "diffs": payload}]
            from axiom_bills._common import section_preservation

            if hasattr(section_preservation, "read_stored_payload"):
                supabase_sync._preserve_into_rows(
                    None, rows, bill_text_for_row=lambda row, sha: text
                )
            else:
                supabase_sync._preserve_into_rows(None, rows)
            row = dict(_variant(conn))
            if hasattr(supabase_sync, "_gate_variant_publication"):
                supabase_sync._gate_variant_publication(row, rows[0]["diffs"], CITATION)
            assert bool(row["patched_yaml"]) is not note
            assert ("bill amendments or baseline changed" in row["note"]) is not note
            assert rows[0]["diffs"]["scope_checked"] is True
        elif consumer == "variant-proposal":
            conn.execute(
                "UPDATE rule_variants SET tier='structural', patched_yaml=NULL"
            )
            requests = []

            def propose(**kwargs):
                requests.append(kwargs)
                return SimpleNamespace(patched_yaml="review draft", model="fixture")

            monkeypatch.setattr(variants_llm, "propose_via_anthropic", propose)
            assert (
                variants_llm.propose_for_bill(conn, "b1", dry_run=True)["proposed"]
                == int(not note)
            )
            if note:
                assert not requests
                checked = verify_stored_section_scope(
                    payload, bill_text_for_sha=lambda sha: text,
                )
                (op,) = checked["sections"][0]["unapplied_ops"]
                assert "note edits are review-only" in op["note"]
                assert "26 U.S.C. 32 note" in checked["sections"][0]["block_raw"]
            else:
                assert len(requests) == 1
                assert "note edits are review-only" not in requests[0]["bill_op_text"]
                assert "26 U.S.C. 32 note" not in requests[0]["bill_op_text"]
        else:
            conn.execute("ALTER TABLE bills ADD COLUMN needs_new_encoding INTEGER")
            conn.execute("ALTER TABLE bills ADD COLUMN touches_rulespec INTEGER")
            conn.execute(
                """UPDATE bills SET current_status='enacted',
                   needs_new_encoding=1, touches_rulespec=1"""
            )
            payload["sections"][0]["encoding_backlog"] = True
            _replace_local_diffs(conn, payload)
            assert bool(encode_queue._candidates_stale_variants(conn, None)) is not note
            assert (
                bool(encode_queue._candidates_needs_new_encoding(conn, None))
                is not note
            )
            assert (
                bool(encode_queue._candidates_enacted_touches(conn, None)) is not note
            )
        return

    if consumer == "reconcile":
        selected = []
        original = reconcile_llm.candidate_sections
        monkeypatch.setattr(
            reconcile_llm,
            "candidate_sections",
            lambda diffs: selected.extend(diffs["sections"]) or original(diffs),
        )
        conn.execute(
            """CREATE TABLE bill_reconciliations
               (bill_id TEXT, section_citation TEXT, fingerprint TEXT)"""
        )
        reconcile_llm.reconcile_for_bill(conn, "b1", dry_run=True)
        _check_delta(selected[0], note)
        return

    fresh = copy.deepcopy(payload)
    fresh_section = fresh["sections"][0]
    fresh_section.update(
        in_corpus=False,
        current_text=None,
        applied_text=None,
        diff=[],
        unapplied_ops=fresh_section.pop("applied_ops"),
    )
    if consumer == "section-preservation":
        kwargs = (
            {"bill_text_for_sha": lambda sha: text}
            if "bill_text_for_sha"
            in inspect.signature(preserve_stored_sections).parameters
            else {}
        )
        merged, kept = preserve_stored_sections(fresh, payload, **kwargs)
        assert kept == 1
    elif consumer == "hydrate-sections":
        from .test_section_preservation import (
            _local_bill,
            _make_db as make_preservation_db,
            _patch_remote as patch_preservation_remote,
        )

        path = make_preservation_db(tmp_path, fresh)
        with sqlite3.connect(path) as db:
            _store_source_text(db, text)
        patch_preservation_remote(
            monkeypatch, {"remote-b1": {"diffs": payload, "last_scraped_at": None}}
        )
        counts = supabase_sync.hydrate_stored_sections(path)
        assert counts["sections_preserved"] == 1
        merged = json.loads(_local_bill(path)["diffs"])
    else:
        rows = [
            {
                "id": "b1",
                "diffs": payload if consumer == "sync-matched" else fresh,
                "touches_corpus": True,
                "touches_rulespec": True,
                "needs_new_encoding": False,
            }
        ]
        monkeypatch.setattr(
            supabase_sync,
            "_stored_diffs_by_bill",
            lambda *_: {"b1": {"diffs": payload}},
        )
        kwargs = (
            {"bill_text_for_row": lambda row, sha: text}
            if "bill_text_for_row"
            in inspect.signature(supabase_sync._preserve_into_rows).parameters
            else {}
        )
        kept = supabase_sync._preserve_into_rows(None, rows, **kwargs)
        assert kept == int(consumer == "sync-preservation")
        if hasattr(supabase_sync, "_publish_checked_diffs"):
            supabase_sync._publish_checked_diffs(rows[0])
        merged = rows[0]["diffs"]
    _check_delta(merged["sections"][0], note)
    if consumer.startswith("sync-"):
        assert bool(merged["sections"][0]["encoding"]) is not note
        assert rows[0]["touches_corpus"]
        assert rows[0]["touches_rulespec"] is not note
        assert not rows[0]["needs_new_encoding"]


@pytest.mark.parametrize("note", [False], ids=["codified-source"])
@pytest.mark.parametrize(
    "scope_pointer",
    ["section-citation", "operation-target", "operation-path", "corpus-path"],
)
def test_note_scope_pointers_are_review_only(scope_pointer, note, main_payload):
    from axiom_bills._common.section_preservation import verify_stored_section_scope

    payload, text = main_payload
    (section,) = payload["sections"]
    (operation,) = section["applied_ops"]
    if scope_pointer == "section-citation":
        section["citation"] = "us/session-law/119-123/9"
    elif scope_pointer == "operation-target":
        operation["target"] = "us/statute/26/32/NOTE/a"
    elif scope_pointer == "operation-path":
        operation["scope_path"] = "us/statute/26/32/NoTe/a"
    else:
        section["matched_corpus_path"] = "us/session-law/119-123/9"

    checked = verify_stored_section_scope(payload, bill_text_for_sha=lambda sha: text)

    _check_delta(checked["sections"][0], True)
    (review_op,) = checked["sections"][0]["unapplied_ops"]
    assert "note edits are review-only" in review_op["note"]
    assert review_op.get("scope_path") is None
