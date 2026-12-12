"""Regressions for retaining eligible D.C. sources and URL exclusions."""

import sqlite3
from contextlib import closing

import httpx
import pytest

from axiom_bills.jurisdictions.us_dc.bill.documents import effective_source_url

from . import test_dc_version_parity
from .test_dc_version_parity import (
    ENROLLED,
    ENROLLMENT_VERSION,
    FEBRUARY,
    INTRODUCED,
    INTRODUCED_HTML,
    JANUARY,
    MARCH,
    MEMO,
    SIGNED,
    SIGNED_VERSION,
    Scrape,
    _enrollment_action,
    _expect,
    _sha,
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


def _fetch_marker(tmp_path):
    with closing(sqlite3.connect(tmp_path / "bills.sqlite")) as conn:
        return conn.execute("""
            SELECT texts.id, texts.version_label, texts.source_url, texts.format,
                   texts.text, texts.text_sha256, fetched.role
              FROM dc_latest_text_fetches AS latest
              JOIN bill_texts AS texts ON texts.id = latest.text_id
              JOIN dc_cached_text_roles AS fetched ON fetched.text_id = texts.id
            """).fetchone()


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


@pytest.mark.parametrize(
    "stored_alias",
    [
        "https://lims.dccouncil.gov/documents/notice.html?Id=1000#notice",
        "HTTPS://LIMS.DCCOUNCIL.GOV:443/documents/moved/../notice.html?Id=1000#notice",
    ],
    ids=["fragment", "scheme-host-port-path-and-fragment"],
)
def test_dc_exclusion_on_stored_url_alias_takes_precedence(observe, tmp_path, stored_alias):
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
            [(_url(notice), "signed_act"), (stored_alias, "register")],
        )

    (filtered,) = observe(Scrape(None, {notice: JANUARY}, ()))
    _assert_selection(filtered)


@pytest.mark.parametrize(
    "register_origin_path",
    [
        "https://LIMS.DCCOUNCIL.GOV/documents",
        "https://lims.dccouncil.gov:443/documents",
        "https://lims.dccouncil.gov/documents/moved/../.",
        "HTTPS://LIMS.DCCOUNCIL.GOV:443/documents/moved/../.",
    ],
    ids=["host-case", "default-port", "dot-segments", "combined"],
)
def test_dc_register_excludes_all_cached_http_aliases_before_and_after_refetch(
    observe, tmp_path, register_origin_path,
):
    notice = "/documents/register-notice.pdf?Id=1000"
    display_notice = f"{notice}#page=1"
    register = f"{register_origin_path}/register-notice.pdf?Id=1000#register"
    assert httpx.URL(register).copy_with(fragment=None) == httpx.URL(_url(notice))
    published = {"type": "ActPublished", "actionURL": notice}
    (initial,) = observe(Scrape({"legislationHistory": [published]}, {notice: JANUARY}, ()))
    _assert_selection(
        initial, requested=(notice,),
        chosen=(("ActPublished", notice, "pdf"), JANUARY), after=JANUARY,
    )

    # An earlier writer could leave the same download cached under several keys.
    aliases = [
        ("legislation text", "https://LIMS.DCCOUNCIL.GOV:443" + notice + "#historic"),
        ("Introduction", "https://lims.dccouncil.gov/documents/extra/../register-notice.pdf?Id=1000"),
    ]
    with closing(sqlite3.connect(tmp_path / "bills.sqlite")) as conn, conn:
        conn.executemany("""
            INSERT INTO bill_texts (id, bill_id, version_label, source_url, format,
                                    text, text_sha256, fetched_at)
            SELECT ?, bill_id, ?, ?, format, text, text_sha256, fetched_at
              FROM bill_texts WHERE version_label = 'ActPublished'
            """, [(label, label, source) for label, source in aliases])

    rescrape = {
        "legislationTextUrl": display_notice,
        "legislationHistory": [{**published, "data": {"dCRegisterURL": register}}],
    }
    filtered, repeated = observe(
        Scrape(rescrape, {notice: JANUARY}, ()),
        Scrape(None, {notice: JANUARY}, ()),
    )
    for observation in (filtered, repeated):
        _assert_selection(observation)
        assert ("legislation text", _url(display_notice), "pdf") in observation[0]
        assert {row[1] for row in observation[5]} == {_url(notice), *(source for _, source in aliases)}


