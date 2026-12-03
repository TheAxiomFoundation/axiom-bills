"""Rank bill version labels by legislative stage.

`bill_versions` has no reliable date column, and label strings sort
badly alphabetically ("Engrossed in House" < "Introduced in House"), so
"pick the newest text" was label-alphabet luck. The iterative encoding
story depends on always encoding against the latest stage: enrolled
beats engrossed beats introduced.

Recognizes common stage words and applies Congress.gov edition ranks
to federal bills. Unknown labels rank 0.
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

_FORMAT_SUFFIXES = {"html", "pdf", "txt", "xml"}

# Preserve established stage words in labels such as Louisiana's "HB1 Enrolled".
_STAGE_WORD_RANKS = {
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


def stage_rank(
    label: str | None, *, jurisdiction: str, verified_bill_text: bool = False
) -> int:
    """Rank a label in its bill's jurisdiction. Higher means a later stage."""
    if not label:
        return 0
    normalized = re.sub(r"[\W_]+", " ", label.lower()).strip()
    # State and D.C. labels can include attachment titles from their scrapers.
    if jurisdiction == "us":
        edition, _, suffix = normalized.rpartition(" ")
        if suffix not in _FORMAT_SUFFIXES:
            edition = normalized
        if edition in _FEDERAL_EDITION_RANKS:
            return _FEDERAL_EDITION_RANKS[edition]
    if jurisdiction == "us-dc" and normalized == "enrollment" and verified_bill_text:
        return _STAGE_WORD_RANKS["enrolled"]
    # Receipt and desk holds are transmission labels and stay at the default rank.
    return max(
        (_STAGE_WORD_RANKS.get(word, 0) for word in normalized.split()), default=0
    )
