"""Exercise fallback and recovery for synthetic federal bill editions."""

import hashlib
import json
import sqlite3
import uuid
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call

import httpx
import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from axiom_bills._common import diff_precompute, supabase_sync
from axiom_bills._common.db import connect

from . import test_version_selection

text_fetcher = test_version_selection.text_fetcher
HTML_LABEL = "enrolled-bill-html"
PDF_LABEL = "public-law-pdf"
HTML_URL = f"https://bills.example.invalid/{HTML_LABEL}"
PDF_URL = f"https://bills.example.invalid/{PDF_LABEL}"
HTML_TEXT = "This measure shall take effect on February 1, 2027."
PDF_TEXT = "This measure shall take effect on January 1, 2027."
RECOVERED_PDF_TEXT = f"{PDF_TEXT} This is the latest public-law text."
HTML_BODY = f"<p>{HTML_TEXT}</p>".encode()
PDF_BODY = b"extractable PDF"
RECOVERED_PDF_BODY = b"revised extractable PDF"


@pytest.fixture
def federal_bill_db(tmp_path, monkeypatch):
    _block_corpus_access(monkeypatch)
    return _create_bill_db(tmp_path / "bills.sqlite")


def _create_bill_db(
    path,
    *,
    bill_id="bill",
    session_id="session",
    session_name="test",
    jurisdiction="us",
    chamber="lower",
):
    db_path = str(path)
    with closing(sqlite3.connect(db_path)) as conn:
        for migration in ("001_init.sql", "004_encodings_and_citations.sql"):
            conn.executescript(
                (test_version_selection.MIGRATIONS / migration).read_text()
            )
    with connect(db_path) as conn:
        conn.execute(
            "INSERT INTO sessions (id, jurisdiction, name) VALUES (?, ?, ?)",
            (session_id, jurisdiction, session_name),
        )
        number = "S1" if chamber == "upper" else "HR1"
        conn.execute(
            "INSERT INTO bills (id, jurisdiction, session_id, chamber, number, source_url)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (bill_id, jurisdiction, session_id, chamber, number, HTML_URL),
        )
        conn.executemany(
            "INSERT INTO bill_versions (id, bill_id, label, source_url, format)"
            " VALUES (?, ?, ?, ?, ?)",
            [
                (HTML_LABEL, bill_id, HTML_LABEL, HTML_URL, "html"),
                (PDF_LABEL, bill_id, PDF_LABEL, PDF_URL, "pdf"),
            ],
        )
    return db_path


def _block_corpus_access(monkeypatch):
    monkeypatch.setattr(
        diff_precompute,
        "fetch_corpus",
        Mock(
            side_effect=AssertionError("Date-only text should not contact the corpus")
        ),
    )


@pytest.fixture
def http(text_fetcher, monkeypatch):
    client = Mock()
    monkeypatch.setattr(text_fetcher, "RateLimitedClient", lambda **kwargs: client)
    conversions = {
        ("html", HTML_BODY): HTML_TEXT,
        ("pdf", PDF_BODY): PDF_TEXT,
        ("pdf", RECOVERED_PDF_BODY): RECOVERED_PDF_TEXT,
    }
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


def test_state_fetch_reraises_document_conversion_error(
    tmp_path, text_fetcher, http, monkeypatch
):
    db_path = _create_bill_db(tmp_path / "bills.sqlite", jurisdiction="us-ny")
    http.get.return_value = httpx.Response(200, content=HTML_BODY)
    error = ValueError("state document conversion failed")
    convert = Mock(side_effect=error)
    monkeypatch.setattr(text_fetcher, "_to_text", convert)

    # On f136d678, the conversion error propagates and leaves the cache empty.
    with pytest.raises(ValueError) as caught:
        text_fetcher.fetch_for_jurisdiction("us-ny", db_path=db_path)

    assert caught.value is error
    http.get.assert_called_once_with(HTML_URL)
    convert.assert_called_once_with("html", HTML_BODY)
    http.close.assert_called_once_with()
    with connect(db_path) as conn:
        assert conn.execute("SELECT * FROM bill_texts").fetchall() == []


