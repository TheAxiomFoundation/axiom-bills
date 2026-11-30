"""Rank bill version labels by legislative stage.

`bill_versions` has no reliable date column, and label strings sort
badly alphabetically ("Engrossed in House" < "Introduced in House"), so
"pick the newest text" was label-alphabet luck. The iterative encoding
story depends on always encoding against the latest stage: enrolled
beats engrossed beats introduced.

Keyword-based so it covers federal Congress.gov labels ("Engrossed in
Senate", "Enrolled Bill", "Public Law") and the common state phrasings.
Unknown labels rank 0 — better an explicit floor than a guess.
"""
from __future__ import annotations

import re


_STAGE_KEYWORDS: list[tuple[str, int]] = [
    ("public law", 90),
    ("private law", 90),
    ("statutes at large concurrent resolution", 90),
    ("enacted", 85),
    ("chaptered", 85),
    ("enrolled", 80),
    ("returned to the house by unanimous consent", 75),
    ("returned to house by unanimous consent", 75),
    # Federal "Referred in" versions are printed after passage in the
    # originating chamber. "Referred to Committee" can be an initial referral.
    ("referred in house", 70),
    ("referred in senate", 70),
    ("held at desk", 65),
    ("received in", 65),
    ("engrossed", 60),
    ("passed", 55),
    ("agreed to", 55),
    ("public print", 55),
    ("failed passage", 50),
    ("indefinitely postponed", 50),
    ("laid on table", 50),
    ("reported", 40),
    ("committee discharged", 40),
    ("placed on calendar", 30),
    ("amended", 25),
    ("amendment ordered to be printed", 25),
    ("referred", 20),
    ("reference change", 20),
    ("referral instructions", 20),
    ("introduced", 10),
    ("as introduced", 10),
]


def stage_rank(label: str | None) -> int:
    """Higher = later in the legislative process. Unknown → 0."""
    if not label:
        return 0
    # Stored labels use separators between words and before the format suffix.
    words = " " + re.sub(r"[\W_]+", " ", label.lower()).strip() + " "
    best = 0
    for keyword, rank in _STAGE_KEYWORDS:
        if f" {keyword} " in words and rank > best:
            best = rank
    return best
