"""New York text comes from the latest amendment, and unreadable formats show up."""

import pytest
from click.testing import CliRunner

from axiom_bills._common import text_fetcher as fetcher_module
from axiom_bills._common.models import BillVersion
from axiom_bills.cli import main

from . import test_version_selection
from .test_version_selection import OTHER_TEXT, SELECTED_TEXT, _assert_fetch, _bill_db

text_fetcher = test_version_selection.text_fetcher
PDF_ROOT = "https://legislation.nysenate.gov/pdf/bills/2025"


def _version(label, print_no, format_="pdf"):
    return BillVersion(label=label, source_url=f"{PDF_ROOT}/{print_no}", format=format_)


def test_fetch_stores_the_latest_new_york_amendment(tmp_path, text_fetcher, monkeypatch):
    latest = _version("version-B", "S1234B")
    versions = [_version("version-A", "S1234A"), latest, _version("version-original", "S1234")]
    db_path = _bill_db(tmp_path, "us-ny", "S1234", "upper", versions)
    documents = {v.source_url: OTHER_TEXT.encode() for v in versions}
    documents[latest.source_url] = SELECTED_TEXT.encode()

    _assert_fetch(text_fetcher, monkeypatch, db_path, "us-ny", documents, latest)


@pytest.mark.parametrize(
    ("formats", "unreadable"),
    [
        pytest.param(("json", "json"), 1, id="all-unreadable"),
        pytest.param(("json", "pdf"), 0, id="readable-download-fails"),
        pytest.param((), 0, id="no-versions"),
    ],
)
def test_unreadable_formats_are_counted_apart_from_other_skips(
    tmp_path, text_fetcher, monkeypatch, formats, unreadable
):
    versions = [
        _version(f"version-{letter}", f"S1234{letter}", format_)
        for letter, format_ in zip("AB", formats)
    ]
    db_path = _bill_db(tmp_path, "us-ny", "S1234", "upper", versions)

    class FailingClient:
        def __init__(self, **kwargs):
            pass

        def get(self, url):
            raise ConnectionError(url)

        def close(self):
            pass

    monkeypatch.setattr(text_fetcher, "RateLimitedClient", FailingClient)

    assert text_fetcher.fetch_for_jurisdiction("us-ny", db_path=db_path) == {
        "bills_seen": 1,
        "versions_seen": len(versions),
        "fetched": 0,
        "skipped": 1 if versions else 0,
        "unreadable_format": unreadable,
    }


def test_the_command_prints_the_unreadable_count(monkeypatch):
    counts = {
        "bills_seen": 9, "versions_seen": 8, "fetched": 2, "skipped": 7, "unreadable_format": 5,
    }
    monkeypatch.setattr(fetcher_module, "fetch_for_jurisdiction", lambda *args, **kwargs: counts)

    result = CliRunner().invoke(main, ["fetch-texts", "-j", "us-ny"])

    assert result.exit_code == 0, result.output
    assert "skipped: 7" in result.output
    assert "unreadable format: 5" in result.output
