"""D.C. cached-text provenance across rescrapes and fallback downloads."""

import json
import sqlite3
from contextlib import closing

import pytest

from . import test_dc_version_parity
from .test_dc_version_parity import (
    ENROLLED,
    FEBRUARY,
    INTRODUCED,
    JANUARY,
    MOVED_SIGNED,
    SIGNED,
    Scrape,
    _diff,
    _enrollment_action,
    _sha,
    _url,
)

observe = test_dc_version_parity.observe


def _requests(observation):
    return tuple(args[0] for method, args, _ in observation[2] if method == "get")


def _assert_diff(observation, *, before, after):
    assert observation[1] == _diff(before)
    assert json.loads(observation[6][0][0]) == _diff(after)


def test_dc_legacy_draft_requires_fetch_provenance_for_signed_role(observe):
    draft = {"legislationTextUrl": INTRODUCED}
    promoted = {
        **draft,
        "legislationHistory": [
            {"type": "SignedEnacted", "actionURL": INTRODUCED},
            _enrollment_action(),
        ],
    }
    initial, unavailable, recovered = observe(
        # Seed a row in the pre-role schema without going through the fetcher.
        Scrape(draft, None, (), cached=((INTRODUCED, JANUARY),), legacy=True),
        Scrape(promoted, {ENROLLED: FEBRUARY}, ()),
        Scrape(promoted, {INTRODUCED: JANUARY, ENROLLED: FEBRUARY}, ()),
    )

    assert initial[1] == _diff(JANUARY)
    assert _requests(unavailable) == (_url(INTRODUCED), _url(ENROLLED))
    assert unavailable[3]["fetched"] == 1
    _assert_diff(unavailable, before=JANUARY, after=FEBRUARY)
    assert _requests(recovered) == (_url(INTRODUCED),)
    assert recovered[3]["fetched"] == 1
    _assert_diff(recovered, before=FEBRUARY, after=JANUARY)


def test_dc_legacy_signed_path_keeps_rank_when_rescraped_as_generic_text(observe):
    signed = "/downloads/LIMS/12345/Signed_Act/B26-0001.pdf?Id=1000"
    enrollment = "/downloads/LIMS/12345/Meeting1/Enrollment/B26-0001.pdf?Id=1001"
    initial, relabelled = observe(
        Scrape(
            {
                "legislationHistory": [
                    {"type": "SignedEnacted", "actionURL": signed},
                    _enrollment_action(enrollment),
                ],
            },
            None,
            (),
            cached=((signed, JANUARY), (enrollment, FEBRUARY)),
            legacy=True,
        ),
        Scrape(
            {
                "legislationTextUrl": signed,
                "legislationHistory": [_enrollment_action(enrollment)],
            },
            {enrollment: FEBRUARY},
            (),
        ),
    )

    assert initial[1] == _diff(JANUARY)
    assert _requests(relabelled) == (_url(enrollment),)
    assert relabelled[3]["fetched"] == 1
    _assert_diff(relabelled, before=JANUARY, after=JANUARY)


