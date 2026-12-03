"""Exercise legislative-stage selection through both consumers of stored labels."""

import hashlib
import io
import json
import sqlite3
import sys
from contextlib import closing
from copy import deepcopy
from importlib import import_module
from importlib.util import find_spec, module_from_spec
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest
from axiom_bills._common import diff_precompute
from axiom_bills._common.db import connect, write
from axiom_bills._common.models import Bill, BillVersion, Chamber, ScrapeResult
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from tests.fixtures.dc_bill_detail import DETAIL

MIGRATIONS = Path(__file__).resolve().parents[3] / "db" / "migrations"
SENATE_AMENDMENT = "engrossed-amendment-senate-html"
OTHER_TEXT = "This measure shall take effect on January 1, 2027."
SELECTED_TEXT = "This measure shall take effect on February 1, 2027."


def _document_url(label):
    return f"https://bills.example.invalid/{label}"


@pytest.fixture(
    params=[
        pytest.param(
            ("us", "HR1", "received-in-senate-html", SENATE_AMENDMENT),
            id="senate-receipt",
        ),
        pytest.param(
            ("us", "HR1", "held-at-desk-senate-html", SENATE_AMENDMENT),
            id="senate-hold",
        ),
        pytest.param(
            ("us-dc", "B26-0001", "B26-0001_Public_Law_Memorandum", "SignedEnacted"),
            id="dc-attachment",
        ),
        pytest.param(
            ("us-dc", "B26-0001", "Public_Law.pdf", "SignedEnacted"),
            id="dc-attachment-exact-title",
        ),
    ]
)
def bill_editions(tmp_path, request, monkeypatch):
    jurisdiction, bill_number, other_label, selected_label = request.param
    if jurisdiction == "us-dc":
        detail = deepcopy(DETAIL)
        detail["otherDocuments"][0]["documentTitle"] = other_label
        dc = _load_with_unused_parser(
            "axiom_bills.jurisdictions.us_dc.bill.scrape", monkeypatch
        )
        versions = dc._versions(detail)
    else:
        versions = [
            BillVersion(label=label, source_url=_document_url(label), format="html")
            for label in (other_label, selected_label)
        ]
    by_label = {version.label: version for version in versions}
    db_path = str(tmp_path / "bills.sqlite")
    with closing(sqlite3.connect(db_path)) as conn:
        for migration in ("001_init.sql", "004_encodings_and_citations.sql"):
            conn.executescript((MIGRATIONS / migration).read_text())
    with connect(db_path) as conn:
        conn.execute(
            "INSERT INTO sessions (id, jurisdiction, name) VALUES ('session', ?, 'test')",
            (jurisdiction,),
        )
        conn.execute(
            "INSERT INTO bills (id, jurisdiction, session_id, chamber, number, source_url)"
            " VALUES ('bill', ?, 'session', 'lower', ?, ?)",
            (jurisdiction, bill_number, _document_url(bill_number)),
        )
        conn.executemany(
            "INSERT INTO bill_versions (id, bill_id, label, source_url, format)"
            " VALUES (?, 'bill', ?, ?, ?)",
            [(v.label, v.label, v.source_url, v.format) for v in versions],
        )
    return db_path, jurisdiction, by_label[other_label], by_label[selected_label]


def _load_with_unused_parser(name, monkeypatch):
    if find_spec("selectolax") is not None:
        return import_module(name)

    # These tests use D.C. version extraction and stub text conversion, so
    # they do not call the parser. Keep the stand-in local to module loading.
    parser = ModuleType("selectolax.parser")
    parser.HTMLParser = None
    spec = find_spec(name)
    module = module_from_spec(spec)
    with monkeypatch.context() as imports:
        imports.setitem(sys.modules, "selectolax.parser", parser)
        spec.loader.exec_module(module)
    return module


@pytest.fixture
def text_fetcher(monkeypatch):
    return _load_with_unused_parser("axiom_bills._common.text_fetcher", monkeypatch)


def test_fetch_picks_legislative_edition(bill_editions, text_fetcher, monkeypatch):
    db_path, jurisdiction, other, selected = bill_editions
    documents = {
        other.source_url: OTHER_TEXT.encode(),
        selected.source_url: SELECTED_TEXT.encode(),
    }
    http = Mock()
    http.get.side_effect = lambda url: SimpleNamespace(
        status_code=200, content=documents[url]
    )
    monkeypatch.setattr(text_fetcher, "RateLimitedClient", lambda **kwargs: http)
    monkeypatch.setattr(text_fetcher, "_to_text", lambda format_, body: body.decode())

    counts = text_fetcher.fetch_for_jurisdiction(jurisdiction, db_path=db_path)

    assert counts["fetched"] == 1
    http.get.assert_called_once_with(selected.source_url)
    with connect(db_path) as conn:
        rows = conn.execute("SELECT version_label, text FROM bill_texts").fetchall()
    assert [tuple(row) for row in rows] == [(selected.label, SELECTED_TEXT)]