@pytest.mark.parametrize(
    "register",
    [
        "https://lims.dccouncil.gov/documents/notice.pdf?Id=2000",
        "https://lims.dccouncil.gov/Documents/notice.pdf?Id=1000",
        "https://lims.dccouncil.gov:444/documents/notice.pdf?Id=1000",
        "http://lims.dccouncil.gov/documents/notice.pdf?Id=1000",
    ],
    ids=["query", "path-case", "non-default-port", "scheme"],
)
def test_dc_register_keeps_distinct_http_downloads_eligible(observe, register):
    notice = "/documents/notice.pdf?Id=1000"
    published = {"type": "ActPublished", "actionURL": notice}
    _, distinct = observe(
        Scrape({"legislationHistory": [published]}, {notice: JANUARY}, ()),
        Scrape(
            {"legislationHistory": [{**published, "data": {"dCRegisterURL": register}}]},
            {notice: JANUARY, register: FEBRUARY},
            (),
        ),
    )
    _assert_selection(
        distinct, before=JANUARY, requested=(notice,),
        chosen=(("ActPublished", notice, "pdf"), JANUARY), after=JANUARY,
    )


def test_dc_http_url_keys_use_the_request_path_and_query():
    no_path = "HTTP://LIMS.DCCOUNCIL.GOV:80#notice"
    root_path = "http://lims.dccouncil.gov/"
    empty_query = "http://lims.dccouncil.gov/?"
    assert httpx.URL(no_path).raw_path == httpx.URL(root_path).raw_path
    assert effective_source_url(no_path) == effective_source_url(root_path)
    assert effective_source_url(empty_query) != effective_source_url(root_path)


def test_dc_register_with_explicit_empty_query_has_a_distinct_request_target(observe):
    notice = "/documents/notice.pdf"
    (result,) = observe(Scrape({
        "legislationHistory": [{
            "type": "ActPublished",
            "actionURL": notice,
            "data": {"dCRegisterURL": f"{notice}?#register"},
        }],
    }, {notice: JANUARY}, ()))
    _assert_selection(
        result, requested=(notice,),
        chosen=(("ActPublished", notice, "pdf"), JANUARY), after=JANUARY,
    )


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("relative.pdf#page=1", "relative.pdf#page=1"),
        ("ftp://LIMS.DCCOUNCIL.GOV/file.pdf#page=1", "ftp://LIMS.DCCOUNCIL.GOV/file.pdf#page=1"),
        ("https://LIMS.DCCOUNCIL.GOV:invalid/file.pdf#page=1", "https://LIMS.DCCOUNCIL.GOV:invalid/file.pdf"),
    ],
)
def test_dc_url_keys_keep_the_existing_non_http_and_invalid_url_fallback(source, expected):
    assert effective_source_url(source) == expected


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


@pytest.mark.parametrize("historical_live", [True, False], ids=["both-live", "replacement-only"])
def test_dc_current_signed_pdf_is_tried_before_historical_html(observe, historical_live):
    historical = "/downloads/LIMS/999999998/Signed_Act/B26-0001?Id=999999998"
    initial = {"legislationHistory": [_signed_action(historical)]}
    replacement = {"legislationHistory": [_signed_action(SIGNED)]}
    documents = {SIGNED: MARCH}
    if historical_live:
        documents[historical] = JANUARY
    first, result = observe(
        Scrape(initial, {historical: JANUARY}, ()),
        Scrape(replacement, documents, ()),
    )
    _assert_selection(
        first, requested=(historical,),
        chosen=(("SignedEnacted", historical, "html"), JANUARY), after=JANUARY,
    )
    _assert_selection(
        result, before=JANUARY, requested=(SIGNED,),
        chosen=(SIGNED_VERSION, MARCH), after=MARCH,
    )


@pytest.mark.parametrize("prefer_pdf", [False, True], ids=["html-first", "pdf-first"])
def test_dc_current_signed_urls_use_format_preference_and_stable_ties(observe, prefer_pdf):
    unavailable = "/documents/unavailable-signed.html"
    html = "/documents/signed.html"
    detail = {"legislationHistory": [_signed_action(url) for url in (unavailable, html, SIGNED)]}
    formats = ("pdf", "html") if prefer_pdf else ("html", "pdf")
    (result,) = observe(Scrape(detail, {html: JANUARY, SIGNED: MARCH}, ()), prefer_format=formats)
    if prefer_pdf:
        _assert_selection(result, requested=(SIGNED,), chosen=(SIGNED_VERSION, MARCH), after=MARCH)
    else:
        _assert_selection(
            result, requested=(unavailable, html),
            chosen=(("SignedEnacted", html, "html"), JANUARY), after=JANUARY,
        )