@pytest.fixture
def remote_tables(monkeypatch):
    tables = defaultdict(dict)

    def respond(request):
        rows = tables[request.url.path.rsplit("/", 1)[-1]]
        params = request.url.params
        if request.method == "POST":
            key_columns = params["on_conflict"].split(",")
            keep_stored = "resolution=ignore-duplicates" in request.headers.get("Prefer", "")
            for row in json.loads(request.content):
                key = tuple(row[column] for column in key_columns)
                if key not in rows:
                    # The column defaults, for a payload that leaves these out.
                    rows[key] = {"id": uuid.uuid4().hex, "ingested_at": "2026-06-02T00:00:00+00:00", **row}
                elif not keep_stored:
                    rows[key].update(row)
            return httpx.Response(201)
        if request.method == "PATCH":
            wanted = {column: query.removeprefix("eq.") for column, query in params.multi_items()}
            for row in rows.values():
                if all(row[column] == value for column, value in wanted.items()):
                    row.update(json.loads(request.content))
            return httpx.Response(204)

        assert request.method == "GET"
        selected = list(rows.values())
        for column, query in params.multi_items():
            if column not in {"select", "order"}:
                assert query.startswith("in.(") and query.endswith(")"), query
                values = query[4:-1].split(",")
                selected = [row for row in selected if row[column] in values]
        columns = params["select"].split(",")
        # Sync reads through to an empty page, so serve the Range asked for.
        start, end = (int(part) for part in request.headers["Range"].split("-"))
        return httpx.Response(
            200, json=[{column: row[column] for column in columns} for row in selected][start:end + 1]
        )

    monkeypatch.setattr(
        supabase_sync,
        "_client",
        lambda: httpx.Client(
            base_url="https://remote.example.invalid",
            transport=httpx.MockTransport(respond),
        ),
    )
    return tables


def test_federal_hydration_requires_same_congress(
    tmp_path, monkeypatch, text_fetcher, http, remote_tables
):
    _block_corpus_access(monkeypatch)

    @settings(max_examples=30, database=None, deadline=None)
    @example(local_congress=120, remote_congress=119)
    @example(local_congress=119, remote_congress=119)
    @given(
        local_congress=st.integers(min_value=100, max_value=150),
        remote_congress=st.integers(min_value=100, max_value=150),
    )
    def check(local_congress, remote_congress):
        remote_tables.clear()
        with TemporaryDirectory(dir=tmp_path) as directory:
            previous = _create_bill_db(
                Path(directory) / "previous.sqlite",
                bill_id="remote-bill",
                session_id="remote-session",
                session_name=f"{remote_congress}th Congress",
            )
            http.get.side_effect = [httpx.Response(200, content=PDF_BODY)]
            text_fetcher.fetch_for_jurisdiction("us", db_path=previous)
            supabase_sync.sync(previous)

            current = _create_bill_db(
                Path(directory) / "current.sqlite",
                session_name=f"{local_congress}th Congress",
            )
            with connect(current) as conn:
                conn.execute("DELETE FROM bill_versions WHERE label = ?", (PDF_LABEL,))
            http.get.side_effect = [httpx.Response(200, content=HTML_BODY)]
            text_fetcher.fetch_for_jurisdiction("us", db_path=current)
            diff_precompute.precompute_all(db_path=current, jurisdiction="us")

            supabase_sync.hydrate_stored_sections(current)

            with connect(current) as conn:
                diffs = json.loads(
                    conn.execute("SELECT diffs FROM bills").fetchone()[0]
                )
            if local_congress == remote_congress:
                expected_date, expected_text = "2027-01-01", PDF_TEXT
            else:
                expected_date, expected_text = "2027-02-01", HTML_TEXT
            assert diffs["statutory_effective_from"] == expected_date
            assert (
                diffs["source_text_sha256"]
                == hashlib.sha256(expected_text.encode()).hexdigest()
            )

    check()


