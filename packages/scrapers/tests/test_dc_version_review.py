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


@pytest.mark.parametrize("displace", [False, True], ids=["representative", "alternate"])
@pytest.mark.parametrize("pdf_only", [False, True], ids=["all-formats", "pdf-only"])
def test_dc_legacy_fragmented_pdf_uses_pdf_extractor(observe, tmp_path, displace, pdf_only):
    signed = "/downloads/LIMS/12345/Signed_Act/B26-0001.pdf"
    fragmented = f"{signed}#page=1"
    enrolled = "/downloads/LIMS/12345/Meeting1/Enrollment/B26-0001.pdf"
    unavailable = "/documents/unavailable-signed.pdf"
    initial = {
        "legislationHistory": [
            _signed_action(fragmented),
            _enrollment_action(enrolled),
        ],
    }
    observe(Scrape(initial, None, (), legacy=True))
    # Recreate the format saved before the scraper ignored the PDF fragment.
    with closing(sqlite3.connect(tmp_path / "bills.sqlite")) as conn, conn:
        conn.execute("UPDATE bill_versions SET format = 'html' WHERE source_url = ?", (_url(fragmented),))

    def extract_pdf(format_, body):
        return body.decode() if format_ == "pdf" else None

    detail = {"legislationHistory": [_signed_action(unavailable)]} if displace else None
    (result,) = observe(
        Scrape(detail, {signed: JANUARY, enrolled: FEBRUARY}, ()),
        to_text=extract_pdf,
        **({"prefer_format": ("pdf",)} if pdf_only else {}),
    )
    _assert_selection(
        result, requested=(unavailable, signed) if displace else (signed,),
        chosen=(("SignedEnacted", signed, "pdf"), JANUARY), after=JANUARY,
    )


def _signed_action(url):
    return {"type": "SignedEnacted", "actionURL": url}


def test_dc_historical_preferred_format_is_tried_before_current_signed_pdf(observe):
    historical = "/documents/older-signed.html"
    initial = {"legislationHistory": [_signed_action(historical)]}
    replacement = {"legislationHistory": [_signed_action(SIGNED)]}
    _, result = observe(
        Scrape(initial, None, ()),
        Scrape(replacement, {SIGNED: MARCH}, ()),
    )
    _assert_selection(
        result, requested=(historical, SIGNED),
        chosen=(SIGNED_VERSION, MARCH), after=MARCH,
    )


def test_dc_current_signed_url_precedes_historical_url_under_different_label(observe, tmp_path):
    historical = f"{SIGNED}?edition=1"
    current = f"{SIGNED}?edition=2"
    initial = {"legislationHistory": [_signed_action(historical)]}
    replacement = {
        "legislationTextUrl": f"{current}#page=1",
        "legislationHistory": [_signed_action(f"{current}#page=2")],
    }
    old_documents = {historical: JANUARY}
    all_documents = {**old_documents, current: MARCH}
    (first,) = observe(Scrape(initial, old_documents, ()))
    # Two successful downloads in one SQLite clock tick can share a timestamp.
    with closing(sqlite3.connect(tmp_path / "bills.sqlite")) as conn, conn:
        conn.executescript("""
            UPDATE bill_texts SET fetched_at = '2026-12-01 00:00:00';
            CREATE TRIGGER fixed_fetch_time AFTER INSERT ON bill_texts BEGIN
                UPDATE bill_texts SET fetched_at = '2026-12-01 00:00:00' WHERE id = NEW.id;
            END;
        """)
    fallback, recovered, repeated, later_fallback, unavailable, available_again = observe(
        Scrape(replacement, old_documents, ()),
        Scrape(None, all_documents, ()),
        Scrape(None, all_documents, ()),
        Scrape(None, old_documents, ()),
        Scrape(replacement, {}, ()),
        Scrape(None, all_documents, ()),
    )
    old_text = (("SignedEnacted", historical, "pdf"), JANUARY)
    current_text = (("legislation text", current, "pdf"), MARCH)
    _assert_selection(first, requested=(historical,), chosen=old_text, after=JANUARY)
    _assert_selection(
        fallback, before=JANUARY, requested=(current, historical), chosen=old_text, after=JANUARY,
    )
    _assert_selection(recovered, before=JANUARY, requested=(current,), chosen=current_text, after=MARCH)
    _assert_selection(repeated, before=MARCH, requested=(current,), chosen=current_text, after=MARCH)
    _assert_selection(
        later_fallback, before=MARCH, requested=(current, historical), chosen=old_text, after=JANUARY,
    )
    assert unavailable[0] == later_fallback[0]
    assert unavailable[5] == later_fallback[5]
    with closing(sqlite3.connect(tmp_path / "bills.sqlite")) as conn:
        assert conn.execute("SELECT fetched_at FROM bill_texts").fetchall() == [
            ("2026-12-01 00:00:00",), ("2026-12-01 00:00:00",),
        ]
    _assert_selection(unavailable, before=JANUARY, requested=(current, historical), after=JANUARY)
    _assert_selection(available_again, before=JANUARY, requested=(current,), chosen=current_text, after=MARCH)


def test_dc_other_current_signed_url_precedes_historical_alternate_after_404(observe):
    historical = SIGNED
    current = "/documents/replacement-signed.pdf"
    unavailable = "/documents/unavailable-signed.pdf"
    initial = {"legislationHistory": [_signed_action(historical), _signed_action(current)]}
    partial = {"legislationHistory": [_signed_action(current), _signed_action(unavailable)]}
    documents = {historical: JANUARY, current: MARCH}
    first, updated, repeated, fallback = observe(
        Scrape(initial, documents, ()),
        Scrape(partial, documents, ()),
        Scrape(None, documents, ()),
        Scrape(None, {historical: JANUARY}, ()),
    )
    current_text = (("SignedEnacted", current, "pdf"), MARCH)
    _assert_selection(first, requested=(current,), chosen=current_text, after=MARCH)
    for result in (updated, repeated):
        _assert_selection(
            result, before=MARCH, requested=(unavailable, current), chosen=current_text, after=MARCH,
        )
    _assert_selection(
        fallback, before=MARCH, requested=(unavailable, current, historical),
        chosen=(("SignedEnacted", historical, "pdf"), JANUARY), after=JANUARY,
    )
