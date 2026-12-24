"""D.C. document selection through scrape, fetch, and diff precompute."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from importlib.util import find_spec
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urljoin

import pytest

REPO = Path(__file__).resolve().parents[3]
LIMS = "https://lims.dccouncil.gov"
INTRODUCED = "/documents/introduced.pdf"
INTRODUCED_HTML = "/documents/introduced.html"
SIGNED = "/documents/signed-act.pdf"
MOVED_SIGNED = "/documents/moved-signed-act.pdf"
ENROLLED = "/documents/enrollment.pdf"
MEMO = "/documents/memorandum.pdf"
NOTICE = "https://www.dcregs.dc.gov/NoticeDetail.aspx?NoticeId=N150834"
JANUARY = "This measure shall take effect on January 1, 2027."
FEBRUARY = "This measure shall take effect on February 1, 2027."
MARCH = "This measure shall take effect on March 1, 2027."

INTRODUCED_VERSION = ("legislation text", INTRODUCED, "pdf")
ENROLLMENT_VERSION = ("Enrollment", ENROLLED, "pdf")
SIGNED_VERSION = ("SignedEnacted", SIGNED, "pdf")
REGISTER_VERSION = ("DC Register", NOTICE, "html")
PUBLISHED_VERSION = ("ActPublished", NOTICE, "html")
MEMO_TITLE = "B26-0001_Memorandum"


def _axiom_module(name):
    return name == "axiom_bills" or name.startswith("axiom_bills.")


@contextmanager
def _isolated_axiom_imports():
    # Do not leak imports made with the stand-in parser into other tests.
    active = {name: mod for name, mod in sys.modules.items() if _axiom_module(name)}
    try:
        yield
    finally:
        for name, module in tuple(sys.modules.items()):
            if not _axiom_module(name) or active.get(name) is module:
                continue
            del sys.modules[name]
            # Undo new imports on existing parents as well.
            parent_name, _, child_name = name.rpartition(".")
            parent = active.get(parent_name)
            if getattr(parent, child_name, None) is module:
                delattr(parent, child_name)
        sys.modules.update(active)


@dataclass
class Scrape:
    detail: dict | None
    documents: dict[str, str] | None
    expected: tuple
    cached: tuple[tuple[str, str], ...] = ()
    legacy: bool = False


class _FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2027, 1, 1, tzinfo=tz)


def _replay(path, scrapes, monkeypatch, to_text, fetch_options):
    from axiom_bills._common import db, diff_precompute, models, text_fetcher
    from axiom_bills.jurisdictions.us_dc.bill import scrape

    with closing(sqlite3.connect(path)) as conn:
        for migration in ("001_init.sql", "004_encodings_and_citations.sql"):
            conn.executescript((REPO / "db" / "migrations" / migration).read_text())

    monkeypatch.setattr(diff_precompute, "datetime", _FixedDatetime)
    monkeypatch.setattr(
        diff_precompute,
        "fetch_corpus",
        Mock(side_effect=AssertionError("Date-only text must not query the corpus")),
    )
    monkeypatch.setattr(text_fetcher, "_to_text", to_text or (lambda format_, body: body.decode()))

    session = scrape.session_for_period(26)
    observations = []
    for step in scrapes:
        legacy_versions = ()
        if step.detail is not None:
            bill = scrape.parse_bill(
                {"legislationNumber": "B26-0001", **step.detail}, session=session
            )
            if step.legacy:
                legacy_versions = bill.versions
                bill.versions = []
            result = models.ScrapeResult(jurisdiction="us-dc", session=session, bills=[bill])
            db.write(result, path)
        with db.connect(path) as conn:
            bill_id = conn.execute("SELECT id FROM bills").fetchone()[0]
            for version in legacy_versions:
                conn.execute(
                    "INSERT INTO bill_versions (id, bill_id, label, source_url, format) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        version.label,
                        bill_id,
                        version.label,
                        version.source_url,
                        version.format,
                    ),
                )
            _seed_cache(conn, bill_id, step.cached)
            versions = _rows(
                conn, "SELECT label, source_url, format FROM bill_versions ORDER BY rowid"
            )
            pre_fetch = diff_precompute.compute_one_bill(conn, bill_id, db_path=path)
        if step.documents is None:
            observations.append((versions, pre_fetch))
            continue

        documents = {_url(url): text for url, text in step.documents.items()}

        def get(url, documents=documents):
            if url in documents:
                return SimpleNamespace(status_code=200, content=documents[url].encode())
            return SimpleNamespace(status_code=404, content=b"")

        http = Mock()
        http.get.side_effect = get
        monkeypatch.setattr(
            text_fetcher, "RateLimitedClient", lambda http=http, **_: http
        )
        counts = text_fetcher.fetch_for_jurisdiction("us-dc", db_path=path, **fetch_options)
        precompute_counts = diff_precompute.precompute_all(
            db_path=path, jurisdiction="us-dc"
        )
        with db.connect(path) as conn:
            observations.append(
                (
                    versions,
                    pre_fetch,
                    [(call[0], call.args, call.kwargs) for call in http.mock_calls],
                    counts,
                    precompute_counts,
                    _rows(
                        conn,
                        "SELECT version_label, source_url, format, text, text_sha256 "
                        "FROM bill_texts ORDER BY version_label",
                    ),
                    _rows(
                        conn,
                        "SELECT diffs, touches_corpus, touches_rulespec, "
                        "needs_new_encoding FROM bills",
                    ),
                )
            )
    return observations


def _rows(conn, sql):
    return [tuple(row) for row in conn.execute(sql)]


def _url(url):
    return urljoin(LIMS, url)


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _seed_cache(conn, bill_id, cached):
    for order, (url, text) in enumerate(cached, start=1):
        source_url = _url(url)
        label, format_ = conn.execute(
            "SELECT label, format FROM bill_versions WHERE bill_id = ? AND source_url = ?",
            (bill_id, source_url),
        ).fetchone()
        conn.execute(
            "INSERT INTO bill_texts (id, bill_id, version_label, source_url, format, "
            "text, text_sha256, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                label,
                bill_id,
                label,
                source_url,
                format_,
                text,
                _sha(text),
                f"2026-10-{order:02d} 00:00:00",
            ),
        )


def _stub_parser_if_missing(monkeypatch):
    if find_spec("selectolax") is None:
        # Version extraction does not call the parser, and document responses
        # below are already plaintext. The parser-dependent tests run in CI.
        parser = ModuleType("selectolax.parser")

        def unexpected_parser(*args, **kwargs):
            pytest.fail("Version selection must not call the parser")

        parser.HTMLParser = unexpected_parser
        monkeypatch.setitem(sys.modules, "selectolax.parser", parser)


@pytest.fixture
def observe(tmp_path, monkeypatch):
    _stub_parser_if_missing(monkeypatch)

    def run(*steps, to_text=None, **fetch_options):
        with _isolated_axiom_imports(), monkeypatch.context() as working_tree:
            return _replay(str(tmp_path / "bills.sqlite"), steps, working_tree, to_text, fetch_options)

    return run


@pytest.fixture
def replay(observe):
    def check(*steps):
        assert observe(*steps) == [step.expected for step in steps]

    return check


def _diff(text):
    dates = {
        None: None,
        JANUARY: "2027-01-01",
        FEBRUARY: "2027-02-01",
        MARCH: "2027-03-01",
    }
    return {
        "sections": [],
        "source_text_sha256": _sha(text) if text else None,
        "computed_at": "2027-01-01T00:00:00+00:00",
        "statutory_effective_from": dates[text],
    }


def _expect(versions, *, before=None, requested=None, fetched=False, stored=(), after=None, alternates=0):
    rows = [(label, _url(url), format_) for label, url, format_ in versions]
    if requested is None:
        return rows, _diff(before)
    return (
        rows,
        _diff(before),
        [("get", (_url(url),), {}) for url in requested] + [("close", (), {})],
        {
            "bills_seen": 1,
            "versions_seen": len(versions) + alternates,
            "fetched": int(fetched),
            "skipped": int(not fetched),
            "unreadable_format": 0,
        },
        {"bills": 1, "with_sections": 0, "with_ops": 0},
        sorted(
            (label, _url(url), format_, text, _sha(text))
            for (label, url, format_), text in stored
        ),
        [(json.dumps(_diff(after)), 0, 0, 0)],
    )


def _enrollment_action(url=ENROLLED):
    return {
        "type": "MeetingVoting",
        "data": {
            "meetingActions": [{"documentType": "Enrollment", "documentUrl": url}]
        },
    }


def _lims_detail(memo_title=MEMO_TITLE, *, signed=SIGNED):
    return {
        "legislationTextUrl": INTRODUCED,
        "legislationHistory": [
            {"type": "Introduction", "actionURL": INTRODUCED},
            _enrollment_action(),
            {"type": "SignedEnacted", "actionURL": signed},
            {"type": "ActPublished", "data": {"dCRegisterURL": NOTICE}},
        ],
        "otherDocuments": [{"documentTitle": memo_title, "url": MEMO}],
    }


def _lims_versions(memo_title=MEMO_TITLE, *, signed=SIGNED_VERSION, register=REGISTER_VERSION):
    return (
        INTRODUCED_VERSION,
        ENROLLMENT_VERSION,
        signed,
        register,
        (memo_title, MEMO, "pdf"),
    )


@pytest.mark.parametrize("memo_title", ["B26-0001_Public_Law_Memorandum", "Public_Law.pdf"])
def test_dc_attachment_selection(replay, memo_title):
    memo = (memo_title, MEMO, "pdf")
    signed = "/downloads/LIMS/12345/Signed_Act/B26-0001.pdf?Id=1000"
    signed_version = ("SignedEnacted", signed, "pdf")
    replay(
        Scrape(
            _lims_detail(memo_title, signed=signed),
            {MEMO: JANUARY, signed: FEBRUARY},
            _expect(
                _lims_versions(memo_title, signed=signed_version),
                before=FEBRUARY,
                requested=(signed,),
                fetched=True,
                stored=((signed_version, FEBRUARY), (memo, JANUARY)),
                after=FEBRUARY,
            ),
            cached=((signed, FEBRUARY), (MEMO, JANUARY)),
        )
    )


@pytest.mark.parametrize(
    ("documents", "requested", "selected"),
    [
        pytest.param(
            {MEMO: JANUARY, ENROLLED: FEBRUARY, INTRODUCED: MARCH},
            (SIGNED, ENROLLED),
            FEBRUARY,
            id="enrollment-available",
        ),
        pytest.param({MEMO: JANUARY}, (SIGNED, ENROLLED, INTRODUCED), None, id="memo-only"),
        pytest.param({NOTICE: JANUARY}, (SIGNED, ENROLLED, INTRODUCED), None, id="register-only"),
    ],
)
def test_dc_fallback(replay, documents, requested, selected):
    replay(
        Scrape(
            _lims_detail(),
            documents,
            _expect(
                _lims_versions(),
                requested=requested,
                fetched=selected is not None,
                stored=((ENROLLMENT_VERSION, FEBRUARY),) if selected else (),
                after=selected,
            ),
        )
    )


def test_dc_enrollment_and_attachment_share_label(replay):
    detail = _lims_detail(memo_title="Enrollment")
    versions = (
        INTRODUCED_VERSION,
        ENROLLMENT_VERSION,
        SIGNED_VERSION,
        REGISTER_VERSION,
    )
    replay(
        Scrape(
            detail,
            {MEMO: JANUARY, ENROLLED: FEBRUARY, INTRODUCED: MARCH},
            _expect(
                versions,
                requested=(SIGNED, ENROLLED),
                fetched=True,
                stored=((ENROLLMENT_VERSION, FEBRUARY),),
                after=FEBRUARY,
            ),
        )
    )


@pytest.mark.parametrize("label", ["Enrollment", "enrollment", "ENROLLMENT", "[Enrollment]"])
@pytest.mark.parametrize("scenario", ["legacy", "rescraped", "rescraped-introduced-moved"])
def test_dc_enrollment_attachment(replay, label, scenario):
    draft = ("Introduced in Council", INTRODUCED_HTML, "html")
    memo = (label, MEMO, "pdf")
    attachment = {"documentTitle": label, "url": MEMO}
    detail = {
        "legislationHistory": [{"type": draft[0], "actionURL": INTRODUCED_HTML}],
        "otherDocuments": [attachment],
    }
    if scenario == "legacy":
        replay(
            Scrape(
                detail,
                {INTRODUCED_HTML: FEBRUARY, MEMO: JANUARY},
                _expect(
                    (draft, memo),
                    requested=(INTRODUCED_HTML,),
                    fetched=True,
                    stored=((draft, FEBRUARY),),
                    after=FEBRUARY,
                ),
                legacy=True,
            )
        )
        return

    new_url = "/documents/moved.html" if scenario.endswith("moved") else INTRODUCED_HTML
    current_draft = (draft[0], new_url, "html")
    rescanned = {
        "legislationHistory": [{"type": draft[0], "actionURL": new_url}],
        "otherDocuments": [{**attachment, "documentTypeName": "Memorandum"}],
    }
    replay(
        Scrape(
            detail,
            None,
            _expect((draft, memo), before=FEBRUARY),
            cached=((INTRODUCED_HTML, FEBRUARY), (MEMO, JANUARY)),
            legacy=True,
        ),
        Scrape(
            rescanned,
            {new_url: FEBRUARY, MEMO: JANUARY},
            _expect(
                (current_draft, memo),
                before=FEBRUARY,
                requested=(new_url,),
                fetched=True,
                stored=((current_draft, FEBRUARY), (memo, JANUARY)),
                after=FEBRUARY,
                alternates=int(new_url != INTRODUCED_HTML),
            ),
        ),
    )


@pytest.mark.parametrize("rescraped", [False, True], ids=["fresh", "rescrape"])
def test_dc_register_duplicate(replay, rescraped):
    detail = _lims_detail()
    detail["legislationHistory"][-1]["actionURL"] = NOTICE
    versions = _lims_versions(register=PUBLISHED_VERSION)
    previous = {"legislationHistory": [{"type": "ActPublished", "actionURL": NOTICE}]}
    initial = (
        (Scrape(previous, None, _expect((PUBLISHED_VERSION,))),) if rescraped else ()
    )
    if rescraped:
        versions = (PUBLISHED_VERSION, *(v for v in versions if v != PUBLISHED_VERSION))
    replay(
        *initial,
        Scrape(
            detail,
            {NOTICE: JANUARY},
            _expect(versions, requested=(SIGNED, ENROLLED, INTRODUCED)),
        ),
    )


@pytest.mark.parametrize(
    "field", ["actionURL", "documentURL", "documentUrl", "legislationTextUrl"]
)
@pytest.mark.parametrize("register_first", [False, True], ids=["alias-first", "register-first"])
@pytest.mark.parametrize("relative", [False, True], ids=["absolute", "relative"])
def test_dc_register_alias_fields(replay, field, register_first, relative):
    notice_path = "/documents/150834.html"
    notice_url = f"{LIMS}{notice_path}"
    duplicate = notice_path if relative else notice_url
    alias = {"type": "ActPublished"}
    register = {"data": {"dCRegisterURL": notice_url}}
    history = [register, alias] if register_first else [alias, register]
    detail = {
        "legislationHistory": [*history, {"type": "SignedEnacted", "actionURL": SIGNED}]
    }
    label = "ActPublished"
    if field == "actionURL":
        alias[field] = duplicate
    elif field == "documentURL":
        alias["data"] = {field: duplicate}
    elif field == "documentUrl":
        alias["data"] = {"meetingActions": [{field: duplicate}]}
        label = "meeting document"
    else:
        detail[field] = duplicate
        label = "legislation text"
    if register_first and field != "legislationTextUrl":
        label = "DC Register"
    replay(
        Scrape(
            detail,
            {notice_url: JANUARY},
            _expect(((label, notice_url, "html"), SIGNED_VERSION), requested=(SIGNED,)),
        )
    )


def test_dc_register_relabel_on_rescrape(replay):
    previous = {"legislationHistory": [{"type": "ActPublished", "actionURL": NOTICE}]}
    rescanned = {
        "legislationTextUrl": NOTICE,
        "legislationHistory": [
            {
                "type": "ActPublished",
                "actionURL": NOTICE,
                "data": {"dCRegisterURL": NOTICE},
            }
        ],
    }
    versions = (PUBLISHED_VERSION, ("legislation text", NOTICE, "html"))
    cached_notice = ((PUBLISHED_VERSION, JANUARY),)
    exclusion = _expect(versions, requested=(), stored=cached_notice)
    replay(
        Scrape(
            previous,
            {NOTICE: JANUARY},
            _expect(
                (PUBLISHED_VERSION,),
                requested=(NOTICE,),
                fetched=True,
                stored=cached_notice,
                after=JANUARY,
            ),
        ),
        Scrape(rescanned, {NOTICE: JANUARY}, exclusion),
        Scrape({}, {NOTICE: JANUARY}, exclusion),
    )


def test_dc_moved_signed_act(replay):
    moved = ("SignedEnacted", MOVED_SIGNED, "pdf")
    disqualified = _lims_detail(signed=MOVED_SIGNED)
    disqualified["legislationHistory"][-1]["data"]["dCRegisterURL"] = SIGNED
    stored = ((SIGNED_VERSION, JANUARY), (INTRODUCED_VERSION, FEBRUARY))
    replay(
        Scrape(
            _lims_detail(),
            {SIGNED: JANUARY, INTRODUCED: FEBRUARY},
            _expect(
                _lims_versions(),
                requested=(SIGNED,),
                fetched=True,
                stored=((SIGNED_VERSION, JANUARY),),
                after=JANUARY,
            ),
        ),
        Scrape(
            _lims_detail(signed=MOVED_SIGNED),
            {INTRODUCED: FEBRUARY},
            _expect(
                _lims_versions(signed=moved),
                before=JANUARY,
                requested=(MOVED_SIGNED, SIGNED, ENROLLED, INTRODUCED),
                fetched=True,
                stored=stored,
                after=JANUARY,
                alternates=1,
            ),
        ),
        Scrape(
            disqualified,
            {INTRODUCED: FEBRUARY},
            _expect(
                _lims_versions(signed=moved, register=("DC Register", SIGNED, "pdf")),
                before=FEBRUARY,
                requested=(MOVED_SIGNED, ENROLLED, INTRODUCED),
                fetched=True,
                stored=stored,
                after=FEBRUARY,
            ),
        ),
    )


@pytest.mark.parametrize("legacy", [False, True], ids=["tracked", "legacy"])
def test_dc_new_signed_role_requires_successful_refetch(replay, legacy):
    initial = {"legislationTextUrl": INTRODUCED}
    relabelled = {
        **initial,
        "legislationHistory": [
            {"type": "SignedEnacted", "actionURL": INTRODUCED},
            _enrollment_action(),
        ],
    }
    versions = (INTRODUCED_VERSION, ENROLLMENT_VERSION)
    primary_cache = ((INTRODUCED_VERSION, JANUARY),)
    both_cached = (*primary_cache, (ENROLLMENT_VERSION, FEBRUARY))
    replay(
        Scrape(
            initial,
            {INTRODUCED: JANUARY},
            _expect(
                (INTRODUCED_VERSION,),
                requested=(INTRODUCED,),
                fetched=True,
                stored=primary_cache,
                after=JANUARY,
            ),
            legacy=legacy,
        ),
        Scrape(
            relabelled,
            {ENROLLED: FEBRUARY},
            _expect(
                versions,
                before=JANUARY,
                requested=(INTRODUCED, ENROLLED),
                fetched=True,
                stored=both_cached,
                after=FEBRUARY,
            ),
        ),
        Scrape(
            relabelled,
            {INTRODUCED: JANUARY, ENROLLED: FEBRUARY},
            _expect(
                versions,
                before=FEBRUARY,
                requested=(INTRODUCED,),
                fetched=True,
                stored=both_cached,
                after=JANUARY,
            ),
        ),
    )


def test_dc_legacy_enrollment_recovers_role_from_lims_path(replay):
    enrolled = "/downloads/LIMS/12345/Meeting1/Enrollment/B26-0001-Enrollment.pdf?Id=1000"
    draft = ("legislation text", INTRODUCED_HTML, "html")
    enrollment = ("Enrollment", enrolled, "pdf")
    replay(
        Scrape(
            {
                "legislationTextUrl": INTRODUCED_HTML,
                "legislationHistory": [_enrollment_action(enrolled)],
            },
            {INTRODUCED_HTML: JANUARY, enrolled: FEBRUARY},
            _expect(
                (draft, enrollment),
                before=FEBRUARY,
                requested=(enrolled,),
                fetched=True,
                stored=((draft, JANUARY), (enrollment, FEBRUARY)),
                after=FEBRUARY,
            ),
            cached=((enrolled, FEBRUARY), (INTRODUCED_HTML, JANUARY)),
            legacy=True,
        )
    )
