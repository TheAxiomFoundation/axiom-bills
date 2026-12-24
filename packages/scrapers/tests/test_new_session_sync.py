"""A session Supabase doesn't hold yet must not take over an older session's bills.

Bill numbers restart with each session. These tests run the real scrapers, the
real mapping and whole syncs against a stand-in database that enforces the
primary keys and the bills key (jurisdiction, session_id, chamber, number).
"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from axiom_bills._common import supabase_sync
from axiom_bills._common.db import connect, write, write_streaming
from axiom_bills._common.reconcile_llm import section_fingerprint
from axiom_bills._common.variants import FINGERPRINT_SCHEME
from axiom_bills.jurisdictions.us_federal.bill import scrape as federal
from axiom_bills.jurisdictions.us_md.bill.scrape import MarylandScraper

from . import remote_db_fake
from .new_york_fakes import make_db
from .test_hydrate_reconciliations import PAYLOAD, _encoded_section
from .test_maryland_scraper import ROW
from .test_section_preservation import _matched, _missed, _payload

remote_db = remote_db_fake.remote_db

NEW_YORK = ZoneInfo("America/New_York")


class FakeHttp:
    """Congress.gov with an H.R.1 and an S.1, and Maryland with two bills."""

    def get(self, url: str, **kwargs) -> httpx.Response:
        return httpx.Response(200, json=self._reply(url))

    def get_json(self, url: str, **kwargs):
        return self.get(url, **kwargs).json()

    @staticmethod
    def _reply(url: str):
        if "maryland" in url:
            return [ROW, {**ROW, "BillNumber": "SB0001"}]
        if url.endswith("/actions"):
            return {"actions": [{"actionDate": "2026-01-05", "text": "Introduced in House"}]}
        if url.endswith("/text"):
            return {"textVersions": []}
        if url.endswith("/1"):
            congress, bill_type, number = url.split("/")[-3:]
            return {"bill": {"congress": int(congress), "type": bill_type.upper(),
                             "number": number, "title": f"Title of {bill_type}/{number}"}}
        return {"bills": [{"type": "HR", "number": "1"}, {"type": "S", "number": "1"}]}


def _on(monkeypatch, now: datetime) -> None:
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            # Without a zone, answer as the refresh runners do: in UTC.
            return now.astimezone(tz) if tz else now.astimezone(UTC).replace(tzinfo=None)

    monkeypatch.setenv("CONGRESS_API_KEY", "test-key")
    monkeypatch.setattr(federal, "datetime", Clock)


def _db(tmp_path, name: str) -> str:
    folder = tmp_path / name
    folder.mkdir()
    return make_db(folder)


def _scrape_congress(db: str, congress: int | None) -> None:
    scraper = federal.FederalScraper(congress=congress)
    scraper.http = FakeHttp()
    write_streaming("us", scraper.session(), scraper.bills_iter(), db_path=db)


def _scrape_maryland(db: str, year: int, session_name: str | None = None) -> None:
    scraper = MarylandScraper(session_year=year)
    scraper.http = FakeHttp()
    result = scraper.scrape()
    if session_name:
        result.session.name = session_name
    write(result, db_path=db)


def _session_of_each_bill(remote) -> list[tuple[str, str]]:
    return [tuple(r) for r in remote.conn.execute(
        "SELECT s.name, b.number FROM bills b JOIN sessions s ON s.id = b.session_id"
        " ORDER BY s.name, b.number"
    )]


# ------------------------------------------------------------------ the mapper


@pytest.mark.parametrize("stored", [("S119",), ("S118", "S119")])
def test_a_new_congress_keeps_its_own_bill_id(stored):
    """The table in issue #133: one stored H.R.1, then two."""
    def bill(bill_id, session_id):
        return {"id": bill_id, "jurisdiction": "us", "session_id": session_id,
                "chamber": "lower", "number": "H.R.1"}

    mapped = supabase_sync._map_bill_ids(
        [bill("new", "S120")], [bill(f"bill-{s}", s) for s in stored])

    assert mapped == {"new": "new"}


# ----------------------------------------------------------------- whole syncs


@pytest.mark.parametrize("scrape, old, new, names", [
    (_scrape_congress, 119, 120, ["119th Congress", "120th Congress"]),
    (_scrape_maryland, 2026, 2027, ["2026 Regular Session", "2027 Regular Session"]),
])
def test_first_sync_of_a_new_session_stores_its_repeated_numbers(
    tmp_path, monkeypatch, remote_db, scrape, old, new, names
):
    _on(monkeypatch, datetime(2027, 1, 12, 12, tzinfo=NEW_YORK))
    first = _db(tmp_path, "old")
    scrape(first, old)
    supabase_sync.sync(first)
    old_bills = remote_db.rows("bills")
    old_actions = remote_db.rows("bill_actions")
    assert len(old_bills) == 2

    second = _db(tmp_path, "new")
    scrape(second, new)
    supabase_sync.sync(second)

    numbers = sorted(b["number"] for b in old_bills)
    assert _session_of_each_bill(remote_db) == [(s, n) for s in names for n in numbers]
    after = remote_db.dump()
    assert [b for b in after["bills"] if b in old_bills] == old_bills
    assert [a for a in after["bill_actions"] if a in old_actions] == old_actions

    supabase_sync.sync(second)
    assert remote_db.dump() == after

    # The next refresh starts from an empty local database, with new local ids.
    third = _db(tmp_path, "next-refresh")
    scrape(third, new)
    supabase_sync.sync(third)
    for table in ("sessions", "bills", "bill_actions"):
        assert [r["id"] for r in remote_db.rows(table)] == [r["id"] for r in after[table]]