def test_dc_current_signed_url_precedes_historical_url_under_different_label(observe, tmp_path):
    historical = "/documents/older-signed.html"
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
        Scrape(replacement, all_documents, ()),
        Scrape(None, all_documents, ()),
        Scrape(None, old_documents, ()),
        Scrape(replacement, {}, ()),
        Scrape(None, all_documents, ()),
    )
    old_text = (("SignedEnacted", historical, "html"), JANUARY)
    current_text = (("legislation text", current, "pdf"), MARCH)
    _assert_selection(first, requested=(historical,), chosen=old_text, after=JANUARY)
    _assert_selection(
        fallback, before=JANUARY, requested=(current, historical), chosen=old_text, after=JANUARY,
    )
    _assert_selection(recovered, before=JANUARY, requested=(current,), chosen=current_text, after=MARCH)
    _assert_selection(repeated, before=MARCH, requested=(current,), chosen=current_text, after=MARCH)
    _assert_selection(
        later_fallback, before=MARCH, requested=(current, historical), chosen=old_text, after=MARCH,
    )
    assert unavailable[0] == later_fallback[0]
    assert unavailable[5] == later_fallback[5]
    with closing(sqlite3.connect(tmp_path / "bills.sqlite")) as conn:
        assert conn.execute("SELECT fetched_at FROM bill_texts").fetchall() == [
            ("2026-12-01 00:00:00",), ("2026-12-01 00:00:00",),
        ]
    _assert_selection(unavailable, before=MARCH, requested=(current, historical), after=MARCH)
    _assert_selection(available_again, before=MARCH, requested=(current,), chosen=current_text, after=MARCH)


def test_dc_empty_rescrape_preserves_latest_same_role_fetch(observe, tmp_path):
    current = "/documents/replacement-signed.pdf"
    initial = {"legislationHistory": [_signed_action(SIGNED)]}
    replacement = {"legislationTextUrl": current, "legislationHistory": [_signed_action(current)]}
    _, _, fallback = observe(
        Scrape(initial, {SIGNED: JANUARY}, ()),
        Scrape(replacement, {current: MARCH}, ()),
        Scrape(None, {SIGNED: JANUARY}, ()),
    )
    _assert_selection(
        fallback, before=MARCH, requested=(current, SIGNED),
        chosen=(SIGNED_VERSION, JANUARY), after=MARCH,
    )
    with closing(sqlite3.connect(tmp_path / "bills.sqlite")) as conn, conn:
        # Downloading identical bytes again records success without changing fetched_at.
        conn.execute("UPDATE bill_texts SET fetched_at = ? WHERE source_url = ?", ("2036-01-01", _url(SIGNED)))
        conn.execute("UPDATE bill_texts SET fetched_at = ? WHERE source_url = ?", ("2036-01-02", _url(current)))
    cached, empty = observe(Scrape(None, None, ()), Scrape({}, None, ()))
    assert cached[1] == _expect((), before=MARCH)[1]
    assert empty[1] == _expect((), before=MARCH)[1]
    with closing(sqlite3.connect(tmp_path / "bills.sqlite")) as conn:
        assert conn.execute("SELECT source_url FROM dc_current_versions").fetchall() == []
    (refetched,) = observe(Scrape(None, {SIGNED: JANUARY, current: MARCH}, ()))
    _assert_selection(
        refetched, before=MARCH, requested=(current,),
        chosen=(("legislation text", current, "pdf"), MARCH), after=MARCH,
    )


