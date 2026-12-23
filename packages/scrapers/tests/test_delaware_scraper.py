from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest

from axiom_bills._common.models import Chamber, NormalizedStatus
from axiom_bills.jurisdictions.us_de.bill.scrape import ET, DelawareScraper, parse_feed_item


def test_parse_feed_item_extracts_core_fields() -> None:
    item = {
        "GeneralAssemblySession": 153,
        "Title": "HB 430",
        "LongTitle": "AN ACT TO AMEND TITLE 30 OF THE DELAWARE CODE RELATING TO TAXES.",
        "Synopsis": "This Act changes tax administration.",
        "Link": "https://legis.delaware.gov/BillDetail?legislationId=143349",
        "Actions": [
            (
                NormalizedStatus.INTRODUCED,
                "Introduced",
                datetime.fromisoformat("2026-05-19T12:46:59"),
            )
        ],
    }

    bill = parse_feed_item(item, "153th General Assembly (2025-2026)")

    assert bill is not None
    assert bill.jurisdiction == "us-de"
    assert bill.chamber == Chamber.LOWER
    assert bill.number == "HB430"
    assert bill.title == "AN ACT TO AMEND TITLE 30 OF THE DELAWARE CODE RELATING TO TAXES."
    assert bill.summary == "This Act changes tax administration."
    assert bill.source_url.endswith("legislationId=143349")
    assert bill.actions[0].normalized_status == NormalizedStatus.INTRODUCED


def test_parse_feed_item_handles_senate_bill() -> None:
    item = {
        "GeneralAssemblySession": 153,
        "Title": "SB 326",
        "LongTitle": "AN ACT TO AMEND TITLE 26 OF THE DELAWARE CODE.",
        "Synopsis": "Utility regulation changes.",
        "Link": "https://legis.delaware.gov/BillDetail?legislationId=143336",
        "Actions": [(NormalizedStatus.SIGNED, "Governor signed", None)],
    }

    bill = parse_feed_item(item, "153th General Assembly (2025-2026)")

    assert bill is not None
    assert bill.chamber == Chamber.UPPER
    assert bill.number == "SB326"
    assert bill.actions[0].normalized_status == NormalizedStatus.SIGNED


def test_parse_feed_item_skips_amendment_titles() -> None:
    item = {
        "GeneralAssemblySession": 153,
        "Title": "HA 1 to HB 165",
        "Link": "https://legis.delaware.gov/BillDetail?legislationId=143348",
        "Actions": [],
    }

    assert parse_feed_item(item, "153th General Assembly (2025-2026)") is None


def _scrape(**dates) -> list:
    """The actions of one bill on the feed of introduced ones, dated as given."""
    item = {"GeneralAssemblySession": 154, "Title": "HB 1", "Link": "https://legis.delaware.gov/BillDetail?id=1", **dates}
    scraper = DelawareScraper()
    scraper.http = SimpleNamespace(
        get_json=lambda url: {"Items": [item] if url.endswith("/IntroducedLegislation") else []})
    [bill] = scraper.scrape().bills
    return bill.actions


@pytest.mark.parametrize("dates", [
    {"IntroducedDate": "2026-12-17T14:04:57"},
    {"IntroducedDate": "", "ActionDate": "2026-12-17T14:04:57"},
    # One the scraper can't read doesn't matter beside one it can.
    {"IntroducedDate": "12/17/2026", "Date": "2026-12-17T14:04:57"},
])
def test_an_item_takes_the_first_date_it_gives(dates) -> None:
    [introduced] = _scrape(**dates)
    assert (introduced.occurred_at, introduced.undated) == (datetime(2026, 12, 17, 14, 4, 57, tzinfo=ET), False)


@pytest.mark.parametrize("dates", [{}, {"IntroducedDate": None, "ActionDate": "", "Date": None}])
def test_an_item_with_no_date_is_undated(dates) -> None:
    [introduced] = _scrape(**dates)
    assert introduced.undated


@pytest.mark.parametrize("raw", ["12/17/2026", "/Date(1797534297000)/", "soon"])
def test_a_date_the_scraper_cannot_read_stops_it(raw) -> None:
    with pytest.raises(ValueError, match="can't read a date Delaware gives HB 1: ActionDate") as stopped:
        _scrape(IntroducedDate="", ActionDate=raw)
    assert repr(raw) in str(stopped.value)
