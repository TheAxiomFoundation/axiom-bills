"""Keep the SQLite API's text consumers aligned with D.C. precompute."""

import hashlib
import sqlite3
import sys
from contextlib import closing
from importlib.util import find_spec, module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

from axiom_bills._common import corpus_client, db, diff_precompute
from axiom_bills._common.models import Bill, BillVersion, ScrapeResult, Session
from axiom_bills.jurisdictions.us_dc.bill.documents import effective_source_url

from .test_dc_version_parity import _isolated_axiom_imports, _stub_parser_if_missing

REPO = Path(__file__).resolve().parents[3]
CITATION = "26 USC 999998"
SIGNED_AMOUNT = "$10,000,001"
ENROLLED_AMOUNT = "$10,000,002"
NOTICE_AMOUNT = "$10,000,003"
EARLIER = "2035-01-01 00:00:00"
LATER = "2035-01-02 00:00:00"
LIMS = "https://lims.dccouncil.gov"
SIGNED_DIRECTORY = f"{LIMS}/downloads/LIMS/999999998/Signed_Act"
NOTICE = f"{LIMS}/synthetic-review/notice.pdf"


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = str(tmp_path / "bills.sqlite")
    with closing(sqlite3.connect(path)) as conn:
        for migration in (
            "001_init.sql",
            "004_encodings_and_citations.sql",
            "005_corpus_provisions.sql",
            "006_encoded_rules.sql",
        ):
            conn.executescript((REPO / "db" / "migrations" / migration).read_text())

    def unexpected_corpus_request(citation_path):
        pytest.fail(f"Missing synthetic corpus row for {citation_path}")

    monkeypatch.setattr(corpus_client, "_fetch_supabase", unexpected_corpus_request)
    return path


@pytest.fixture
def api(db_path, monkeypatch):
    source = REPO / "packages" / "api" / "src" / "axiom_bills_api" / "main.py"
    spec = spec_from_file_location("local_api_text_selection", source)
    module = module_from_spec(spec)
    with monkeypatch.context() as imports:
        if find_spec("fastapi") is None:
            # The scraper CI dependencies omit FastAPI. Only the registration
            # layer needs a stand-in when calling route functions directly.
            fastapi = ModuleType("fastapi")
            fastapi.FastAPI = lambda **kwargs: SimpleNamespace(
                add_middleware=lambda *args, **kwargs: None,
                get=lambda *args, **kwargs: lambda route: route,
            )
            fastapi.HTTPException = RuntimeError
            fastapi.Query = lambda **kwargs: kwargs["default"]
            cors = ModuleType("fastapi.middleware.cors")
            cors.CORSMiddleware = object()
            imports.setitem(sys.modules, "fastapi", fastapi)
            imports.setitem(sys.modules, "fastapi.middleware.cors", cors)
        spec.loader.exec_module(module)
    module.DB_PATH = db_path
    return module


def _write_snapshot(path, jurisdiction, *versions):
    session = Session(name="Synthetic session")
    bill = Bill(
        jurisdiction=jurisdiction,
        session_name=session.name,
        chamber="lower",
        number="999999998",
        source_url="https://bills.example.invalid/synthetic",
        versions=list(versions),
    )
    db.write(ScrapeResult(jurisdiction=jurisdiction, session=session, bills=[bill]), path)
    with db.connect(path) as conn:
        return conn.execute(
            "SELECT id FROM bills WHERE jurisdiction = ?", (jurisdiction,)
        ).fetchone()[0]