@pytest.mark.parametrize("partial", [False, True], ids=["empty", "draft-only"])
@pytest.mark.parametrize("same_label", [False, True], ids=["different-label", "same-label"])
@pytest.mark.parametrize("old_format", ["pdf", "html"])
@pytest.mark.parametrize("outage_before_listing", [False, True], ids=["outage-after", "outage-before"])
def test_dc_fetch_keeps_verified_replacement_after_incomplete_listing(
    observe, tmp_path, partial, same_label, old_format, outage_before_listing,
):
    old = f"/documents/original-act.{old_format}"
    replacement = "/documents/replacement-act.pdf"
    unavailable = "/documents/unavailable-act.pdf"
    listing = {"legislationHistory": [_signed_action(replacement)]}
    if same_label:
        # Displace both same-label URLs into the alternates. With two PDFs,
        # insertion order alone would pick the older URL after the empty scrape.
        listing["legislationHistory"].append(_signed_action(unavailable))
    else:
        listing["legislationTextUrl"] = replacement
    label = "SignedEnacted" if same_label else "legislation text"
    incomplete = {"legislationTextUrl": INTRODUCED_HTML} if partial else {}
    both_live = {old: JANUARY, replacement: MARCH, INTRODUCED_HTML: FEBRUARY}
    initial, replaced = observe(
        Scrape({"legislationHistory": [_signed_action(old)]}, {old: JANUARY}, ()),
        Scrape(listing, both_live, ()),
    )
    _assert_selection(
        initial, requested=(old,), chosen=(("SignedEnacted", old, old_format), JANUARY),
        after=JANUARY,
    )
    chosen = ((label, replacement, "pdf"), MARCH)
    first_try = (unavailable, replacement) if same_label else (replacement,)
    _assert_selection(replaced, before=JANUARY, requested=first_try, chosen=chosen, after=MARCH)
    marker = _fetch_marker(tmp_path)
    assert marker[1:] == (label, _url(replacement), "pdf", MARCH, _sha(MARCH), "signed_act")

    outage = Scrape(None, {old: FEBRUARY}, ())
    if outage_before_listing:
        (fallback,) = observe(outage)
        tried = (replacement, unavailable, old) if same_label else (replacement, old)
        _assert_selection(fallback, before=MARCH, requested=tried, chosen=chosen, after=MARCH)
        assert _fetch_marker(tmp_path) == marker

    (stale_listing,) = observe(Scrape(incomplete, None, ()))
    assert stale_listing[1] == _expect((), before=MARCH)[1]
    tried = (replacement, unavailable, old) if same_label and old_format == "pdf" else (replacement, old)
    for _ in range(2):
        (fallback,) = observe(outage)
        _assert_selection(fallback, before=MARCH, requested=tried, chosen=chosen, after=MARCH)
        assert _fetch_marker(tmp_path) == marker
        if same_label:
            assert fallback[5] == replaced[5]
        else:
            assert ("SignedEnacted", _url(old), old_format, FEBRUARY, _sha(FEBRUARY)) in fallback[5]

    (recovered,) = observe(Scrape(None, both_live, ()))
    _assert_selection(recovered, before=MARCH, requested=(replacement,), chosen=chosen, after=MARCH)
    assert _fetch_marker(tmp_path) == marker


def test_dc_historical_signed_role_precedes_current_introduced_html(observe):
    _, result = observe(
        Scrape({"legislationHistory": [_signed_action(SIGNED)]}, None, ()),
        Scrape({"legislationTextUrl": INTRODUCED_HTML}, {SIGNED: JANUARY, INTRODUCED_HTML: MARCH}, ()),
    )
    _assert_selection(result, requested=(SIGNED,), chosen=(SIGNED_VERSION, JANUARY), after=JANUARY)


@pytest.mark.parametrize("invalid", ["cached", "download"])
def test_dc_format_eligibility_precedes_last_fetch(observe, tmp_path, invalid):
    older = "/documents/older-signed.html"
    observe(
        Scrape({"legislationHistory": [_signed_action(older)]}, {older: JANUARY}, ()),
        Scrape({"legislationTextUrl": SIGNED, "legislationHistory": [_signed_action(SIGNED)]},
               {SIGNED: MARCH}, ()),
    )
    with closing(sqlite3.connect(tmp_path / "bills.sqlite")) as conn, conn:
        if invalid == "cached":
            # A legacy cache recorded PDF bytes as HTML.
            conn.execute("UPDATE bill_texts SET format = 'html' WHERE source_url = ?", (_url(SIGNED),))
        else:
            conn.execute("UPDATE bill_versions SET format = 'zip' WHERE source_url = ?", (_url(SIGNED),))

    (result,) = observe(
        Scrape({}, {SIGNED: MARCH, older: JANUARY}, ()),
        prefer_format=("zip", "html", "pdf"),
    )
    _assert_selection(
        result, before=JANUARY if invalid == "cached" else MARCH, requested=(older,),
        chosen=(("SignedEnacted", older, "html"), JANUARY),
        after=JANUARY if invalid == "cached" else MARCH,
    )
    assert _fetch_marker(tmp_path)[2] == _url(older if invalid == "cached" else SIGNED)