@pytest.mark.parametrize("same_label", [False, True], ids=["different-label", "same-label"])
def test_dc_legacy_pdf_cached_as_html_yields_to_enrollment(observe, tmp_path, same_label):
    signed = "/downloads/LIMS/12345/Signed_Act/B26-0001.pdf?Id=1000"
    fragmented = f"{signed}#page=1"
    old_text = "%PDF-1.7\n1 0 obj\nendobj"
    legacy = {"legislationHistory": [{"type": "SignedEnacted", "actionURL": fragmented}]}
    current = {"legislationHistory": [_enrollment_action()]}
    if same_label:
        legacy["legislationTextUrl"] = fragmented
        current["legislationTextUrl"] = ENROLLED
    observe(Scrape(legacy, None, (), cached=((fragmented, old_text),), legacy=True))
    path = tmp_path / "bills.sqlite"
    # Recreate the extraction format and URL written by the old scraper.
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE bill_versions SET format = 'html' WHERE source_url = ?", (_url(fragmented),))
        conn.execute("UPDATE bill_texts SET format = 'html' WHERE source_url = ?", (_url(fragmented),))

    def extract_pdf(format_, body):
        return body.decode() if format_ == "pdf" else None

    unavailable, fallback, recovered = observe(
        Scrape(None, {}, ()),
        Scrape(current, {ENROLLED: FEBRUARY}, ()),
        Scrape(None, {signed: JANUARY}, ()),
        to_text=extract_pdf,
    )
    signed_label = "legislation text" if same_label else "SignedEnacted"
    enrolled_label = "legislation text" if same_label else "Enrollment"
    legacy_row = (signed_label, _url(fragmented), "html", old_text, _sha(old_text))
    assert _requests(unavailable) == (_url(signed),)
    assert unavailable[3]["skipped"] == 1
    assert unavailable[5] == [legacy_row]

    assert _requests(fallback) == (_url(signed), _url(ENROLLED))
    assert fallback[3]["fetched"] == 1
    assert (enrolled_label, _url(ENROLLED), "pdf", FEBRUARY, _sha(FEBRUARY)) in fallback[5]
    if not same_label:
        assert legacy_row in fallback[5]
    assert json.loads(fallback[6][0][0]) == _diff(FEBRUARY)
    assert fallback[1] == _diff(None)
    _assert_diff(unavailable, before=None, after=None)

    assert _requests(recovered) == (_url(signed),)
    assert (signed_label, _url(signed), "pdf", JANUARY, _sha(JANUARY)) in recovered[5]
    _assert_diff(recovered, before=FEBRUARY, after=JANUARY)
    with closing(sqlite3.connect(path)) as conn:
        sources = conn.execute("""
            SELECT source_url FROM bill_versions
            UNION SELECT source_url FROM dc_version_alternates
            """)
        assert {_url(url) for url in (ENROLLED, signed if same_label else fragmented)} <= {
            url for (url,) in sources
        }


def test_dc_signed_cache_survives_same_label_draft_fallback(observe):
    replacement_signed = "/documents/replacement-signed-act.pdf"
    signed = {
        "legislationTextUrl": SIGNED,
        "legislationHistory": [{"type": "SignedEnacted", "actionURL": SIGNED}],
    }
    outage = {
        "legislationTextUrl": INTRODUCED,
        "legislationHistory": [{"type": "SignedEnacted", "actionURL": MOVED_SIGNED}],
    }
    moved = {
        "legislationTextUrl": replacement_signed,
        "legislationHistory": [{"type": "SignedEnacted", "actionURL": replacement_signed}],
    }
    excluded = {
        **outage,
        "legislationHistory": [
            *outage["legislationHistory"],
            {"data": {"dCRegisterURL": f"{replacement_signed}#register"}},
        ],
    }
    initial, fallback, repeated, recovered, disqualified = observe(
        Scrape(signed, {SIGNED: JANUARY}, ()),
        Scrape(outage, {INTRODUCED: FEBRUARY}, ()),
        Scrape(None, {INTRODUCED: FEBRUARY}, ()),
        Scrape(moved, {replacement_signed: JANUARY}, ()),
        Scrape(excluded, {INTRODUCED: FEBRUARY, replacement_signed: JANUARY}, ()),
    )

    original = ("legislation text", _url(SIGNED), "pdf", JANUARY, _sha(JANUARY))
    assert _requests(initial) == (_url(SIGNED),)
    assert original in initial[5]
    _assert_diff(initial, before=None, after=JANUARY)
    for step in (fallback, repeated):
        assert step[3]["fetched"] == 1
        assert step[5] == [original]
        _assert_diff(step, before=JANUARY, after=JANUARY)
        assert _requests(step) == tuple(map(_url, (MOVED_SIGNED, SIGNED, INTRODUCED)))

    replacement = ("legislation text", _url(replacement_signed), "pdf", JANUARY, _sha(JANUARY))
    assert _requests(recovered)[-1] == _url(replacement_signed)
    assert recovered[3]["fetched"] == 1
    assert recovered[5] == [replacement]
    _assert_diff(recovered, before=JANUARY, after=JANUARY)

    draft = ("legislation text", _url(INTRODUCED), "pdf", FEBRUARY, _sha(FEBRUARY))
    assert _requests(disqualified) == tuple(map(_url, (MOVED_SIGNED, SIGNED, INTRODUCED)))
    assert disqualified[3]["fetched"] == 1
    assert disqualified[5] == [draft]
    _assert_diff(disqualified, before=None, after=FEBRUARY)
