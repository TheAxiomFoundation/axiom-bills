"""Exercise legislative-stage selection through both consumers of stored labels."""

import hashlib
import sqlite3
import sys
from contextlib import closing
from importlib import import_module
from importlib.util import find_spec, module_from_spec
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

from axiom_bills._common import diff_precompute
from axiom_bills._common.db import connect
from axiom_bills._common.models import BillVersion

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
            ("us", "HR1", "enrolled-bill-html", "public-law-html"),
            id="public-law",
        ),
    ]
)
def bill_editions(tmp_path, request):
    jurisdiction, bill_number, other_label, selected_label = request.param
    other, selected = [
        BillVersion(label=label, source_url=_document_url(label), format="html")
        for label in (other_label, selected_label)
    ]
    db_path = _bill_db(tmp_path, jurisdiction, bill_number, "lower", (other, selected))
    return db_path, jurisdiction, other, selected


def _bill_db(tmp_path, jurisdiction, bill_number, chamber, versions):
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
            " VALUES ('bill', ?, 'session', ?, ?, ?)",
            (jurisdiction, chamber, bill_number, _document_url(bill_number)),
        )
        conn.executemany(
            "INSERT INTO bill_versions (id, bill_id, label, source_url, format)"
            " VALUES (?, 'bill', ?, ?, ?)",
            [(v.label, v.label, v.source_url, v.format) for v in versions],
        )
    return db_path


@pytest.fixture
def text_fetcher(monkeypatch):
    name = "axiom_bills._common.text_fetcher"
    if find_spec("selectolax") is not None:
        return import_module(name)

    # These tests stub text conversion. Keep the unused parser stand-in local
    # to module loading.
    parser = ModuleType("selectolax.parser")
    parser.HTMLParser = None
    spec = find_spec(name)
    module = module_from_spec(spec)
    with monkeypatch.context() as imports:
        imports.setitem(sys.modules, "selectolax.parser", parser)
        spec.loader.exec_module(module)
    return module


def test_fetch_picks_legislative_edition(bill_editions, text_fetcher, monkeypatch):
    db_path, jurisdiction, other, selected = bill_editions
    documents = {
        other.source_url: OTHER_TEXT.encode(),
        selected.source_url: SELECTED_TEXT.encode(),
    }
    _assert_fetch(text_fetcher, monkeypatch, db_path, jurisdiction, documents, selected)


def _assert_fetch(text_fetcher, monkeypatch, db_path, jurisdiction, documents, selected):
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
    db_path, _, other, selected = bill_editions

    editions = [
        (other, OTHER_TEXT, "2026-10-01 00:00:00"),
        (selected, SELECTED_TEXT, "2026-10-02 00:00:00"),
    ]
    _assert_diff(monkeypatch, db_path, editions)


def _assert_diff(monkeypatch, db_path, editions):
    def unexpected_corpus(*args, **kwargs):
        pytest.fail("Edition selection should not contact the corpus")

    monkeypatch.setattr(diff_precompute, "fetch_corpus", unexpected_corpus)

    with connect(db_path) as conn:
        for version, text, fetched_at in editions:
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


@pytest.fixture(params=[False, True], ids=["display", "stored"])
def stored_labels(request):
    return request.param


@pytest.fixture(params=[False, True], ids=["forward", "reverse"])
def reverse_order(request):
    return request.param


@pytest.fixture(
    params=[
        ("lower", "Referred in Senate"),
        ("upper", "Referred in House"),
        ("lower", "Received in Senate"),
        ("lower", "Held at Desk Senate"),
    ],
    ids=["senate-referral", "house-referral", "senate-receipt", "senate-hold"],
)
def cross_chamber_editions(tmp_path, request, stored_labels, reverse_order):
    origin, intermediate = request.param
    if origin == "lower":
        number, first, second = "HR1", "House", "Senate"
    else:
        number, first, second = "S1", "Senate", "House"

    def version(label, fmt):
        if stored_labels:
            label = label.lower().replace(" ", "-") + "-" + fmt
        return BillVersion(label=label, source_url=_document_url(label), format=fmt)

    # Give the earlier editions both the preferred formats and newer fetch times.
    report = version(f"Reported in {second}", "pdf")
    editions = [
        (version(f"Engrossed in {first}", "html"), OTHER_TEXT, "2026-10-03"),
        (version(intermediate, "xml"), "Effective March 1, 2027.", "2026-10-02"),
        (report, SELECTED_TEXT, "2026-10-01"),
    ]
    if reverse_order:
        editions.reverse()
    db_path = _bill_db(tmp_path, "us", number, origin, [v for v, _, _ in editions])
    return db_path, editions, report


def test_cross_chamber_fetch(cross_chamber_editions, text_fetcher, monkeypatch):
    db_path, editions, report = cross_chamber_editions
    documents = {v.source_url: text.encode() for v, text, _ in editions}
    _assert_fetch(text_fetcher, monkeypatch, db_path, "us", documents, report)


def test_cross_chamber_diff(cross_chamber_editions, monkeypatch):
    db_path, editions, _ = cross_chamber_editions
    _assert_diff(monkeypatch, db_path, editions)


@pytest.fixture(params=[("lower", "HR1", "Senate"), ("upper", "S1", "House")])
def later_editions(tmp_path, request, later_label):
    origin, number, second = request.param
    report = BillVersion(
        label=f"Reported in {second}", source_url=_document_url("report"), format="html"
    )
    later = BillVersion(
        label=later_label, source_url=_document_url("later"), format="pdf"
    )
    db_path = _bill_db(tmp_path, "us", number, origin, [report, later])
    return db_path, report, later


@pytest.fixture(
    params=[
        "Engrossed Amendment House",
        "Engrossed Amendment Senate",
        "engrossed-amendment-in-house-pdf",
        "engrossed-amendment-in-senate-pdf",
        "Enrolled Bill",
        "Public Law",
    ]
)
def later_label(request):
    return request.param


def test_later_edition_fetch(later_editions, text_fetcher, monkeypatch):
    db_path, report, later = later_editions
    documents = {
        report.source_url: OTHER_TEXT.encode(),
        later.source_url: SELECTED_TEXT.encode(),
    }
    _assert_fetch(text_fetcher, monkeypatch, db_path, "us", documents, later)


def test_later_edition_diff(later_editions, monkeypatch):
    db_path, report, later = later_editions
    editions = [
        (report, OTHER_TEXT, "2026-10-03"),
        (later, SELECTED_TEXT, "2026-10-01"),
    ]
    _assert_diff(monkeypatch, db_path, editions)