@pytest.mark.parametrize("role", ["attachment", "register"])
def test_dc_disqualified_replacement_allows_same_label_fallback(observe, tmp_path, role):
    replacement = "/documents/replacement.html"
    observe(
        Scrape({"legislationHistory": [_signed_action(SIGNED)]}, {SIGNED: JANUARY}, ()),
        Scrape({"legislationHistory": [_signed_action(replacement)]}, {replacement: MARCH}, ()),
    )
    assert _fetch_marker(tmp_path)[2] == _url(replacement)
    alias = f"https://LIMS.DCCOUNCIL.GOV:443{replacement}#notice"
    if role == "attachment":
        exclusion = {"otherDocuments": [{"documentTitle": "Attachment", "url": alias}]}
    else:
        exclusion = {"legislationHistory": [{"data": {"dCRegisterURL": alias}}]}
    (result,) = observe(Scrape(exclusion, {SIGNED: JANUARY, replacement: MARCH}, ()))
    _assert_selection(result, requested=(SIGNED,), chosen=(SIGNED_VERSION, JANUARY), after=JANUARY)
    assert _fetch_marker(tmp_path)[1:] == (
        "SignedEnacted", _url(SIGNED), "pdf", JANUARY, _sha(JANUARY), "signed_act",
    )


def test_dc_promotion_does_not_reuse_a_last_fetch_from_a_different_role(observe):
    older = "/documents/older-signed.html"
    older_action = _signed_action(older)
    intro = {"legislationTextUrl": SIGNED, "legislationHistory": [older_action]}
    promoted = {**intro, "legislationHistory": [older_action, _signed_action(SIGNED)]}
    first, second = observe(
        Scrape(intro, {SIGNED: MARCH}, ()),
        Scrape(promoted, {SIGNED: MARCH, older: JANUARY}, ()),
    )
    _assert_selection(
        first, requested=(older, SIGNED), chosen=(("legislation text", SIGNED, "pdf"), MARCH),
        after=MARCH,
    )
    _assert_selection(
        second, before=MARCH, requested=(older,),
        chosen=(("SignedEnacted", older, "html"), JANUARY), after=JANUARY,
    )


@pytest.mark.parametrize("role", ["attachment", "register"])
def test_dc_exclusion_alias_in_same_and_separate_listings(observe, role):
    alias = "https://LIMS.DCCOUNCIL.GOV:443/documents/archive/../signed-act.pdf#notice"
    if role == "attachment":
        exclusion = {"otherDocuments": [{"documentTitle": "Attachment", "url": alias}]}
    else:
        exclusion = {"legislationHistory": [{"data": {"dCRegisterURL": alias}}]}
    signed = _signed_action(SIGNED)
    detail = {
        **exclusion,
        "legislationHistory": [signed, *exclusion.get("legislationHistory", [])],
    }
    documents = {SIGNED: JANUARY, alias: JANUARY}
    together, excluded, relisted = observe(
        Scrape(detail, documents, ()),
        Scrape(exclusion, documents, ()),
        Scrape({"legislationHistory": [signed]}, documents, ()),
    )
    if role == "attachment":
        _assert_selection(together, requested=(SIGNED,), chosen=(SIGNED_VERSION, JANUARY), after=JANUARY)
        assert together[5] == excluded[5] == relisted[5]
    else:
        _assert_selection(together)
        assert together[5] == []
    _assert_selection(excluded)
    _assert_selection(relisted)


def test_dc_last_fetched_current_signed_url_precedes_other_current_and_historical_urls(observe):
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
            result, before=MARCH, requested=(current,), chosen=current_text, after=MARCH,
        )
    _assert_selection(
        fallback, before=MARCH, requested=(current, unavailable, historical),
        chosen=current_text, after=MARCH,
    )


