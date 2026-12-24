"""Tests for legislative-stage ranking of bill version labels."""

from __future__ import annotations

from itertools import combinations

import pytest
from hypothesis import given, strategies as st

from axiom_bills._common.version_rank import stage_rank


def test_federal_stage_order():
    labels = [
        "Introduced in House",
        "Referred in Senate",
        "Reported in House",
        "Engrossed in House",
        "Enrolled Bill",
        "Public Law",
    ]
    ranks = [stage_rank(label, jurisdiction="us") for label in labels]
    assert ranks == sorted(ranks), ranks
    assert len(set(ranks)) == len(ranks)


def test_alphabetical_trap():
    """The bug: 'Engrossed in House' < 'Introduced in House'
    alphabetically, so ORDER BY label picked the engrossed text even
    after enrollment — and vice versa for other label pairs."""
    enrolled = stage_rank("Enrolled Bill", jurisdiction="us")
    engrossed = stage_rank("Engrossed in Senate", jurisdiction="us")
    introduced = stage_rank("Introduced in House", jurisdiction="us")
    assert enrolled > engrossed > introduced


def test_unknown_labels_rank_zero():
    assert stage_rank("Some Novel Label", jurisdiction="us") == 0
    assert stage_rank(None, jurisdiction="us") == 0
    assert stage_rank("", jurisdiction="us") == 0


@pytest.mark.parametrize(
    "label",
    [
        "B26-0001_Public_Law_Memorandum",
        "Public_Law_Memorandum.pdf",
        "Placed_on_Calendar_Notice",
        "Committee_Discharged_House_Minutes.html",
    ],
)
def test_edition_phrases_in_attachment_titles_rank_zero(label):
    assert stage_rank(label, jurisdiction="us") == 0


# Baseline ranks from main for the audited stored labels and spelling variants.
_UNCHANGED_RANKS = {
    "SignedEnacted": 85,  # D.C. scraper history fixture
    "additional-sponsors-house-html": 0,
    "as-introduced-html": 10,
    "considered-and-passed-house-html": 55,
    "considered-and-passed-senate-html": 55,
    "engrossed-amendment-house-html": 60,
    "engrossed-amendment-senate-html": 60,
    "engrossed-in-house-html": 60,
    "engrossed-in-house-pdf": 60,
    "engrossed-in-senate-html": 60,
    "enrolled-bill-html": 80,
    "enrolled-html": 80,
    "held-at-desk-senate-html": 0,
    "held-at-desk-senate-pdf": 0,
    "introduced-in-house-html": 10,
    "introduced-in-senate-html": 10,
    "printed-as-passed-html": 55,
    "re-engrossed-pdf": 60,
    "re-enrolled-xml": 80,
    "received-in-senate-html": 0,
    "received-in-senate-xml": 0,
    "reengrossed-pdf": 60,
    "reenrolled": 80,
    "reenrolled-xml": 80,
    "referred-in-house-html": 20,
    "referred-in-senate-html": 20,
    "referred-to-committee-house-html": 20,
    "referred-to-committee-senate-html": 20,
    "reported-in-house-html": 40,
    "reported-in-senate-html": 40,
    "reported-to-senate-html": 40,
    "sponsor-change-html": 0,
    "version-A": 0,
    "version-B": 0,
    "version-original": 0,
}


# Each exception lists the rank on main and the intended rank on this branch.
# A pair can change order only when these exact overrides imply it.
_RANK_CHANGES = {
    # Match existing phrases through separators and before format suffixes.
    "placed-on-calendar-html": (0, 30),
    "placed-on-calendar-senate-html": (0, 30),
    "public-law-html": (0, 90),
    "public_law.xml": (0, 90),
    "statutes-at-large-(public-law)-html": (0, 90),
    # Recognize laws and published concurrent resolutions.
    "private-law-html": (0, 90),
    "private-law-pdf": (0, 90),
    "statutes-at-large-(private-law)-html": (0, 90),
    "statutes-at-large-(concurrent-resolution)-html": (0, 90),
    "statutes-at-large-(concurrent-resolution)-pdf": (0, 90),
    # Recognize documented committee and floor stages.
    "reference-change-house-html": (0, 20),
    "reference-change-senate-html": (0, 20),
    "referral-instructions-house-html": (0, 20),
    "referral-instructions-house-xml": (0, 20),
    "amendment-ordered-to-be-printed-html": (0, 25),
    "amendment-ordered-to-be-printed-pdf": (0, 25),
    "committee-discharged-house-html": (0, 40),
    "committee-discharged-house-xml": (0, 40),
    "committee-discharged-senate-html": (0, 40),
    "failed-passage-house-html": (0, 50),
    "failed-passage-senate-html": (0, 50),
    "indefinitely-postponed-(house)-html": (0, 50),
    "indefinitely-postponed-(house)-pdf": (0, 50),
    "indefinitely-postponed-senate-html": (0, 50),
    "laid-on-table-in-house-html": (0, 50),
    "laid-on-table-in-senate-html": (0, 50),
    "laid-on-table-in-senate-xml": (0, 50),
    "agreed-to-house-html": (0, 55),
    "agreed-to-senate-html": (0, 55),
    "public-print-html": (0, 55),
    "public-print-xml": (0, 55),
    # Recognize versions recording return to a chamber.
    "returned-to-the-house-by-unanimous-consent-html": (0, 75),
    "returned-to-house-by-unanimous-consent-html": (0, 75),
    # An embedded substring does not make an unknown label a report.
    "unreported-html": (40, 0),
}

