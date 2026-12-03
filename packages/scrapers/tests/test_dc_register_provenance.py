"""Keep D.C. Register notices out of legislative text fallback."""

import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from unittest.mock import Mock

import httpx
import pytest
from axiom_bills._common import diff_precompute
from axiom_bills._common.db import connect, write
from axiom_bills._common.models import Bill, BillVersion, Chamber, ScrapeResult
from hypothesis import given
from hypothesis import strategies as st

from tests.fixtures.dc_bill_detail import DETAIL

from . import test_version_selection

text_fetcher = test_version_selection.text_fetcher


@pytest.fixture(scope="module")
def dc_scraper():
    with pytest.MonkeyPatch.context() as imports:
        return test_version_selection._load_with_unused_parser(
            "axiom_bills.jurisdictions.us_dc.bill.scrape", imports
        )


@pytest.mark.parametrize("rescrape", [False, True], ids=["fresh", "rescrape"])
def test_duplicate_register_notice_never_used_as_fallback(
    dc_scraper, text_fetcher, tmp_path, monkeypatch, rescrape
):
    detail = deepcopy(DETAIL)
    published = next(
        row for row in detail["legislationHistory"] if row["type"] == "ActPublished"
    )
    notice_url = published["data"]["dCRegisterURL"]
    published["actionURL"] = notice_url
    db_path = str(tmp_path / "bills.sqlite")
    with closing(sqlite3.connect(db_path)) as conn:
        for migration in (
            "001_init.sql",
            "004_encodings_and_citations.sql",
            "063_bill_version_document_roles.sql",
        ):
            conn.executescript(
                (test_version_selection.MIGRATIONS / migration).read_text()
            )

    session = dc_scraper.session_for_period(26)
    bill = Bill(
        jurisdiction="us-dc",
        session_name=session.name,
        chamber=Chamber.JOINT,
        number=detail["legislationNumber"],
        source_url=f"{dc_scraper.ROOT}/Legislation/{detail['legislationNumber']}",
        versions=[
            BillVersion(
                label="ActPublished",
                source_url=notice_url,
                format="html",
                is_bill_text=True,
            )
        ],
    )
    scrape = ScrapeResult(jurisdiction="us-dc", session=session, bills=[bill])
    if rescrape:
        write(scrape, db_path)
    bill.versions = dc_scraper._versions(detail)
    write(scrape, db_path)

    notice_body = b"This measure shall take effect on January 1, 2027."
    http = Mock()
    http.get.side_effect = lambda url: (
        httpx.Response(200, content=notice_body)
        if url == notice_url
        else httpx.Response(404)
    )
    monkeypatch.setattr(text_fetcher, "RateLimitedClient", lambda **kwargs: http)
    monkeypatch.setattr(text_fetcher, "_to_text", lambda format_, body: body.decode())

    counts = text_fetcher.fetch_for_jurisdiction("us-dc", db_path=db_path)
    diff_precompute.precompute_all(db_path=db_path, jurisdiction="us-dc")

    with connect(db_path) as conn:
        payload = json.loads(conn.execute("SELECT diffs FROM bills").fetchone()[0])
        assert payload["statutory_effective_from"] is None
        assert payload["source_text_sha256"] is None
        assert conn.execute("SELECT count(*) FROM bill_texts").fetchone()[0] == 0
    assert counts["skipped"] == 1
    assert notice_url not in [request.args[0] for request in http.get.call_args_list]


@given(
    notice_id=st.integers(min_value=1),
    duplicate_field=st.sampled_from(
        ("actionURL", "documentURL", "documentUrl", "legislationTextUrl")
    ),
    register_first=st.booleans(),
    relative=st.booleans(),
)
def test_register_role_takes_precedence_over_duplicate_document_fields(
    dc_scraper, notice_id, duplicate_field, register_first, relative
):
    notice_path = f"/documents/{notice_id}.html"
    notice_url = f"{dc_scraper.ROOT}{notice_path}"
    duplicate = notice_path if relative else notice_url
    alias_row = {"type": "ActPublished"}
    register_row = {"data": {"dCRegisterURL": notice_url}}
    history = [register_row, alias_row] if register_first else [alias_row, register_row]
    history.append({"type": "SignedEnacted", "actionURL": "/signed-act.pdf"})
    detail = {"legislationHistory": history}

    if duplicate_field == "actionURL":
        alias_row["actionURL"] = duplicate
    elif duplicate_field == "documentURL":
        alias_row["data"] = {"documentURL": duplicate}
    elif duplicate_field == "documentUrl":
        alias_row["data"] = {"meetingActions": [{"documentUrl": duplicate}]}
    else:
        detail["legislationTextUrl"] = duplicate

    versions = dc_scraper._versions(detail)

    assert [
        version.is_bill_text for version in versions if version.source_url == notice_url
    ] == [False]
    assert [
        version.is_bill_text for version in versions if version.label == "SignedEnacted"
    ] == [True]
