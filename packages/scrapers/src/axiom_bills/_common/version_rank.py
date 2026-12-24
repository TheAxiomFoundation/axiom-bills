"""Rank bill version labels by legislative stage.

`bill_versions` has no reliable date column, and label strings sort
badly alphabetically ("Engrossed in House" < "Introduced in House"), so
"pick the newest text" was label-alphabet luck. The iterative encoding
story depends on always encoding against the latest stage: enrolled
beats engrossed beats introduced.

Uses Congress.gov edition ranks for federal bills and the established
keyword ranks for other jurisdictions. New York's amendments rank by letter.
Unknown labels rank 0 — better an explicit floor than a guess.
"""
from __future__ import annotations

import re

_FEDERAL_EDITION_RANKS = {
    "public law": 90,
    "private law": 90,
    "statutes at large public law": 90,
    "statutes at large private law": 90,
    "statutes at large concurrent resolution": 90,
    "returned to the house by unanimous consent": 75,
    "returned to house by unanimous consent": 75,
    "agreed to house": 55,
    "agreed to senate": 55,
    "public print": 55,
    "failed passage house": 50,
    "failed passage senate": 50,
    "indefinitely postponed house": 50,
    "indefinitely postponed senate": 50,
    "laid on table in house": 50,
    "laid on table in senate": 50,
    "committee discharged house": 40,
    "committee discharged senate": 40,
    "placed on calendar": 30,
    "placed on calendar house": 30,
    "placed on calendar senate": 30,
    "amendment ordered to be printed": 25,
    "reference change house": 20,
    "reference change senate": 20,
    "referral instructions house": 20,
    "referral instructions senate": 20,
}

_SECOND_CHAMBER = {"lower": "senate", "upper": "house"}
_FORMAT_SUFFIXES = {"html", "pdf", "txt", "xml"}

_FEDERAL_STAGE_WORD_RANKS = {
    "enacted": 85,
    "signedenacted": 85,
    "chaptered": 85,
    "enrolled": 80,
    "reenrolled": 80,
    "engrossed": 60,
    "reengrossed": 60,
    "passed": 55,
    "reported": 40,
    "amended": 25,
    "referred": 20,
    "introduced": 10,
}


_STAGE_KEYWORDS: list[tuple[str, int]] = [
    ("public law", 90),
    ("enacted", 85),
    ("chaptered", 85),
    ("enrolled", 80),
    ("engrossed", 60),
    ("passed", 55),
    ("reported", 40),
    ("placed on calendar", 30),
    ("amended", 25),
    ("referred", 20),
    ("introduced", 10),
    ("as introduced", 10),
]


def stage_rank(
    label: str | None,
    *,
    jurisdiction: str | None = None,
    origin_chamber: str | None = None,
) -> int:
    """Higher = later in the legislative process. Unknown → 0."""
    if not label:
        return 0
    lowered = label.lower()
    if jurisdiction == "us-ny":
        # The original (no letter) ranks 0, then A is 1, B is 2 and so on.
        amendment = re.fullmatch(r"version-([a-z])", lowered)
        if amendment:
            return ord(amendment[1]) - ord("a") + 1
    if jurisdiction != "us":
        best = 0
        for keyword, rank in _STAGE_KEYWORDS:
            if keyword in lowered and rank > best:
                best = rank
        return best

    normalized = re.sub(r"[\W_]+", " ", lowered).strip()
    edition, _, suffix = normalized.rpartition(" ")
    if suffix not in _FORMAT_SUFFIXES:
        edition = normalized
    # A second-chamber report follows the original engrossment (60). Either
    # chamber's engrossed amendment outranks that report, below enrollment (80).
    second = _SECOND_CHAMBER.get(origin_chamber)
    if second:
        if edition in (f"reported in {second}", f"reported to {second}"):
            return 65
        if edition in {
            "engrossed amendment house",
            "engrossed amendment senate",
            "engrossed amendment in house",
            "engrossed amendment in senate",
        }:
            return 70

    if edition in _FEDERAL_EDITION_RANKS:
        return _FEDERAL_EDITION_RANKS[edition]

    # Receipts and desk holds describe transmission and stay at the default rank.
    return max(
        (_FEDERAL_STAGE_WORD_RANKS.get(word, 0) for word in normalized.split()),
        default=0,
    )