def test_diff_picks_legislative_edition_and_effective_date(bill_editions, monkeypatch):
    db_path, jurisdiction, other, selected = bill_editions

    def unexpected_corpus(*args, **kwargs):
        pytest.fail("Edition selection should not contact the corpus")

    monkeypatch.setattr(diff_precompute, "fetch_corpus", unexpected_corpus)

    earlier, later = "2026-10-01 00:00:00", "2026-10-02 00:00:00"
    # The Senate amendment is newer, while the D.C. attachment was fetched
    # after the signed act.
    other_fetched_at, selected_fetched_at = (
        (earlier, later) if jurisdiction == "us" else (later, earlier)
    )
    with connect(db_path) as conn:
        for version, text, fetched_at in (
            (other, OTHER_TEXT, other_fetched_at),
            (selected, SELECTED_TEXT, selected_fetched_at),
        ):
            conn.execute(
                "INSERT INTO bill_texts (id, bill_id, version_label, source_url, format,"
                " text, text_sha256, fetched_at) VALUES (?, 'bill', ?, ?, ?, ?, ?, ?)",
                (
                    version.label,
                    version.label,
                    version.source_url,
                    version.format,
                    text,
                    hashlib.sha256(text.encode()).hexdigest(),
                    fetched_at,
                ),
            )
        payload = diff_precompute.compute_one_bill(conn, "bill", db_path=db_path)

    assert payload["statutory_effective_from"] == "2027-02-01"
    assert (
        payload["source_text_sha256"]
        == hashlib.sha256(SELECTED_TEXT.encode()).hexdigest()
    )


def _pdf_body(text):
    out = io.BytesIO()
    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    page[NameObject("/Resources")] = DictionaryObject(
        {
            NameObject("/Font"): DictionaryObject(
                {
                    NameObject("/F1"): DictionaryObject(
                        {
                            NameObject("/Type"): NameObject("/Font"),
                            NameObject("/Subtype"): NameObject("/Type1"),
                            NameObject("/BaseFont"): NameObject("/Helvetica"),
                        }
                    )
                }
            )
        }
    )
    contents = DecodedStreamObject()
    contents.set_data(f"BT /F1 12 Tf 10 100 Td ({text}) Tj ET".encode())
    page[NameObject("/Contents")] = contents
    writer.write(out)
    return out.getvalue()


@pytest.mark.parametrize(
    "enrollment_available", [True, False], ids=["enrollment", "none"]
)
def test_dc_fetch_falls_back_only_to_legislative_text(
    tmp_path, text_fetcher, monkeypatch, enrollment_available
):
    dc = _load_with_unused_parser(
        "axiom_bills.jurisdictions.us_dc.bill.scrape", monkeypatch
    )
    session = dc.session_for_period(26)
    versions = dc._versions(DETAIL)
    bill = Bill(
        jurisdiction="us-dc",
        session_name=session.name,
        chamber=Chamber.JOINT,
        number=DETAIL["legislationNumber"],
        source_url=_document_url(DETAIL["legislationNumber"]),
        versions=versions,
    )
    db_path = str(tmp_path / "bills.sqlite")
    with closing(sqlite3.connect(db_path)) as conn:
        for migration in (
            "001_init.sql",
            "004_encodings_and_citations.sql",
            "063_bill_version_document_roles.sql",
        ):
            conn.executescript((MIGRATIONS / migration).read_text())
    write(ScrapeResult(jurisdiction="us-dc", session=session, bills=[bill]), db_path)

    urls = {version.label: version.source_url for version in versions}
    missing = SimpleNamespace(status_code=404, content=b"")
    documents = {
        urls["SignedEnacted"]: missing,
        urls["DC Register"]: missing,
        urls["B26-0001_Memorandum"]: SimpleNamespace(
            status_code=200, content=_pdf_body(OTHER_TEXT)
        ),
        urls["Enrollment"]: SimpleNamespace(
            status_code=200, content=_pdf_body(SELECTED_TEXT)
        )
        if enrollment_available
        else missing,
        urls["legislation text"]: SimpleNamespace(
            status_code=200,
            content=_pdf_body("This measure shall take effect on March 1, 2027."),
        )
        if enrollment_available
        else missing,
    }
    http = Mock()
    http.get.side_effect = documents.__getitem__
    monkeypatch.setattr(text_fetcher, "RateLimitedClient", lambda **kwargs: http)
    monkeypatch.setattr(
        diff_precompute,
        "fetch_corpus",
        Mock(
            side_effect=AssertionError("Date-only text should not contact the corpus")
        ),
    )

    counts = text_fetcher.fetch_for_jurisdiction("us-dc", db_path=db_path)
    diff_precompute.precompute_all(db_path=db_path, jurisdiction="us-dc")

    with connect(db_path) as conn:
        rows = conn.execute("SELECT version_label, text FROM bill_texts").fetchall()
        stored_bill = conn.execute("SELECT diffs FROM bills").fetchone()
    requests = [request.args[0] for request in http.get.call_args_list]
    date = json.loads(stored_bill["diffs"])["statutory_effective_from"]
    if enrollment_available:
        assert [tuple(row) for row in rows] == [("Enrollment", SELECTED_TEXT)]
        assert date == "2027-02-01"
        assert counts["fetched"] == 1
        assert requests == [urls["SignedEnacted"], urls["Enrollment"]]
    else:
        assert rows == []
        assert date is None
        assert counts["skipped"] == 1
        assert requests == [
            urls["SignedEnacted"],
            urls["Enrollment"],
            urls["legislation text"],
        ]