def _seed_rule_index(conn, bill_id):
    conn.execute(
        "INSERT INTO axiom_encodings (id, jurisdiction, repo, kind, citation, file_path)"
        " VALUES ('encoding', 'us', 'synthetic-repo', 'statute', ?, 'synthetic.yaml')",
        (CITATION,),
    )
    conn.execute(
        "INSERT INTO bill_citations (id, bill_id, raw, citation, source)"
        " VALUES ('citation', ?, ?, ?, 'summary')",
        (bill_id, CITATION, CITATION),
    )
    amounts = (SIGNED_AMOUNT, ENROLLED_AMOUNT, NOTICE_AMOUNT)
    conn.executemany(
        "INSERT INTO encoded_rules (id, encoding_id, rule_name, rule_source)"
        " VALUES (?, 'encoding', ?, ?)",
        [(amount, amount, CITATION) for amount in amounts],
    )
    conn.executemany(
        "INSERT INTO encoded_rule_atoms (id, rule_id, text) VALUES (?, ?, ?)",
        [(amount, amount, f"The amount is {amount}.") for amount in amounts],
    )
    conn.execute(
        "INSERT INTO corpus_provisions (citation_path, citation, jurisdiction, doc_type, body)"
        " VALUES ('us/statute/26/999998', ?, 'us', 'statute', ?)",
        (CITATION, "\n".join(f"The amount is {amount}." for amount in amounts)),
    )


def _amendment(amount, effective_date="April 9, 2037"):
    return (
        "Section 999998 of the Synthetic Review Act (26 U.S.C. 999998) "
        f"is amended by striking ``{amount}'' and inserting ``$20,000,000''. "
        f"This measure shall take effect on {effective_date}."
    )


def _cache_text(conn, bill_id, edition, amount, fetched_at):
    text = _amendment(amount)
    sha = hashlib.sha256(text.encode()).hexdigest()
    conn.execute(
        "INSERT INTO bill_texts (id, bill_id, version_label, source_url, format, text,"
        " text_sha256, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (edition.label, bill_id, edition.label, edition.source_url, edition.format,
         text, sha, fetched_at),
    )
    if edition.document_role:
        conn.execute(
            "INSERT INTO dc_cached_text_roles (text_id, role) VALUES (?, ?)",
            (edition.label, edition.document_role),
        )
        conn.execute(
            "INSERT INTO dc_latest_text_fetches (bill_id, text_id) VALUES (?, ?)"
            " ON CONFLICT (bill_id) DO UPDATE SET text_id = excluded.text_id",
            (bill_id, edition.label),
        )
    return sha


def _diff_needles(api, bill_id):
    section, = api.bill_diffs(bill_id)["sections"]
    assert section["citation"] == CITATION
    return [op["needle"] for op in section["applied_ops"]]


def _rule_needles(api, bill_id):
    result = api.bill_affected_rules(bill_id)
    assert result["totals"] == {"in_scope": 3, "atom_hits": len(result["atom_hits"])}
    assert len(result["scope_only"]) == 3 - len(result["atom_hits"])
    return [hit["strike_text"] for rule in result["atom_hits"] for hit in rule["matches"]]


@pytest.fixture(params=[_diff_needles, _rule_needles], ids=["diffs", "affected-rules"])
def selected_needles(request, api):
    return lambda bill_id: request.param(api, bill_id)


def test_dc_api_keeps_verified_signed_text_during_outage(db_path, api, selected_needles):
    signed = BillVersion(label="SignedEnacted", source_url=f"{SIGNED_DIRECTORY}/old.pdf",
                         format="pdf", document_role="signed_act")
    replacement = signed.model_copy(update={"source_url": f"{SIGNED_DIRECTORY}/replacement.pdf"})
    enrollment = BillVersion(label="Enrollment", source_url=f"{LIMS}/synthetic/enrolled.pdf",
                             format="pdf", document_role="enrollment")
    bill_id = _write_snapshot(db_path, "us-dc", signed)
    with db.connect(db_path) as conn:
        _seed_rule_index(conn, bill_id)
        signed_sha = _cache_text(conn, bill_id, signed, SIGNED_AMOUNT, EARLIER)

    assert selected_needles(bill_id) == [SIGNED_AMOUNT]

    # Both signed downloads fail. The only new cache row is the enrollment.
    assert _write_snapshot(db_path, "us-dc", replacement, enrollment) == bill_id
    with db.connect(db_path) as conn:
        _cache_text(conn, bill_id, enrollment, ENROLLED_AMOUNT, LATER)
        result = diff_precompute.compute_one_bill(conn, bill_id, db_path=db_path)
    assert result["source_text_sha256"] == signed_sha
    assert result["statutory_effective_from"] == "2037-04-09"
    assert [op["needle"] for op in result["sections"][0]["applied_ops"]] == [SIGNED_AMOUNT]
    assert [row["version_label"] for row in api.bill_detail(bill_id)["texts"]] == [
        "Enrollment", "SignedEnacted",
    ]
    assert selected_needles(bill_id) == [SIGNED_AMOUNT]


