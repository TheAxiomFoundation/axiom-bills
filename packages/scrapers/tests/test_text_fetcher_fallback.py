"""Exercise fallback and recovery for synthetic federal bill editions."""

import json
import sqlite3
from contextlib import closing
from unittest.mock import Mock, call

import httpx
import pytest
from axiom_bills._common import diff_precompute
from axiom_bills._common.db import connect

from . import test_version_selection

text_fetcher = test_version_selection.text_fetcher
HTML_LABEL = "enrolled-bill-html"
PDF_LABEL = "public-law-pdf"
HTML_URL = f"https://bills.example.invalid/{HTML_LABEL}"
PDF_URL = f"https://bills.example.invalid/{PDF_LABEL}"
HTML_TEXT = "This measure shall take effect on February 1, 2027."
PDF_TEXT = "This measure shall take effect on January 1, 2027."
HTML_BODY = f"<p>{HTML_TEXT}</p>".encode()
PDF_BODY = b"extractable PDF"


@pytest.fixture
def federal_bill_db(tmp_path, monkeypatch):
    db_path = str(tmp_path / "bills.sqlite")
    with closing(sqlite3.connect(db_path)) as conn:
        for migration in ("001_init.sql", "004_encodings_and_citations.sql"):
            conn.executescript(
                (test_version_selection.MIGRATIONS / migration).read_text()
            )
    with connect(db_path) as conn:
        conn.execute(
            "INSERT INTO sessions (id, jurisdiction, name) VALUES ('session', 'us', 'test')"
        )
        conn.execute(
            "INSERT INTO bills (id, jurisdiction, session_id, chamber, number, source_url)"
            " VALUES ('bill', 'us', 'session', 'lower', 'HR1', ?)",
            (HTML_URL,),
        )
        conn.executemany(
            "INSERT INTO bill_versions (id, bill_id, label, source_url, format)"
            " VALUES (?, 'bill', ?, ?, ?)",
            [
                (HTML_LABEL, HTML_LABEL, HTML_URL, "html"),
                (PDF_LABEL, PDF_LABEL, PDF_URL, "pdf"),
            ],
        )
    monkeypatch.setattr(
        diff_precompute,
        "fetch_corpus",
        Mock(
            side_effect=AssertionError("Date-only text should not contact the corpus")
        ),
    )
    return db_path


@pytest.fixture
def http(text_fetcher, monkeypatch):
    client = Mock()
    monkeypatch.setattr(text_fetcher, "RateLimitedClient", lambda **kwargs: client)
    conversions = {("html", HTML_BODY): HTML_TEXT, ("pdf", PDF_BODY): PDF_TEXT}
    monkeypatch.setattr(
        text_fetcher, "_to_text", lambda format_, body: conversions.get((format_, body))
    )
    return client


def _assert_stored_bill(db_path, *, texts, effective_date):
    diff_precompute.precompute_all(db_path=db_path, jurisdiction="us")
    with connect(db_path) as conn:
        rows = conn.execute(
            "SELECT version_label, text FROM bill_texts WHERE bill_id = 'bill'"
        )
        assert dict(rows) == texts
        bill = conn.execute("SELECT diffs FROM bills WHERE id = 'bill'").fetchone()
    assert json.loads(bill["diffs"])["statutory_effective_from"] == effective_date


@pytest.mark.parametrize(
    "pdf_failure",
    [
        pytest.param(httpx.Response(404), id="pdf-404"),
        pytest.param(
            httpx.ConnectError("PDF host unavailable"), id="pdf-transport-error"
        ),
        pytest.param(
            httpx.Response(200, content=b"unextractable PDF"),
            id="pdf-conversion-failure",
        ),
    ],
)
def test_fetch_falls_back_then_prefers_usable_public_law(
    federal_bill_db, text_fetcher, http, pdf_failure
):
    http.get.side_effect = [pdf_failure, httpx.Response(200, content=HTML_BODY)]

    counts = text_fetcher.fetch_for_jurisdiction("us", db_path=federal_bill_db)

    assert counts == {"bills_seen": 1, "versions_seen": 2, "fetched": 1, "skipped": 0}
    assert http.get.call_args_list == [call(PDF_URL), call(HTML_URL)]
    _assert_stored_bill(
        federal_bill_db, texts={HTML_LABEL: HTML_TEXT}, effective_date="2027-02-01"
    )

    http.reset_mock()
    http.get.side_effect = [httpx.Response(200, content=PDF_BODY)]

    counts = text_fetcher.fetch_for_jurisdiction("us", db_path=federal_bill_db)

    assert counts == {"bills_seen": 1, "versions_seen": 2, "fetched": 1, "skipped": 0}
    http.get.assert_called_once_with(PDF_URL)
    _assert_stored_bill(
        federal_bill_db,
        texts={HTML_LABEL: HTML_TEXT, PDF_LABEL: PDF_TEXT},
        effective_date="2027-01-01",
    )


def test_fetch_skips_once_when_all_candidates_fail(federal_bill_db, text_fetcher, http):
    http.get.side_effect = [httpx.Response(404), httpx.Response(404)]

    counts = text_fetcher.fetch_for_jurisdiction("us", db_path=federal_bill_db)

    assert counts == {"bills_seen": 1, "versions_seen": 2, "fetched": 0, "skipped": 1}
    assert http.get.call_args_list == [call(PDF_URL), call(HTML_URL)]
    _assert_stored_bill(federal_bill_db, texts={}, effective_date=None)