def test_a_renamed_session_is_stored_as_a_new_one(tmp_path, remote_db):
    """Nothing tells a rename from a new session, so the old rows stay as they are."""
    first = _db(tmp_path, "old")
    _scrape_maryland(first, 2026)
    supabase_sync.sync(first)
    old_bills = remote_db.rows("bills")

    renamed = _db(tmp_path, "renamed")
    _scrape_maryland(renamed, 2026, "2026 General Assembly")
    supabase_sync.sync(renamed)

    assert _session_of_each_bill(remote_db) == [
        ("2026 General Assembly", "HB0002"), ("2026 General Assembly", "SB0001"),
        ("2026 Regular Session", "HB0002"), ("2026 Regular Session", "SB0001"),
    ]
    after = remote_db.dump()
    assert [b for b in after["bills"] if b in old_bills] == old_bills
    supabase_sync.sync(renamed)
    assert remote_db.dump() == after


# ------------------------------------------------------------------- hydration


def _add_precomputed(db: str, section: dict, *, drafted: bool) -> None:
    """Give H.R.1 the diffs, variant and verdict that earlier steps would write."""
    encoded = _encoded_section()
    with connect(db) as conn:
        [bill_id] = conn.execute("SELECT id FROM bills WHERE number = 'H.R.1'").fetchone()
        conn.execute("UPDATE bills SET diffs = ?, touches_rulespec = 1 WHERE id = ?",
                     (json.dumps(_payload(encoded, section)), bill_id))
        conn.execute(
            "INSERT INTO axiom_encodings (id, jurisdiction, repo, kind, citation, file_path)"
            " VALUES (lower(hex(randomblob(16))), 'us', 'rulespec-us', 'statute',"
            " '26 USC 32(a)', 'statutes/26/32.yaml')")
        conn.execute(
            """
            INSERT INTO rule_variants (id, bill_id, encoding_id, file_path, tier,
                                       patched_rule_names, effective_from,
                                       source_ops_fingerprint, patched_yaml, proposed_by)
            SELECT lower(hex(randomblob(16))), ?, id, file_path, 'structural', '[]',
                   '2026-01-01', ?, ?, ? FROM axiom_encodings
            """,
            (bill_id, f"{FINGERPRINT_SCHEME}:" + "a" * 64,
             "x: 1" if drafted else None, "llm" if drafted else None))
        if drafted:
            conn.execute(
                "INSERT INTO bill_reconciliations (id, bill_id, section_citation, payload,"
                " fingerprint, model) VALUES (lower(hex(randomblob(16))), ?, ?, ?, ?, 'm')",
                (bill_id, encoded["citation"], json.dumps(PAYLOAD),
                 section_fingerprint(encoded)))


@pytest.mark.parametrize("congress, expected", [(119, 1), (120, 0)])
def test_hydration_reads_only_the_same_congress(
    tmp_path, monkeypatch, remote_db, congress, expected
):
    _on(monkeypatch, datetime(2027, 1, 12, 12, tzinfo=NEW_YORK))
    earlier = _db(tmp_path, "earlier")
    _scrape_congress(earlier, 119)
    _add_precomputed(earlier, _matched(), drafted=True)
    supabase_sync.sync(earlier)

    fresh = _db(tmp_path, "fresh")
    _scrape_congress(fresh, congress)
    _add_precomputed(fresh, _missed(), drafted=False)

    assert supabase_sync.hydrate_stored_sections(fresh)["bills_hydrated"] == expected
    proposals = supabase_sync.hydrate_llm_proposals(fresh)
    assert (proposals["candidates"], proposals["hydrated"]) == (1, expected)
    verdicts = supabase_sync.hydrate_reconciliations(fresh)
    assert (verdicts["candidates"], verdicts["hydrated"]) == (1, expected)


# ------------------------------------------------------------ the current session


@pytest.mark.parametrize("now, congress, sitting", [
    (datetime(2026, 12, 24, 12, tzinfo=NEW_YORK), 119, True),
    (datetime(2027, 1, 2, 23, 59, tzinfo=NEW_YORK), 119, True),
    (datetime(2027, 1, 2, 23, 59, tzinfo=NEW_YORK), 120, False),
    (datetime(2027, 1, 3, 0, 0, tzinfo=NEW_YORK), 119, False),
    (datetime(2027, 1, 3, 0, 0, tzinfo=NEW_YORK), 120, True),
    (datetime(2027, 6, 1, 12, tzinfo=NEW_YORK), 119, False),
    (datetime(2027, 6, 1, 12, tzinfo=NEW_YORK), 120, True),
    (datetime(2028, 1, 1, 12, tzinfo=NEW_YORK), 120, True),
])
def test_only_the_sitting_congress_is_current(
    tmp_path, monkeypatch, remote_db, now, congress, sitting
):
    _on(monkeypatch, now)
    db = _db(tmp_path, "local")
    _scrape_congress(db, congress)
    supabase_sync.sync(db)

    [session] = remote_db.rows("sessions")
    assert (session["name"], session["is_current"]) == (f"{congress}th Congress", sitting)


@pytest.mark.parametrize("now, congress", [
    (datetime(2027, 1, 2, 23, 59, tzinfo=NEW_YORK), 119),
    (datetime(2027, 1, 3, 0, 0, tzinfo=NEW_YORK), 120),
])
def test_the_default_congress_changes_on_january_3(monkeypatch, now, congress):
    _on(monkeypatch, now)
    assert federal.FederalScraper().congress == congress