_MAIN_STORED_RANKS = _UNCHANGED_RANKS | {
    label: before for label, (before, _) in _RANK_CHANGES.items()
}
_EXPECTED_STORED_RANKS = _MAIN_STORED_RANKS | {
    label: after for label, (_, after) in _RANK_CHANGES.items()
}


def _rank_audited_label(label):
    jurisdiction = "us-dc" if label == "SignedEnacted" else "us"
    return stage_rank(label, jurisdiction=jurisdiction)


@pytest.mark.parametrize(("label", "rank"), _EXPECTED_STORED_RANKS.items())
def test_stored_label_rank(label, rank):
    assert _rank_audited_label(label) == rank


def test_stored_label_pair_order():
    """Keep main's pairwise order, including ties, subject to _RANK_CHANGES."""
    actual_ranks = {label: _rank_audited_label(label) for label in _MAIN_STORED_RANKS}
    for left, right in combinations(_MAIN_STORED_RANKS, 2):
        expected_left = _EXPECTED_STORED_RANKS[left]
        expected_right = _EXPECTED_STORED_RANKS[right]
        actual_left = actual_ranks[left]
        actual_right = actual_ranks[right]
        expected_order = (expected_left > expected_right) - (
            expected_left < expected_right
        )
        actual_order = (actual_left > actual_right) - (actual_left < actual_right)
        assert actual_order == expected_order, (left, right)


@pytest.mark.parametrize("chamber", ["house", "senate"])
def test_stored_referral_precedes_report(chamber):
    assert stage_rank(f"referred-in-{chamber}-html", jurisdiction="us") < stage_rank(
        f"reported-in-{chamber}-html", jurisdiction="us"
    )


@pytest.mark.parametrize(
    ("origin", "first", "second"),
    [("lower", "House", "Senate"), ("upper", "Senate", "House")],
)
@given(
    separator=st.sampled_from([" ", "-", "_"]),
    suffix=st.sampled_from(["", "-html", ".pdf", "_xml", "-txt"]),
)
def test_federal_chamber_order(origin, first, second, separator, suffix):
    labels = [
        f"Reported in {first}",
        f"Engrossed in {first}",
        f"Reported in {second}",
        f"Engrossed Amendment {second}",
        "Enrolled Bill",
        "Public Law",
    ]
    ranks = [
        stage_rank(
            label.replace(" ", separator) + suffix,
            jurisdiction="us",
            origin_chamber=origin,
        )
        for label in labels
    ]
    assert ranks == sorted(set(ranks))
    assert stage_rank(
        f"Reported to {second}", jurisdiction="us", origin_chamber=origin
    ) == ranks[2]
    assert stage_rank(
        f"Engrossed Amendment in {second}", jurisdiction="us", origin_chamber=origin
    ) == ranks[3]


@pytest.mark.parametrize("origin", [None, "", "joint", "executive", "unknown"])
def test_unrecognized_origin_keeps_federal_ranks(origin):
    for label in _EXPECTED_STORED_RANKS:
        assert stage_rank(label, jurisdiction="us", origin_chamber=origin) == stage_rank(
            label, jurisdiction="us"
        )


@pytest.mark.parametrize("origin", ["lower", "upper"])
def test_origin_does_not_reinterpret_other_labels(origin):
    for label in ("Unknown", "Unreported in Senate", "Reported in House Memorandum"):
        assert stage_rank(label, jurisdiction="us", origin_chamber=origin) == stage_rank(
            label, jurisdiction="us"
        )
    for label in ("Reported in House", "Reported in Senate", "Engrossed Amendment Senate"):
        assert stage_rank(label, jurisdiction="us-ny", origin_chamber=origin) == stage_rank(
            label, jurisdiction="us-ny"
        )


def test_new_york_amendments_rank_by_letter_after_the_original():
    labels = ["version-original", "version-A", "version-B", "version-C", "version-Z"]
    ranks = [stage_rank(label, jurisdiction="us-ny") for label in labels]
    assert ranks == sorted(set(ranks))


@pytest.mark.parametrize("jurisdiction", ["us", "us-ca", "us-dc", None])
def test_new_york_labels_rank_zero_elsewhere(jurisdiction):
    for label in ("version-original", "version-A", "version-B"):
        assert stage_rank(label, jurisdiction=jurisdiction) == 0