def test_dc_historical_http_keys_preserve_current_order_and_last_fetch_tie(observe, tmp_path):
    moved_signed = "/documents/moved-signed-act.pdf"
    historical_alias = "https://LIMS.DCCOUNCIL.GOV:443/documents/extra/../signed-act.pdf"
    current_alias = "https://LIMS.DCCOUNCIL.GOV:443/documents/extra/../moved-signed-act.pdf"
    unavailable = "/documents/unavailable-signed.pdf"
    initial = {"legislationHistory": [_signed_action(SIGNED)]}
    replacement = {
        "legislationTextUrl": moved_signed,
        "legislationHistory": [_signed_action(moved_signed), _signed_action(unavailable)],
    }
    observe(
        Scrape(initial, {SIGNED: JANUARY}, ()),
        Scrape(replacement, {moved_signed: MARCH}, ()),
    )
    with closing(sqlite3.connect(tmp_path / "bills.sqlite")) as conn, conn:
        # Reproduce pre-canonical role, current and alternate keys without rescraping.
        conn.execute("DELETE FROM dc_latest_text_fetches")
        conn.execute("DELETE FROM dc_current_versions WHERE source_url = ?", (_url(unavailable),))
        conn.execute(
            "UPDATE dc_current_versions SET source_url = ? WHERE source_url = ?",
            (f"{current_alias}#current", _url(moved_signed)),
        )
        conn.execute(
            "UPDATE dc_document_roles SET source_url = ? WHERE source_url = ?",
            (f"{historical_alias}#role", _url(SIGNED)),
        )
        conn.execute(
            "UPDATE dc_version_alternates SET source_url = ? WHERE source_url = ?",
            (f"{historical_alias}#alternate", _url(SIGNED)),
        )
        conn.execute("""
            INSERT INTO dc_version_alternates (bill_id, source_url, label, format)
            SELECT bill_id, ?, label, format FROM dc_version_alternates
             WHERE source_url = ?
            """, (_url(SIGNED) + "#second-alternate", f"{historical_alias}#alternate"))
        conn.execute("UPDATE bill_texts SET fetched_at = '2036-01-01 00:00:00'")
        conn.execute("UPDATE bill_texts SET fetched_at = '2036-01-02 00:00:00' WHERE source_url = ?", (_url(SIGNED),))

    alias_only_rescrape = {
        "legislationTextUrl": f"{current_alias}#display",
        "legislationHistory": [_signed_action(current_alias)],
    }
    current, fallback, outage = observe(
        Scrape(None, {moved_signed: MARCH}, ()),
        Scrape(None, {SIGNED: JANUARY, historical_alias: JANUARY}, ()),
        Scrape(alias_only_rescrape, {}, ()),
    )
    for observation, before, after, requested in (
        (current, MARCH, MARCH, (moved_signed,)),
        (fallback, MARCH, MARCH, (moved_signed, unavailable, SIGNED)),
        (outage, MARCH, MARCH, (moved_signed, unavailable, SIGNED)),
    ):
        expected = _expect((), before=before, requested=requested, after=after)
        actual_urls = [
            httpx.URL(args[0]).copy_with(fragment=None)
            for method, args, _ in observation[2] if method == "get"
        ]
        assert actual_urls == [httpx.URL(_url(url)) for url in requested]
        assert observation[1] == expected[1]
        assert observation[6] == expected[6]


def test_dc_displaced_url_alias_refreshes_the_alternate_label(observe, tmp_path):
    alternate = "/documents/displaced-act.pdf"
    alias = f"https://LIMS.DCCOUNCIL.GOV:443{alternate}#page=2"
    representative = "/documents/unavailable-act.pdf"

    def detail(label, url):
        return {"legislationHistory": [
            {"type": label, "actionURL": url},
            {"type": label, "actionURL": representative},
        ]}

    _, result = observe(
        Scrape(detail("SignedEnacted", alternate), None, ()),
        Scrape(detail("SIGNEDENACTED", alias), {alternate: JANUARY, alias: JANUARY}, ()),
    )
    _assert_selection(
        result, requested=(representative, alternate),
        chosen=(("SIGNEDENACTED", alternate, "pdf"), JANUARY), after=JANUARY,
    )
    with closing(sqlite3.connect(tmp_path / "bills.sqlite")) as conn:
        assert conn.execute("SELECT label FROM dc_version_alternates").fetchall() == [
            ("SIGNEDENACTED",),
        ]