@pytest.mark.parametrize("partial", [False, True], ids=["empty", "draft-only"])
def test_dc_api_reads_replacements_through_incomplete_listings(
    db_path, api, selected_needles, monkeypatch, partial,
):
    signed = BillVersion(label="SignedEnacted", source_url=f"{SIGNED_DIRECTORY}/old?Id=999999998",
                         format="html", document_role="signed_act")
    replacement = BillVersion(label="legislation text", source_url=f"{SIGNED_DIRECTORY}/replacement.pdf",
                              format="pdf", document_role="signed_act")
    second = replacement.model_copy(update={
        "label": "SignedEnacted", "source_url": f"{SIGNED_DIRECTORY}/second.pdf",
    })
    second_alias = second.model_copy(update={
        "label": "legislation text",
        "source_url": second.source_url.replace(LIMS, "https://LIMS.DCCOUNCIL.GOV:443") + "#page=2",
    })
    draft = BillVersion(label="Introduction", source_url=f"{LIMS}/synthetic/draft.html",
                        format="html", document_role="introduction")
    incomplete = (draft,) if partial else ()
    bill_id = _write_snapshot(db_path, "us-dc", signed)
    with db.connect(db_path) as conn:
        _seed_rule_index(conn, bill_id)
        _cache_text(conn, bill_id, signed, SIGNED_AMOUNT, EARLIER)
    assert selected_needles(bill_id) == [SIGNED_AMOUNT]
    assert _write_snapshot(db_path, "us-dc", replacement) == bill_id

    corrected = _amendment(ENROLLED_AMOUNT, "April 10, 2037")
    latest = _amendment(NOTICE_AMOUNT, "April 11, 2037")
    refreshed = _amendment(NOTICE_AMOUNT, "April 12, 2037")
    alias_url = second_alias.source_url.partition("#")[0]
    documents = {
        signed.source_url: _amendment(SIGNED_AMOUNT), replacement.source_url: corrected,
        second.source_url: latest, alias_url: latest,
        draft.source_url: _amendment(SIGNED_AMOUNT),
    }
    http = Mock()

    def get(url):
        if url in documents:
            return SimpleNamespace(status_code=200, content=documents[url].encode())
        return SimpleNamespace(status_code=404, content=b"")

    http.get.side_effect = get

    def check_text(text, amount, date):
        with db.connect(db_path) as conn:
            result = diff_precompute.compute_one_bill(conn, bill_id, db_path=db_path)
        assert api._bill_text(bill_id) == text
        assert selected_needles(bill_id) == [amount]
        assert result["source_text_sha256"] == hashlib.sha256(text.encode()).hexdigest()
        assert result["statutory_effective_from"] == date

    with _isolated_axiom_imports(), monkeypatch.context() as patches:
        _stub_parser_if_missing(patches)
        from axiom_bills._common import text_fetcher

        patches.setattr(text_fetcher, "RateLimitedClient", lambda **_: http)
        patches.setattr(text_fetcher, "_to_text", lambda fmt, body: body.decode())

        def fetch(*expected_urls):
            http.reset_mock()
            text_fetcher.fetch_for_jurisdiction("us-dc", db_path=db_path)
            requested_urls = tuple(effective_source_url(call.args[0]) for call in http.get.call_args_list)
            assert requested_urls == expected_urls

        fetch(replacement.source_url)
        check_text(corrected, ENROLLED_AMOUNT, "2037-04-10")
        _write_snapshot(db_path, "us-dc", *incomplete)
        fetch(replacement.source_url)
        check_text(corrected, ENROLLED_AMOUNT, "2037-04-10")

        _write_snapshot(db_path, "us-dc", second, second_alias)
        fetch(second.source_url)
        check_text(latest, NOTICE_AMOUNT, "2037-04-11")
        # Relabel the stored URL aliases while the cache still holds the spelling it fetched.
        _write_snapshot(db_path, "us-dc", second_alias, second_alias.model_copy(update={"label": second.label}))
        _write_snapshot(db_path, "us-dc", *incomplete)
        fetch(second.source_url)
        check_text(latest, NOTICE_AMOUNT, "2037-04-11")

        del documents[second.source_url], documents[alias_url]
        for _ in range(2):
            fetch(second.source_url, signed.source_url)
            check_text(latest, NOTICE_AMOUNT, "2037-04-11")
        documents.update({second.source_url: latest, alias_url: latest})
        fetch(second.source_url)
        check_text(latest, NOTICE_AMOUNT, "2037-04-11")

        # Move the verified source to the alias label and refresh its bytes.
        _write_snapshot(db_path, "us-dc", signed, second_alias)
        documents[alias_url] = refreshed
        fetch(second.source_url)
        _write_snapshot(db_path, "us-dc", *incomplete)
        check_text(refreshed, NOTICE_AMOUNT, "2037-04-12")