def test_federal_refresh_preserves_public_law_during_pdf_outage(
    tmp_path, monkeypatch, text_fetcher, http, remote_tables
):
    _block_corpus_access(monkeypatch)

    def refresh(
        run,
        responses,
        requested_urls,
        *,
        remote_bill_id="bill-initial",
        advertise_pdf=True,
    ):
        # Each refresh has fresh SQLite and new local bill and session IDs.
        db_path = _create_bill_db(
            tmp_path / f"{run}.sqlite",
            bill_id=f"bill-{run}",
            session_id=f"session-{run}",
        )
        if not advertise_pdf:
            with connect(db_path) as conn:
                conn.execute("DELETE FROM bill_versions WHERE label = ?", (PDF_LABEL,))
        http.reset_mock()
        http.get.side_effect = responses
        text_fetcher.fetch_for_jurisdiction("us", db_path=db_path)
        assert http.get.call_args_list == [call(url) for url in requested_urls]

        diff_precompute.precompute_all(db_path=db_path, jurisdiction="us")
        supabase_sync.hydrate_stored_sections(db_path)
        with connect(db_path) as conn:
            diffs = json.loads(conn.execute("SELECT diffs FROM bills").fetchone()[0])

        supabase_sync.sync(db_path)
        (remote_bill,) = remote_tables["bills"].values()
        assert remote_bill["id"] == remote_bill_id
        assert remote_bill["diffs"] == diffs
        remote_texts = {
            row["version_label"]: row["text"]
            for row in remote_tables["bill_texts"].values()
        }
        return diffs, remote_texts

    diffs, remote_texts = refresh(
        "initial", [httpx.Response(200, content=PDF_BODY)], [PDF_URL]
    )
    assert diffs["statutory_effective_from"] == "2027-01-01"
    assert remote_texts == {PDF_LABEL: PDF_TEXT}

    diffs, remote_texts = refresh(
        "outage",
        [httpx.Response(404), httpx.Response(200, content=HTML_BODY)],
        [PDF_URL, HTML_URL],
    )
    assert remote_texts == {PDF_LABEL: PDF_TEXT, HTML_LABEL: HTML_TEXT}
    assert diffs["statutory_effective_from"] == "2027-01-01"
    assert diffs["source_text_sha256"] == hashlib.sha256(PDF_TEXT.encode()).hexdigest()

    diffs, remote_texts = refresh(
        "missing-listing",
        [httpx.Response(200, content=HTML_BODY)],
        [HTML_URL],
        advertise_pdf=False,
    )
    assert diffs["statutory_effective_from"] == "2027-01-01"
    assert diffs["source_text_sha256"] == hashlib.sha256(PDF_TEXT.encode()).hexdigest()

    diffs, remote_texts = refresh(
        "recovery", [httpx.Response(200, content=RECOVERED_PDF_BODY)], [PDF_URL]
    )
    assert diffs["statutory_effective_from"] == "2027-01-01"
    assert remote_texts == {PDF_LABEL: RECOVERED_PDF_TEXT, HTML_LABEL: HTML_TEXT}
    assert (
        diffs["source_text_sha256"]
        == hashlib.sha256(RECOVERED_PDF_TEXT.encode()).hexdigest()
    )

    remote_tables.clear()
    diffs, remote_texts = refresh(
        "cold-outage",
        [httpx.Response(404), httpx.Response(200, content=HTML_BODY)],
        [PDF_URL, HTML_URL],
        remote_bill_id="bill-cold-outage",
    )
    assert diffs["statutory_effective_from"] == "2027-02-01"
    assert remote_texts == {HTML_LABEL: HTML_TEXT}


@pytest.mark.parametrize(
    ("jurisdiction", "chamber", "local_label", "remote_label"),
    [
        pytest.param("us", "lower", HTML_LABEL, HTML_LABEL, id="equal-federal-rank"),
        pytest.param(
            "us", "lower", HTML_LABEL, "introduced-in-house-html", id="lower-federal-rank"
        ),
        pytest.param(
            "us", "lower", "reported-in-senate-html", "engrossed-in-house-pdf",
            id="keep-senate-report",
        ),
        pytest.param(
            "us", "upper", "reported-in-house-html", "engrossed-in-senate-pdf",
            id="keep-house-report",
        ),
        pytest.param(
            "us", "joint", "engrossed-in-house-html", "reported-in-senate-pdf",
            id="joint-keeps-default-order",
        ),
        pytest.param("us-dc", "lower", HTML_LABEL, PDF_LABEL, id="dc-with-cached-text"),
        pytest.param("us-dc", "lower", None, PDF_LABEL, id="dc-without-cached-text"),
    ],
)
def test_hydration_keeps_local_diffs_without_higher_federal_edition(
    tmp_path, monkeypatch, remote_tables, jurisdiction, chamber, local_label, remote_label
):
    _block_corpus_access(monkeypatch)
    previous = _create_bill_db(
        tmp_path / "previous.sqlite",
        bill_id="remote-bill",
        session_id="remote-session",
        jurisdiction=jurisdiction,
        chamber=chamber,
    )
    current = _create_bill_db(
        tmp_path / "current.sqlite", jurisdiction=jurisdiction, chamber=chamber
    )

    for db_path, label, text in (
        (previous, remote_label, PDF_TEXT),
        (current, local_label, HTML_TEXT),
    ):
        if label is not None:
            with connect(db_path) as conn:
                conn.execute(
                    "INSERT INTO bill_texts (id, bill_id, version_label, source_url,"
                    " format, text, text_sha256)"
                    " SELECT ?, id, ?, ?, ?, ?, ? FROM bills",
                    (
                        label,
                        label,
                        f"https://bills.example.invalid/{label}",
                        label.rsplit("-", 1)[1],
                        text,
                        hashlib.sha256(text.encode()).hexdigest(),
                    ),
                )

    supabase_sync.sync(previous)
    diff_precompute.precompute_all(db_path=current, jurisdiction=jurisdiction)
    with connect(current) as conn:
        before = conn.execute("SELECT diffs FROM bills").fetchone()[0]
    if jurisdiction == "us":
        assert json.loads(before)["source_text_sha256"] == hashlib.sha256(
            HTML_TEXT.encode()
        ).hexdigest()

    counts = supabase_sync.hydrate_stored_sections(current)

    assert counts["bills_hydrated"] == 0
    if jurisdiction == "us-dc":
        assert counts["candidates"] == 0
    with connect(current) as conn:
        assert conn.execute("SELECT diffs FROM bills").fetchone()[0] == before
