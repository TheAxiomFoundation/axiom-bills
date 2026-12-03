from __future__ import annotations

from axiom_bills._common.models import BillKind, Chamber, NormalizedStatus
from axiom_bills.jurisdictions.us_dc.bill.citations import extract
from axiom_bills.jurisdictions.us_dc.bill.scrape import (
    bill_number_for,
    parse_bill,
    session_for_period,
)

from tests.fixtures.dc_bill_detail import DETAIL


def test_period_and_number_helpers() -> None:
    session = session_for_period(26)

    assert bill_number_for(26, 1) == "B26-0001"
    assert session.name == "Council Period 26 (2025-2026)"
    assert session.start_date.isoformat() == "2025-01-01"
    assert session.end_date.isoformat() == "2026-12-31"


def test_parse_bill_core_fields_actions_and_versions() -> None:
    bill = parse_bill(DETAIL, session=session_for_period(26))

    assert bill.jurisdiction == "us-dc"
    assert bill.number == "B26-0001"
    assert bill.chamber == Chamber.JOINT
    assert bill.sponsors[0].name == "White, Robert C. Jr."
    assert bill.source_url == "https://lims.dccouncil.gov/Legislation/B26-0001"
    assert [action.normalized_status for action in bill.actions] == [
        NormalizedStatus.INTRODUCED,
        NormalizedStatus.IN_COMMITTEE,
        NormalizedStatus.PASSED_CHAMBER,
        NormalizedStatus.ENROLLED,
        NormalizedStatus.SIGNED,
        NormalizedStatus.ENACTED,
    ]
    assert bill.actions[4].chamber == Chamber.EXECUTIVE
    assert [version.label for version in bill.versions] == [
        "legislation text",
        "Enrollment",
        "SignedEnacted",
        "DC Register",
        "B26-0001_Memorandum",
    ]


def test_dc_kind_and_citations() -> None:
    from axiom_bills.jurisdictions.us_dc.bill.kind import classify

    assert (
        classify("Fiscal Year 2027 Budget Support Act of 2026")
        == BillKind.APPROPRIATIONS
    )
    assert extract(
        "Amend D.C. Official Code § 42-3502.08 and D.C. Law 25-50. Act A26-0003 applies."
    ) == [
        ("D.C. Official Code § 42-3502.08", "D.C. Official Code § 42-3502.08"),
        ("D.C. Law 25-50", "D.C. Law 25-50"),
        ("Act A26-0003", "Act A26-0003"),
    ]
