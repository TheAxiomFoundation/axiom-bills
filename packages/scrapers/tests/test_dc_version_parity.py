"""Replay D.C. document inputs against fixed expectations from main."""

from __future__ import annotations

import hashlib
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

INTRODUCED = "/documents/introduced.pdf"
SIGNED = "/documents/signed-act.pdf"
ENROLLED = "/documents/enrollment.pdf"
MEMO = "/documents/memorandum.pdf"
NOTICE = "https://www.dcregs.dc.gov/NoticeDetail.aspx?NoticeId=N150834"
JANUARY = "This measure shall take effect on January 1, 2027."
FEBRUARY = "This measure shall take effect on February 1, 2027."
MARCH = "This measure shall take effect on March 1, 2027."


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
    detail: dict
    documents: dict[str, str] | None
    cached: tuple[tuple[str, str], ...] = ()


class _FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2027, 1, 1, tzinfo=tz)


def _replay(path, scrapes, monkeypatch):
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
    monkeypatch.setattr(text_fetcher, "_to_text", lambda format_, body: body.decode())

    session = scrape.session_for_period(26)
    bill = models.Bill(
        jurisdiction="us-dc",
        session_name=session.name,
        chamber=models.Chamber.JOINT,
        number="B26-0001",
        source_url=f"{scrape.ROOT}/Legislation/B26-0001",
    )
    result = models.ScrapeResult(jurisdiction="us-dc", session=session, bills=[bill])

    observations = []
    for step in scrapes:
        bill.versions = scrape._versions(step.detail)
        db.write(result, path)
        # Some cases already have cached competing editions before a download.
        with db.connect(path) as conn:
            bill_id = conn.execute("SELECT id FROM bills").fetchone()[0]
            _seed_cache(conn, bill_id, bill.versions, step.cached, scrape.ROOT)
            versions = _rows(
                conn,
                "SELECT label, source_url, format FROM bill_versions ORDER BY rowid",
            )
            pre_fetch = diff_precompute.compute_one_bill(conn, bill_id, db_path=path)
        if step.documents is None:
            observations.append((versions, pre_fetch))
            continue

        documents = {
            urljoin(scrape.ROOT, url): text for url, text in step.documents.items()
        }

        def get(url, documents=documents):
            if url in documents:
                return SimpleNamespace(status_code=200, content=documents[url].encode())
            return SimpleNamespace(status_code=404, content=b"")

        http = Mock()
        http.get.side_effect = get
        monkeypatch.setattr(
            text_fetcher, "RateLimitedClient", lambda http=http, **_: http
        )
        counts = text_fetcher.fetch_for_jurisdiction("us-dc", db_path=path)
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


