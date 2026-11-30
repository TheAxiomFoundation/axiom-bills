"""Tests for legislative-stage ranking of bill version labels."""

from __future__ import annotations

import pytest

from axiom_bills._common.version_rank import stage_rank


def test_federal_stage_order():
    labels = [
        "Introduced in House",
        "Referred to Committee House",
        "Reported in House",
        "Engrossed in House",
        "Referred in Senate",
        "Enrolled Bill",
        "Public Law",
    ]
    ranks = [stage_rank(x) for x in labels]
    assert ranks == sorted(ranks), ranks
    assert len(set(ranks)) == len(ranks)


def test_alphabetical_trap():
    """The bug: 'Engrossed in House' < 'Introduced in House'
    alphabetically, so ORDER BY label picked the engrossed text even
    after enrollment — and vice versa for other label pairs."""
    assert stage_rank("Enrolled Bill") > stage_rank("Engrossed in Senate")
    assert stage_rank("Engrossed in Senate") > stage_rank("Introduced in House")


def test_unknown_labels_rank_zero():
    assert stage_rank("Some Novel Label") == 0
    assert stage_rank(None) == 0
    assert stage_rank("") == 0


@pytest.mark.parametrize(
    ("label", "rank"),
    [
        ("as-introduced-html", 10),
        ("reference-change-house-html", 20),
        ("referral-instructions-house-xml", 20),
        ("amendment-ordered-to-be-printed-pdf", 25),
        ("placed-on-calendar-senate-html", 30),
        ("committee-discharged-house-xml", 40),
        ("failed-passage-house-html", 50),
        ("indefinitely-postponed-(house)-pdf", 50),
        ("laid-on-table-in-senate-xml", 50),
        ("agreed-to-house-html", 55),
        ("public-print-xml", 55),
        ("received-in-senate-html", 65),
        ("held-at-desk-senate-pdf", 65),
        ("returned-to-the-house-by-unanimous-consent-html", 75),
        ("public-law-html", 90),
        ("public_law.xml", 90),
        ("private-law-pdf", 90),
        ("statutes-at-large-(concurrent-resolution)-pdf", 90),
        ("version-original", 0),
        ("version-A", 0),
        ("unreported-html", 0),
    ],
)
def test_stored_label_rank(label, rank):
    assert stage_rank(label) == rank


def test_stored_cross_chamber_stage_order():
    labels = [
        "introduced-in-house-html",
        "engrossed-in-house-pdf",
        "received-in-senate-xml",
        "referred-in-senate-html",
        "enrolled-html",
        "public-law-html",
    ]
    ranks = [stage_rank(label) for label in labels]
    assert all(earlier < later for earlier, later in zip(ranks, ranks[1:]))