def test_dc_api_keeps_citation_context_with_no_eligible_text(db_path, api, selected_needles):
    publication = BillVersion(label="ActPublished", source_url=f"{NOTICE}#cached",
                              format="pdf", document_role="published_act")
    register = BillVersion(
        label="D.C. Register",
        source_url="https://LIMS.DCCOUNCIL.GOV:443/synthetic-review/extra/../notice.pdf#register",
        format="pdf",
        document_role="register",
    )
    bill_id = _write_snapshot(db_path, "us-dc")
    with db.connect(db_path) as conn:
        _seed_rule_index(conn, bill_id)
        before = list(conn.iterdump())
    assert selected_needles(bill_id) == []
    with db.connect(db_path) as conn:
        assert list(conn.iterdump()) == before

    _write_snapshot(db_path, "us-dc", publication)
    with db.connect(db_path) as conn:
        _cache_text(conn, bill_id, publication, NOTICE_AMOUNT, EARLIER)
    assert selected_needles(bill_id) == [NOTICE_AMOUNT]

    _write_snapshot(db_path, "us-dc", register)
    with db.connect(db_path) as conn:
        before = list(conn.iterdump())
    assert [row["version_label"] for row in api.bill_detail(bill_id)["texts"]] == ["ActPublished"]
    assert selected_needles(bill_id) == []
    with db.connect(db_path) as conn:
        assert list(conn.iterdump()) == before
        result = diff_precompute.compute_one_bill(conn, bill_id, db_path=db_path)
    assert result["source_text_sha256"] is None


def test_federal_api_keeps_newest_text_while_precompute_keeps_stage_order(db_path, selected_needles):
    enacted = BillVersion(label="public-law-html", source_url="https://bills.example.invalid/law",
                          format="html")
    enrolled = BillVersion(label="enrolled-bill-html", source_url="https://bills.example.invalid/enrolled",
                           format="html")
    bill_id = _write_snapshot(db_path, "us", enacted, enrolled)
    with db.connect(db_path) as conn:
        _seed_rule_index(conn, bill_id)
        enacted_sha = _cache_text(conn, bill_id, enacted, SIGNED_AMOUNT, EARLIER)
        _cache_text(conn, bill_id, enrolled, ENROLLED_AMOUNT, LATER)
    with db.connect(db_path) as conn:
        result = diff_precompute.compute_one_bill(conn, bill_id, db_path=db_path)
    assert result["source_text_sha256"] == enacted_sha
    assert selected_needles(bill_id) == [ENROLLED_AMOUNT]