def _seed_cache(conn, bill_id, versions, cached, root):
    versions_by_url = {version.source_url: version for version in versions}
    for order, (url, text) in enumerate(cached, start=1):
        version = versions_by_url[urljoin(root, url)]
        conn.execute(
            "INSERT INTO bill_texts (id, bill_id, version_label, source_url, format, "
            "text, text_sha256, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                version.label,
                bill_id,
                version.label,
                version.source_url,
                version.format,
                text,
                hashlib.sha256(text.encode()).hexdigest(),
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
def assert_main_parity(request, tmp_path, monkeypatch):
    _stub_parser_if_missing(monkeypatch)

    def compare(*scrapes):
        with _isolated_axiom_imports(), monkeypatch.context() as working_tree:
            actual = _replay(
                str(tmp_path / "working-tree.sqlite"), scrapes, working_tree
            )
        assert actual == EXPECTED[request.node.name]

    return compare


def _lims_detail(memo_title="B26-0001_Memorandum", *, signed=SIGNED):
    return {
        "legislationTextUrl": INTRODUCED,
        "legislationHistory": [
            {"type": "Introduction", "actionURL": INTRODUCED},
            {
                "type": "MeetingVoting",
                "data": {
                    "meetingActions": [
                        {"documentType": "Enrollment", "documentUrl": ENROLLED}
                    ]
                },
            },
            {"type": "SignedEnacted", "actionURL": signed},
            {"type": "ActPublished", "data": {"dCRegisterURL": NOTICE}},
        ],
        "otherDocuments": [{"documentTitle": memo_title, "url": MEMO}],
    }


@pytest.mark.parametrize(
    "memo_title", ["B26-0001_Public_Law_Memorandum", "Public_Law.pdf"]
)
def test_dc_attachment_selection_matches_main(assert_main_parity, memo_title):
    assert_main_parity(
        Scrape(
            _lims_detail(memo_title),
            {MEMO: JANUARY, SIGNED: FEBRUARY},
            cached=((SIGNED, FEBRUARY), (MEMO, JANUARY)),
        ),
    )


@pytest.mark.parametrize(
    "documents",
    [
        pytest.param(
            {MEMO: JANUARY, ENROLLED: FEBRUARY, INTRODUCED: MARCH},
            id="enrollment-available",
        ),
        pytest.param({MEMO: JANUARY}, id="memo-only"),
        pytest.param({NOTICE: JANUARY}, id="register-only"),
    ],
)
def test_dc_fallback_matches_main(assert_main_parity, documents):
    assert_main_parity(Scrape(_lims_detail(), documents))


@pytest.mark.parametrize(
    "label", ["Enrollment", "enrollment", "ENROLLMENT", "[Enrollment]"]
)
@pytest.mark.parametrize(
    "scenario", ["legacy", "rescraped", "rescraped-introduced-moved"]
)
def test_dc_enrollment_attachment_matches_main(assert_main_parity, label, scenario):
    introduced = "/documents/introduced.html"
    attachment = {"documentTitle": label, "url": MEMO}
    detail = {
        "legislationHistory": [
            {"type": "Introduced in Council", "actionURL": introduced}
        ],
        "otherDocuments": [attachment],
    }
    if scenario == "legacy":
        assert_main_parity(Scrape(detail, {introduced: FEBRUARY, MEMO: JANUARY}))
        return

    current = "/documents/moved.html" if scenario.endswith("moved") else introduced
    rescanned = {
        "legislationHistory": [{"type": "Introduced in Council", "actionURL": current}],
        "otherDocuments": [{**attachment, "documentTypeName": "Memorandum"}],
    }
    assert_main_parity(
        Scrape(detail, None, cached=((introduced, FEBRUARY), (MEMO, JANUARY))),
        Scrape(rescanned, {current: FEBRUARY, MEMO: JANUARY}),
    )


@pytest.mark.parametrize("rescraped", [False, True], ids=["fresh", "rescrape"])
def test_dc_register_duplicate_matches_main(assert_main_parity, rescraped):
    detail = _lims_detail()
    detail["legislationHistory"][-1]["actionURL"] = NOTICE
    previous = {"legislationHistory": [{"type": "ActPublished", "actionURL": NOTICE}]}
    initial = (Scrape(previous, None),) if rescraped else ()
    assert_main_parity(*initial, Scrape(detail, {NOTICE: JANUARY}))


@pytest.mark.parametrize(
    "field", ["actionURL", "documentURL", "documentUrl", "legislationTextUrl"]
)
@pytest.mark.parametrize(
    "register_first", [False, True], ids=["alias-first", "register-first"]
)
@pytest.mark.parametrize("relative", [False, True], ids=["absolute", "relative"])
def test_dc_register_alias_fields_match_main(
    assert_main_parity, field, register_first, relative
):
    notice_path = "/documents/150834.html"
    notice_url = f"https://lims.dccouncil.gov{notice_path}"
    duplicate = notice_path if relative else notice_url
    alias = {"type": "ActPublished"}
    register = {"data": {"dCRegisterURL": notice_url}}
    history = [register, alias] if register_first else [alias, register]
    detail = {
        "legislationHistory": [*history, {"type": "SignedEnacted", "actionURL": SIGNED}]
    }
    if field == "actionURL":
        alias[field] = duplicate
    elif field == "documentURL":
        alias["data"] = {field: duplicate}
    elif field == "documentUrl":
        alias["data"] = {"meetingActions": [{field: duplicate}]}
    else:
        detail[field] = duplicate
    assert_main_parity(Scrape(detail, {notice_url: JANUARY}))


def test_dc_register_relabel_on_rescrape_matches_main(assert_main_parity):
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
    assert_main_parity(
        Scrape(previous, {NOTICE: JANUARY}), Scrape(rescanned, {NOTICE: JANUARY})
    )


def test_dc_moved_signed_act_matches_main(assert_main_parity):
    assert_main_parity(
        Scrape(_lims_detail(), {SIGNED: JANUARY, INTRODUCED: FEBRUARY}),
        Scrape(
            _lims_detail(signed="/documents/moved-signed-act.pdf"),
            {INTRODUCED: FEBRUARY},
        ),
    )


# BEGIN GENERATED EXPECTATIONS
# Frozen from f136d678deba96053dc8ed6d86892f7902a2089a by .hub-scratch/generate_dc_parity_expected.py.
# Identical observation fields share literal values; each case lists the
# observed fields in replay order, including intermediate rescrape steps.

VERSION_ROWS = [
    [
        (
            "legislation text",
            "https://lims.dccouncil.gov/documents/introduced.pdf",
            "pdf",
        ),
        ("Enrollment", "https://lims.dccouncil.gov/documents/enrollment.pdf", "pdf"),
        ("SignedEnacted", "https://lims.dccouncil.gov/documents/signed-act.pdf", "pdf"),
        (
            "DC Register",
            "https://www.dcregs.dc.gov/NoticeDetail.aspx?NoticeId=N150834",
            "html",
        ),
        (
            "B26-0001_Public_Law_Memorandum",
            "https://lims.dccouncil.gov/documents/memorandum.pdf",
            "pdf",
        ),
    ],
    [
        (
            "legislation text",
            "https://lims.dccouncil.gov/documents/introduced.pdf",
            "pdf",
        ),
        ("Enrollment", "https://lims.dccouncil.gov/documents/enrollment.pdf", "pdf"),
        ("SignedEnacted", "https://lims.dccouncil.gov/documents/signed-act.pdf", "pdf"),
        (
            "DC Register",
            "https://www.dcregs.dc.gov/NoticeDetail.aspx?NoticeId=N150834",
            "html",
        ),
        (
            "Public_Law.pdf",
            "https://lims.dccouncil.gov/documents/memorandum.pdf",
            "pdf",
        ),
    ],
    [
        (
            "Introduced in Council",
            "https://lims.dccouncil.gov/documents/introduced.html",
            "html",
        ),
        ("Enrollment", "https://lims.dccouncil.gov/documents/memorandum.pdf", "pdf"),
    ],
    [
        (
            "Introduced in Council",
            "https://lims.dccouncil.gov/documents/introduced.html",
            "html",
        ),
        ("enrollment", "https://lims.dccouncil.gov/documents/memorandum.pdf", "pdf"),
    ],
    [
        (
            "Introduced in Council",
            "https://lims.dccouncil.gov/documents/introduced.html",
            "html",
        ),
        ("ENROLLMENT", "https://lims.dccouncil.gov/documents/memorandum.pdf", "pdf"),
    ],
    [
        (
            "Introduced in Council",
            "https://lims.dccouncil.gov/documents/introduced.html",
            "html",
        ),
        ("[Enrollment]", "https://lims.dccouncil.gov/documents/memorandum.pdf", "pdf"),
    ],
    [
        (
            "Introduced in Council",
            "https://lims.dccouncil.gov/documents/moved.html",
            "html",
        ),
        ("Enrollment", "https://lims.dccouncil.gov/documents/memorandum.pdf", "pdf"),
    ],
    [
        (
            "Introduced in Council",
            "https://lims.dccouncil.gov/documents/moved.html",
            "html",
        ),
        ("enrollment", "https://lims.dccouncil.gov/documents/memorandum.pdf", "pdf"),
    ],
    [
        (
            "Introduced in Council",
            "https://lims.dccouncil.gov/documents/moved.html",
            "html",
        ),
        ("ENROLLMENT", "https://lims.dccouncil.gov/documents/memorandum.pdf", "pdf"),
    ],
    [
        (
            "Introduced in Council",
            "https://lims.dccouncil.gov/documents/moved.html",
            "html",
        ),
        ("[Enrollment]", "https://lims.dccouncil.gov/documents/memorandum.pdf", "pdf"),
    ],
    [
        (
            "legislation text",
            "https://lims.dccouncil.gov/documents/introduced.pdf",
            "pdf",
        ),
        ("Enrollment", "https://lims.dccouncil.gov/documents/enrollment.pdf", "pdf"),
        ("SignedEnacted", "https://lims.dccouncil.gov/documents/signed-act.pdf", "pdf"),
        (
            "DC Register",
            "https://www.dcregs.dc.gov/NoticeDetail.aspx?NoticeId=N150834",
            "html",
        ),
        (
            "B26-0001_Memorandum",
            "https://lims.dccouncil.gov/documents/memorandum.pdf",
            "pdf",
        ),
    ],
    [
        (
            "legislation text",
            "https://lims.dccouncil.gov/documents/introduced.pdf",
            "pdf",
        ),
        ("Enrollment", "https://lims.dccouncil.gov/documents/enrollment.pdf", "pdf"),
        (
            "SignedEnacted",
            "https://lims.dccouncil.gov/documents/moved-signed-act.pdf",
            "pdf",
        ),
        (
            "DC Register",
            "https://www.dcregs.dc.gov/NoticeDetail.aspx?NoticeId=N150834",
            "html",
        ),
        (
            "B26-0001_Memorandum",
            "https://lims.dccouncil.gov/documents/memorandum.pdf",
            "pdf",
        ),
    ],
    [
        ("ActPublished", "https://lims.dccouncil.gov/documents/150834.html", "html"),
        ("SignedEnacted", "https://lims.dccouncil.gov/documents/signed-act.pdf", "pdf"),
    ],
    [
        (
            "meeting document",
            "https://lims.dccouncil.gov/documents/150834.html",
            "html",
        ),
        ("SignedEnacted", "https://lims.dccouncil.gov/documents/signed-act.pdf", "pdf"),
    ],
    [
        (
            "legislation text",
            "https://lims.dccouncil.gov/documents/150834.html",
            "html",
        ),
        ("SignedEnacted", "https://lims.dccouncil.gov/documents/signed-act.pdf", "pdf"),
    ],
    [
        ("DC Register", "https://lims.dccouncil.gov/documents/150834.html", "html"),
        ("SignedEnacted", "https://lims.dccouncil.gov/documents/signed-act.pdf", "pdf"),
    ],
    [
        (
            "legislation text",
            "https://lims.dccouncil.gov/documents/introduced.pdf",
            "pdf",
        ),
        ("Enrollment", "https://lims.dccouncil.gov/documents/enrollment.pdf", "pdf"),
        ("SignedEnacted", "https://lims.dccouncil.gov/documents/signed-act.pdf", "pdf"),
        (
            "ActPublished",
            "https://www.dcregs.dc.gov/NoticeDetail.aspx?NoticeId=N150834",
            "html",
        ),
        (
            "B26-0001_Memorandum",
            "https://lims.dccouncil.gov/documents/memorandum.pdf",
            "pdf",
        ),
    ],
    [
        (
            "ActPublished",
            "https://www.dcregs.dc.gov/NoticeDetail.aspx?NoticeId=N150834",
            "html",
        )
    ],
    [
        (
            "ActPublished",
            "https://www.dcregs.dc.gov/NoticeDetail.aspx?NoticeId=N150834",
            "html",
        ),
        (
            "legislation text",
            "https://lims.dccouncil.gov/documents/introduced.pdf",
            "pdf",
        ),
        ("Enrollment", "https://lims.dccouncil.gov/documents/enrollment.pdf", "pdf"),
        ("SignedEnacted", "https://lims.dccouncil.gov/documents/signed-act.pdf", "pdf"),
        (
            "B26-0001_Memorandum",
            "https://lims.dccouncil.gov/documents/memorandum.pdf",
            "pdf",
        ),
    ],
    [
        (
            "ActPublished",
            "https://www.dcregs.dc.gov/NoticeDetail.aspx?NoticeId=N150834",
            "html",
        ),
        (
            "legislation text",
            "https://www.dcregs.dc.gov/NoticeDetail.aspx?NoticeId=N150834",
            "html",
        ),
    ],
]

PRE_FETCH = [
    {
        "sections": [],
        "source_text_sha256": "5c1dd1f2dff2b18c58b76454d7ac99ceaa25a09fc13a9e72ff0a70ec9f32fd98",
        "computed_at": "2027-01-01T00:00:00+00:00",
        "statutory_effective_from": "2027-02-01",
    },
    {
        "sections": [],
        "source_text_sha256": None,
        "computed_at": "2027-01-01T00:00:00+00:00",
        "statutory_effective_from": None,
    },
    {
        "sections": [],
        "source_text_sha256": "49277792f5d59dc2379fd22cd8547fabe3a757012bc9d720af12b47275f32952",
        "computed_at": "2027-01-01T00:00:00+00:00",
        "statutory_effective_from": "2027-01-01",
    },
]

HTTP_CALLS = [
    [
        ("get", ("https://lims.dccouncil.gov/documents/signed-act.pdf",), {}),
        ("close", (), {}),
    ],
    [
        ("get", ("https://lims.dccouncil.gov/documents/introduced.html",), {}),
        ("close", (), {}),
    ],
    [
        ("get", ("https://lims.dccouncil.gov/documents/moved.html",), {}),
        ("close", (), {}),
    ],
    [
        ("get", ("https://lims.dccouncil.gov/documents/moved-signed-act.pdf",), {}),
        ("close", (), {}),
    ],
    [
        ("get", ("https://www.dcregs.dc.gov/NoticeDetail.aspx?NoticeId=N150834",), {}),
        ("close", (), {}),
    ],
]

FETCH_COUNTS = [
    {"bills_seen": 1, "versions_seen": 5, "fetched": 1, "skipped": 0},
    {"bills_seen": 1, "versions_seen": 2, "fetched": 1, "skipped": 0},
    {"bills_seen": 1, "versions_seen": 5, "fetched": 0, "skipped": 1},
    {"bills_seen": 1, "versions_seen": 2, "fetched": 0, "skipped": 1},
    {"bills_seen": 1, "versions_seen": 1, "fetched": 1, "skipped": 0},
]

PRECOMPUTE_COUNTS = [
    {"bills": 1, "with_sections": 0, "with_ops": 0},
]

CACHED_TEXT_ROWS = [
    [
        (
            "B26-0001_Public_Law_Memorandum",
            "https://lims.dccouncil.gov/documents/memorandum.pdf",
            "pdf",
            "This measure shall take effect on January 1, 2027.",
            "49277792f5d59dc2379fd22cd8547fabe3a757012bc9d720af12b47275f32952",
        ),
        (
            "SignedEnacted",
            "https://lims.dccouncil.gov/documents/signed-act.pdf",
            "pdf",
            "This measure shall take effect on February 1, 2027.",
            "5c1dd1f2dff2b18c58b76454d7ac99ceaa25a09fc13a9e72ff0a70ec9f32fd98",
        ),
    ],
    [
        (
            "Public_Law.pdf",
            "https://lims.dccouncil.gov/documents/memorandum.pdf",
            "pdf",
            "This measure shall take effect on January 1, 2027.",
            "49277792f5d59dc2379fd22cd8547fabe3a757012bc9d720af12b47275f32952",
        ),
        (
            "SignedEnacted",
            "https://lims.dccouncil.gov/documents/signed-act.pdf",
            "pdf",
            "This measure shall take effect on February 1, 2027.",
            "5c1dd1f2dff2b18c58b76454d7ac99ceaa25a09fc13a9e72ff0a70ec9f32fd98",
        ),
    ],
    [
        (
            "Introduced in Council",
            "https://lims.dccouncil.gov/documents/introduced.html",
            "html",
            "This measure shall take effect on February 1, 2027.",
            "5c1dd1f2dff2b18c58b76454d7ac99ceaa25a09fc13a9e72ff0a70ec9f32fd98",
        )
    ],
    [
        (
            "Enrollment",
            "https://lims.dccouncil.gov/documents/memorandum.pdf",
            "pdf",
            "This measure shall take effect on January 1, 2027.",
            "49277792f5d59dc2379fd22cd8547fabe3a757012bc9d720af12b47275f32952",
        ),
        (
            "Introduced in Council",
            "https://lims.dccouncil.gov/documents/introduced.html",
            "html",
            "This measure shall take effect on February 1, 2027.",
            "5c1dd1f2dff2b18c58b76454d7ac99ceaa25a09fc13a9e72ff0a70ec9f32fd98",
        ),
    ],
    [
        (
            "Introduced in Council",
            "https://lims.dccouncil.gov/documents/introduced.html",
            "html",
            "This measure shall take effect on February 1, 2027.",
            "5c1dd1f2dff2b18c58b76454d7ac99ceaa25a09fc13a9e72ff0a70ec9f32fd98",
        ),
        (
            "enrollment",
            "https://lims.dccouncil.gov/documents/memorandum.pdf",
            "pdf",
            "This measure shall take effect on January 1, 2027.",
            "49277792f5d59dc2379fd22cd8547fabe3a757012bc9d720af12b47275f32952",
        ),
    ],
    [
        (
            "ENROLLMENT",
            "https://lims.dccouncil.gov/documents/memorandum.pdf",
            "pdf",
            "This measure shall take effect on January 1, 2027.",
            "49277792f5d59dc2379fd22cd8547fabe3a757012bc9d720af12b47275f32952",
        ),
        (
            "Introduced in Council",
            "https://lims.dccouncil.gov/documents/introduced.html",
            "html",
            "This measure shall take effect on February 1, 2027.",
            "5c1dd1f2dff2b18c58b76454d7ac99ceaa25a09fc13a9e72ff0a70ec9f32fd98",
        ),
    ],
    [
        (
            "Introduced in Council",
            "https://lims.dccouncil.gov/documents/introduced.html",
            "html",
            "This measure shall take effect on February 1, 2027.",
            "5c1dd1f2dff2b18c58b76454d7ac99ceaa25a09fc13a9e72ff0a70ec9f32fd98",
        ),
        (
            "[Enrollment]",
            "https://lims.dccouncil.gov/documents/memorandum.pdf",
            "pdf",
            "This measure shall take effect on January 1, 2027.",
            "49277792f5d59dc2379fd22cd8547fabe3a757012bc9d720af12b47275f32952",
        ),
    ],
    [],
    [
        (
            "SignedEnacted",
            "https://lims.dccouncil.gov/documents/signed-act.pdf",
            "pdf",
            "This measure shall take effect on January 1, 2027.",
            "49277792f5d59dc2379fd22cd8547fabe3a757012bc9d720af12b47275f32952",
        )
    ],
    [
        (
            "ActPublished",
            "https://www.dcregs.dc.gov/NoticeDetail.aspx?NoticeId=N150834",
            "html",
            "This measure shall take effect on January 1, 2027.",
            "49277792f5d59dc2379fd22cd8547fabe3a757012bc9d720af12b47275f32952",
        )
    ],
]

PERSISTED_DIFF_ROWS = [
    [
        (
            '{"sections": [], "source_text_sha256": "5c1dd1f2dff2b18c58b76454d7ac99ceaa25a09fc13a9e72ff0a70ec9f32fd98", "computed_at": "2027-01-01T00:00:00+00:00", "statutory_effective_from": "2027-02-01"}',
            0,
            0,
            0,
        )
    ],
    [
        (
            '{"sections": [], "source_text_sha256": null, "computed_at": "2027-01-01T00:00:00+00:00", "statutory_effective_from": null}',
            0,
            0,
            0,
        )
    ],
    [
        (
            '{"sections": [], "source_text_sha256": "49277792f5d59dc2379fd22cd8547fabe3a757012bc9d720af12b47275f32952", "computed_at": "2027-01-01T00:00:00+00:00", "statutory_effective_from": "2027-01-01"}',
            0,
            0,
            0,
        )
    ],
]

# fmt: off
EXPECTED = {
    'test_dc_attachment_selection_matches_main[B26-0001_Public_Law_Memorandum]': [
        (VERSION_ROWS[0], PRE_FETCH[0], HTTP_CALLS[0], FETCH_COUNTS[0], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[0], PERSISTED_DIFF_ROWS[0]),
    ],
    'test_dc_attachment_selection_matches_main[Public_Law.pdf]': [
        (VERSION_ROWS[1], PRE_FETCH[0], HTTP_CALLS[0], FETCH_COUNTS[0], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[1], PERSISTED_DIFF_ROWS[0]),
    ],
    'test_dc_enrollment_attachment_matches_main[legacy-Enrollment]': [
        (VERSION_ROWS[2], PRE_FETCH[1], HTTP_CALLS[1], FETCH_COUNTS[1], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[2], PERSISTED_DIFF_ROWS[0]),
    ],
    'test_dc_enrollment_attachment_matches_main[legacy-enrollment]': [
        (VERSION_ROWS[3], PRE_FETCH[1], HTTP_CALLS[1], FETCH_COUNTS[1], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[2], PERSISTED_DIFF_ROWS[0]),
    ],
    'test_dc_enrollment_attachment_matches_main[legacy-ENROLLMENT]': [
        (VERSION_ROWS[4], PRE_FETCH[1], HTTP_CALLS[1], FETCH_COUNTS[1], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[2], PERSISTED_DIFF_ROWS[0]),
    ],
    'test_dc_enrollment_attachment_matches_main[legacy-[Enrollment]]': [
        (VERSION_ROWS[5], PRE_FETCH[1], HTTP_CALLS[1], FETCH_COUNTS[1], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[2], PERSISTED_DIFF_ROWS[0]),
    ],
    'test_dc_enrollment_attachment_matches_main[rescraped-Enrollment]': [
        (VERSION_ROWS[2], PRE_FETCH[0]),
        (VERSION_ROWS[2], PRE_FETCH[0], HTTP_CALLS[1], FETCH_COUNTS[1], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[3], PERSISTED_DIFF_ROWS[0]),
    ],
    'test_dc_enrollment_attachment_matches_main[rescraped-enrollment]': [
        (VERSION_ROWS[3], PRE_FETCH[0]),
        (VERSION_ROWS[3], PRE_FETCH[0], HTTP_CALLS[1], FETCH_COUNTS[1], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[4], PERSISTED_DIFF_ROWS[0]),
    ],
    'test_dc_enrollment_attachment_matches_main[rescraped-ENROLLMENT]': [
        (VERSION_ROWS[4], PRE_FETCH[0]),
        (VERSION_ROWS[4], PRE_FETCH[0], HTTP_CALLS[1], FETCH_COUNTS[1], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[5], PERSISTED_DIFF_ROWS[0]),
    ],
    'test_dc_enrollment_attachment_matches_main[rescraped-[Enrollment]]': [
        (VERSION_ROWS[5], PRE_FETCH[0]),
        (VERSION_ROWS[5], PRE_FETCH[0], HTTP_CALLS[1], FETCH_COUNTS[1], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[6], PERSISTED_DIFF_ROWS[0]),
    ],
    'test_dc_enrollment_attachment_matches_main[rescraped-introduced-moved-Enrollment]': [
        (VERSION_ROWS[2], PRE_FETCH[0]),
        (VERSION_ROWS[6], PRE_FETCH[0], HTTP_CALLS[2], FETCH_COUNTS[1], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[3], PERSISTED_DIFF_ROWS[0]),
    ],
    'test_dc_enrollment_attachment_matches_main[rescraped-introduced-moved-enrollment]': [
        (VERSION_ROWS[3], PRE_FETCH[0]),
        (VERSION_ROWS[7], PRE_FETCH[0], HTTP_CALLS[2], FETCH_COUNTS[1], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[4], PERSISTED_DIFF_ROWS[0]),
    ],
    'test_dc_enrollment_attachment_matches_main[rescraped-introduced-moved-ENROLLMENT]': [
        (VERSION_ROWS[4], PRE_FETCH[0]),
        (VERSION_ROWS[8], PRE_FETCH[0], HTTP_CALLS[2], FETCH_COUNTS[1], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[5], PERSISTED_DIFF_ROWS[0]),
    ],
    'test_dc_enrollment_attachment_matches_main[rescraped-introduced-moved-[Enrollment]]': [
        (VERSION_ROWS[5], PRE_FETCH[0]),
        (VERSION_ROWS[9], PRE_FETCH[0], HTTP_CALLS[2], FETCH_COUNTS[1], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[6], PERSISTED_DIFF_ROWS[0]),
    ],
    'test_dc_fallback_matches_main[enrollment-available]': [
        (VERSION_ROWS[10], PRE_FETCH[1], HTTP_CALLS[0], FETCH_COUNTS[2], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[7], PERSISTED_DIFF_ROWS[1]),
    ],
    'test_dc_fallback_matches_main[memo-only]': [
        (VERSION_ROWS[10], PRE_FETCH[1], HTTP_CALLS[0], FETCH_COUNTS[2], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[7], PERSISTED_DIFF_ROWS[1]),
    ],
    'test_dc_fallback_matches_main[register-only]': [
        (VERSION_ROWS[10], PRE_FETCH[1], HTTP_CALLS[0], FETCH_COUNTS[2], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[7], PERSISTED_DIFF_ROWS[1]),
    ],
    'test_dc_moved_signed_act_matches_main': [
        (VERSION_ROWS[10], PRE_FETCH[1], HTTP_CALLS[0], FETCH_COUNTS[0], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[8], PERSISTED_DIFF_ROWS[2]),
        (VERSION_ROWS[11], PRE_FETCH[2], HTTP_CALLS[3], FETCH_COUNTS[2], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[8], PERSISTED_DIFF_ROWS[2]),
    ],
    'test_dc_register_alias_fields_match_main[absolute-alias-first-actionURL]': [
        (VERSION_ROWS[12], PRE_FETCH[1], HTTP_CALLS[0], FETCH_COUNTS[3], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[7], PERSISTED_DIFF_ROWS[1]),
    ],
    'test_dc_register_alias_fields_match_main[absolute-alias-first-documentURL]': [
        (VERSION_ROWS[12], PRE_FETCH[1], HTTP_CALLS[0], FETCH_COUNTS[3], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[7], PERSISTED_DIFF_ROWS[1]),
    ],
    'test_dc_register_alias_fields_match_main[absolute-alias-first-documentUrl]': [
        (VERSION_ROWS[13], PRE_FETCH[1], HTTP_CALLS[0], FETCH_COUNTS[3], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[7], PERSISTED_DIFF_ROWS[1]),
    ],
    'test_dc_register_alias_fields_match_main[absolute-alias-first-legislationTextUrl]': [
        (VERSION_ROWS[14], PRE_FETCH[1], HTTP_CALLS[0], FETCH_COUNTS[3], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[7], PERSISTED_DIFF_ROWS[1]),
    ],
    'test_dc_register_alias_fields_match_main[absolute-register-first-actionURL]': [
        (VERSION_ROWS[15], PRE_FETCH[1], HTTP_CALLS[0], FETCH_COUNTS[3], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[7], PERSISTED_DIFF_ROWS[1]),
    ],
    'test_dc_register_alias_fields_match_main[absolute-register-first-documentURL]': [
        (VERSION_ROWS[15], PRE_FETCH[1], HTTP_CALLS[0], FETCH_COUNTS[3], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[7], PERSISTED_DIFF_ROWS[1]),
    ],
    'test_dc_register_alias_fields_match_main[absolute-register-first-documentUrl]': [
        (VERSION_ROWS[15], PRE_FETCH[1], HTTP_CALLS[0], FETCH_COUNTS[3], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[7], PERSISTED_DIFF_ROWS[1]),
    ],
    'test_dc_register_alias_fields_match_main[absolute-register-first-legislationTextUrl]': [
        (VERSION_ROWS[14], PRE_FETCH[1], HTTP_CALLS[0], FETCH_COUNTS[3], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[7], PERSISTED_DIFF_ROWS[1]),
    ],
    'test_dc_register_alias_fields_match_main[relative-alias-first-actionURL]': [
        (VERSION_ROWS[12], PRE_FETCH[1], HTTP_CALLS[0], FETCH_COUNTS[3], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[7], PERSISTED_DIFF_ROWS[1]),
    ],
    'test_dc_register_alias_fields_match_main[relative-alias-first-documentURL]': [
        (VERSION_ROWS[12], PRE_FETCH[1], HTTP_CALLS[0], FETCH_COUNTS[3], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[7], PERSISTED_DIFF_ROWS[1]),
    ],
    'test_dc_register_alias_fields_match_main[relative-alias-first-documentUrl]': [
        (VERSION_ROWS[13], PRE_FETCH[1], HTTP_CALLS[0], FETCH_COUNTS[3], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[7], PERSISTED_DIFF_ROWS[1]),
    ],
    'test_dc_register_alias_fields_match_main[relative-alias-first-legislationTextUrl]': [
        (VERSION_ROWS[14], PRE_FETCH[1], HTTP_CALLS[0], FETCH_COUNTS[3], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[7], PERSISTED_DIFF_ROWS[1]),
    ],
    'test_dc_register_alias_fields_match_main[relative-register-first-actionURL]': [
        (VERSION_ROWS[15], PRE_FETCH[1], HTTP_CALLS[0], FETCH_COUNTS[3], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[7], PERSISTED_DIFF_ROWS[1]),
    ],
    'test_dc_register_alias_fields_match_main[relative-register-first-documentURL]': [
        (VERSION_ROWS[15], PRE_FETCH[1], HTTP_CALLS[0], FETCH_COUNTS[3], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[7], PERSISTED_DIFF_ROWS[1]),
    ],
    'test_dc_register_alias_fields_match_main[relative-register-first-documentUrl]': [
        (VERSION_ROWS[15], PRE_FETCH[1], HTTP_CALLS[0], FETCH_COUNTS[3], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[7], PERSISTED_DIFF_ROWS[1]),
    ],
    'test_dc_register_alias_fields_match_main[relative-register-first-legislationTextUrl]': [
        (VERSION_ROWS[14], PRE_FETCH[1], HTTP_CALLS[0], FETCH_COUNTS[3], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[7], PERSISTED_DIFF_ROWS[1]),
    ],
    'test_dc_register_duplicate_matches_main[fresh]': [
        (VERSION_ROWS[16], PRE_FETCH[1], HTTP_CALLS[0], FETCH_COUNTS[2], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[7], PERSISTED_DIFF_ROWS[1]),
    ],
    'test_dc_register_duplicate_matches_main[rescrape]': [
        (VERSION_ROWS[17], PRE_FETCH[1]),
        (VERSION_ROWS[18], PRE_FETCH[1], HTTP_CALLS[0], FETCH_COUNTS[2], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[7], PERSISTED_DIFF_ROWS[1]),
    ],
    'test_dc_register_relabel_on_rescrape_matches_main': [
        (VERSION_ROWS[17], PRE_FETCH[1], HTTP_CALLS[4], FETCH_COUNTS[4], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[9], PERSISTED_DIFF_ROWS[2]),
        (VERSION_ROWS[19], PRE_FETCH[2], HTTP_CALLS[4], FETCH_COUNTS[1], PRECOMPUTE_COUNTS[0], CACHED_TEXT_ROWS[9], PERSISTED_DIFF_ROWS[2]),
    ],
}
# fmt: on
# END GENERATED EXPECTATIONS
