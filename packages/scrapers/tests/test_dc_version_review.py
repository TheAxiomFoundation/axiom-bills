"""Regressions for retaining eligible D.C. sources and URL exclusions."""

import sqlite3
from contextlib import closing

import pytest

from . import test_dc_version_parity
from .test_dc_version_parity import (
    ENROLLED,
    ENROLLMENT_VERSION,
    FEBRUARY,
    INTRODUCED,
    JANUARY,
    MARCH,
    MEMO,
    SIGNED,
    SIGNED_VERSION,
    Scrape,
    _enrollment_action,
    _expect,
    _url,
)

observe = test_dc_version_parity.observe


def _assert_selection(observation, *, before=None, requested=(), chosen=None, after=None):
    expected = _expect(
        (), before=before, requested=requested, fetched=chosen is not None,
        stored=(chosen,) if chosen else (), after=after,
    )
    assert observation[1:3] == expected[1:3]
    for counter in ("bills_seen", "fetched", "skipped"):
        assert observation[3][counter] == expected[3][counter]
    assert observation[4] == expected[4]
    if chosen:
        assert expected[5][0] in observation[5]
    assert observation[6] == expected[6]


@pytest.mark.parametrize("legacy", [False, True], ids=["tracked", "legacy"])
def test_dc_partial_scrape_keeps_enrollment_with_attachment_label_collision(observe, legacy):
    enrolled = (
        "/downloads/LIMS/12345/Meeting1/Enrollment/B26-0001.pdf?Id=1001"
        if legacy else ENROLLED
    )
    initial = {
        "legislationTextUrl": INTRODUCED,
        "legislationHistory": [_enrollment_action(enrolled)],
    }
    partial = {
        "legislationTextUrl": INTRODUCED,
        "otherDocuments": [{"documentTitle": "Enrollment", "url": MEMO}],
    }
    responses = {enrolled: FEBRUARY, MEMO: JANUARY, INTRODUCED: MARCH}
    _, first, repeated = observe(
        Scrape(initial, None, (), legacy=legacy),
        Scrape(partial, responses, ()),
        Scrape(partial, responses, ()),
    )
    for before, observation in [(None, first), (FEBRUARY, repeated)]:
        _assert_selection(
            observation, before=before, requested=(enrolled,),
            chosen=(("Enrollment", enrolled, "pdf"), FEBRUARY), after=FEBRUARY,
        )


def test_dc_distinct_signed_urls_with_one_label_are_both_candidates(observe):
    unavailable = "/documents/unavailable-signed.html"
    detail = {
        "legislationHistory": [
            {"type": "SignedEnacted", "actionURL": SIGNED},
            {"type": "SignedEnacted", "actionURL": unavailable},
            _enrollment_action(),
        ]
    }
    responses = {SIGNED: JANUARY, ENROLLED: FEBRUARY}
    partial = {"legislationHistory": [{"type": "SignedEnacted", "actionURL": unavailable}]}
    excluded = {"legislationHistory": [{"data": {"dCRegisterURL": f"{SIGNED}#notice"}}]}
    first, repeated, disqualified, after_partial = observe(
        Scrape(detail, responses, ()),
        Scrape(partial, responses, ()),
        Scrape(excluded, responses, ()),
        Scrape(partial, responses, ()),
    )
    for before, observation in [(None, first), (JANUARY, repeated)]:
        _assert_selection(
            observation, before=before, requested=(unavailable, SIGNED),
            chosen=(SIGNED_VERSION, JANUARY), after=JANUARY,
        )
    for before, observation in [(None, disqualified), (FEBRUARY, after_partial)]:
        _assert_selection(
            observation, before=before, requested=(unavailable, ENROLLED),
            chosen=(ENROLLMENT_VERSION, FEBRUARY), after=FEBRUARY,
        )


@pytest.mark.parametrize("role", ["register", "attachment"])
@pytest.mark.parametrize("seed_legacy_cache", [False, True], ids=["fresh", "legacy-cache"])
def test_dc_url_exclusions_follow_fragments_and_keep_query_strings(observe, role, seed_legacy_cache):
    excluded = "/documents/notice.html?Id=1000"
    primary_alias = f"{excluded}#notice"
    later_alias = f"{excluded}#text"
    eligible = "/documents/notice.html?Id=2000"
    if role == "register":
        exclusion = {"legislationHistory": [{"data": {"dCRegisterURL": excluded}}]}
    else:
        exclusion = {"otherDocuments": [{"documentTitle": "Notice", "url": excluded}]}
    review = {"legislationTextUrl": primary_alias, **exclusion}
    relabeled = {
        "legislationTextUrl": eligible,
        "legislationHistory": [{"type": "SignedEnacted", "actionURL": later_alias}],
    }
    responses = {excluded: JANUARY, primary_alias: JANUARY, later_alias: JANUARY, eligible: FEBRUARY}
    steps = []
    if seed_legacy_cache:
        steps.append(Scrape(
            {"legislationTextUrl": primary_alias}, None, (),
            cached=((primary_alias, JANUARY),), legacy=True,
        ))
    *initial, filtered, eligible_selected, repeated = observe(
        *steps,
        Scrape(review, responses, ()),
        Scrape(relabeled, responses, ()),
        Scrape(None, responses, ()),
    )
    if initial:
        assert initial[0][1] == _expect((), before=JANUARY)[1]
    _assert_selection(filtered)
    if not seed_legacy_cache:
        assert filtered[5] == []
    chosen = (("legislation text", eligible, "html"), FEBRUARY)
    _assert_selection(eligible_selected, requested=(eligible,), chosen=chosen, after=FEBRUARY)
    _assert_selection(repeated, before=FEBRUARY, requested=(eligible,), chosen=chosen, after=FEBRUARY)


def test_dc_exclusion_on_stored_fragment_alias_takes_precedence(observe, tmp_path):
    notice = "/documents/notice.html?Id=1000"
    (initial,) = observe(Scrape(
        {"legislationTextUrl": notice}, None, (), cached=((notice, JANUARY),), legacy=True,
    ))
    assert initial[1] == _expect((), before=JANUARY)[1]
    # The previous writer could persist positive and excluded aliases separately.
    with closing(sqlite3.connect(tmp_path / "bills.sqlite")) as conn, conn:
        conn.execute("""
            CREATE TABLE dc_document_roles (
                bill_id TEXT NOT NULL REFERENCES bills(id) ON DELETE CASCADE,
                source_url TEXT NOT NULL,
                role TEXT NOT NULL,
                PRIMARY KEY (bill_id, source_url)
            )
            """)
        conn.execute("""
            CREATE TABLE dc_cached_text_roles (
                text_id TEXT PRIMARY KEY REFERENCES bill_texts(id) ON DELETE CASCADE,
                role TEXT NOT NULL
            )
            """)
        conn.executemany(
            "INSERT INTO dc_document_roles SELECT id, ?, ? FROM bills",
            [(_url(notice), "signed_act"), (_url(f"{notice}#notice"), "register")],
        )

    (filtered,) = observe(Scrape(None, {notice: JANUARY}, ()))
    _assert_selection(filtered)


def test_dc_fragment_preserves_pdf_format_and_display_url(observe):
    linked_pdf = f"{SIGNED}#page=1"
    (result,) = observe(Scrape(
        {"legislationTextUrl": linked_pdf}, {SIGNED: JANUARY}, (),
    ))
    assert result[0] == [("legislation text", _url(linked_pdf), "pdf")]
    _assert_selection(
        result, requested=(SIGNED,),
        chosen=(("legislation text", SIGNED, "pdf"), JANUARY), after=JANUARY,
    )
