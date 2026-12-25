"""One stored row per bill action: what names it, and what a sync may change."""
from __future__ import annotations

import json
import time
from contextlib import closing
from datetime import UTC, date, datetime, timedelta, timezone
from shutil import copyfile
from tempfile import TemporaryDirectory

import httpx
import pytest
from axiom_bills._common import supabase_sync
from axiom_bills._common.db import (
    DATED_ACTION,
    EVENT,
    UNDATED_ACTION,
    action_fingerprint,
    connect,
    event_fingerprint,
    write_streaming,
)
from axiom_bills._common.models import Bill, BillAction, Chamber, NormalizedStatus, Session
from axiom_bills.jurisdictions.us_de.bill.scrape import FEEDS, DelawareScraper
from axiom_bills.jurisdictions.us_ma.bill.scrape import parse_bill as parse_massachusetts
from axiom_bills.jurisdictions.us_md.bill.scrape import parse_bill as parse_maryland
from axiom_bills.jurisdictions.us_or.bill.scrape import parse_measure
from hypothesis import given, settings
from hypothesis import strategies as st

from . import test_text_fetcher_fallback
from .new_york_fakes import make_db

remote_tables = test_text_fetcher_fallback.remote_tables

LOWER, UPPER = Chamber.LOWER, Chamber.UPPER
NOON = datetime(2026, 3, 1, 12, tzinfo=UTC)
SCHEMES = ["a2", "a1", "bare"]
PAIRS = [(LOWER, UPPER), (UPPER, LOWER), (LOWER, None), (None, LOWER)]


def passed(chamber=LOWER, when=NOON, text="Passed", **fields) -> BillAction:
    return BillAction(occurred_at=when, chamber=chamber, action_text=text, **fields)


def bill(*actions: BillAction, number: str = "HB1") -> Bill:
    return Bill(jurisdiction="us-md", session_name="2026", chamber=LOWER, number=number,
                title="An Act", source_url=f"https://example.test/{number}", actions=list(actions))


def check_bill_batch(batch: list[dict]) -> None:
    # PostgREST requires uniform keys. Postgres checks NOT NULL before upsert.
    assert all(row.keys() == batch[0].keys() for row in batch), "mixed columns"
    assert all(row.get("source_url") is not None for row in batch), "missing source_url"


class Remote:
    """The fake Supabase, refreshed as CI does it: an empty SQLite, one scrape, one sync."""

    def __init__(self, tables, template, tmp_path, monkeypatch) -> None:
        self.tables, self.template, self.tmp_path = tables, template, tmp_path
        self.bill_batches: list[list[dict]] = []
        self.writes: list[str] = []
        self.refuse = lambda table, nth: False
        connect_to_fake = supabase_sync._client

        def client() -> httpx.Client:
            made = connect_to_fake()
            made.event_hooks = {"request": [self._on_request]}
            return made

        monkeypatch.setattr(supabase_sync, "_client", client)

    def _on_request(self, request: httpx.Request) -> None:
        if request.method != "GET":
            table = request.url.path.rsplit("/", 1)[-1]
            if table == "bills":
                batch = json.loads(request.content)
                check_bill_batch(batch)
                self.bill_batches.append(batch)
            self.writes.append(table)
            if self.refuse(table, self.writes.count(table)):
                raise RuntimeError(f"refused {table}")

    def refresh(self, *bills: Bill, scraped_at: str = "2026-06-01 09:00:00") -> None:
        self.bill_batches.clear()
        self.writes.clear()
        with TemporaryDirectory(dir=self.tmp_path) as folder:
            db = copyfile(self.template, f"{folder}/runner.sqlite")
            write_streaming("us-md", Session(name="2026"), iter(bills), db_path=db)
            with connect(db) as conn:
                conn.execute("UPDATE bills SET last_scraped_at = ?", (scraped_at,))
                conn.execute("INSERT INTO bill_versions (id, bill_id, label, source_url, format) "
                             "SELECT 'v' || id, id, 'introduced', source_url, 'html' FROM bills")
                conn.execute("INSERT INTO bill_citations (id, bill_id, raw, citation, source) "
                             "SELECT 'c' || id, id, '26 USC 1', '26 USC 1', 'title' FROM bills")
            supabase_sync.sync(db)

    def actions(self) -> list[dict]:
        return [dict(row) for row in self.tables["bill_actions"].values()]

    def rename(self, scheme: str) -> None:
        """Give the stored rows the fingerprints that an earlier sync gave them."""
        rows = self.actions()
        self.tables["bill_actions"].clear()
        for n, row in enumerate(rows):
            if scheme == "a1":
                row["fingerprint"] = event_fingerprint(row["occurred_at"], row["action_text"])
            elif scheme == "bare":
                row["fingerprint"] = f"{n:064x}"
            self.tables["bill_actions"][row["bill_id"], row["fingerprint"]] = row

    def scraped_at(self) -> dict[str, str]:
        return {row["number"]: row["last_scraped_at"] for row in self.tables["bills"].values()}


@pytest.fixture
def remote(tmp_path, remote_tables, monkeypatch) -> Remote:
    return Remote(remote_tables, make_db(tmp_path), tmp_path, monkeypatch)


# --- What names an action ---------------------------------------------------

MOMENTS = st.datetimes(datetime(2000, 1, 1), datetime(2100, 1, 1))
CHAMBERS = st.sampled_from([None, *Chamber])


@given(moment=MOMENTS, text=st.text(), chamber=CHAMBERS, minutes=st.integers(-720, 840))
def test_a_name_ignores_how_the_time_is_written(moment, text, chamber, minutes) -> None:
    elsewhere = moment.replace(tzinfo=UTC).astimezone(timezone(timedelta(minutes=minutes)))
    names = {action_fingerprint(when, text, spelled)
             for when in (moment, moment.isoformat(), elsewhere, elsewhere.isoformat())
             for spelled in (chamber, chamber and chamber.value)}
    assert len(names) == 1
    assert names.pop().startswith(DATED_ACTION)


@given(a=st.tuples(st.none() | MOMENTS, st.text(), CHAMBERS), b=st.tuples(st.none() | MOMENTS, st.text(), CHAMBERS))
def test_a_name_tells_moments_texts_and_chambers_apart(a, b) -> None:
    assert (action_fingerprint(*a) == action_fingerprint(*b)) == (a == b)
    assert action_fingerprint(*a).startswith(UNDATED_ACTION if a[0] is None else DATED_ACTION)


# --- What a sync may change -------------------------------------------------


@pytest.mark.parametrize("scheme", SCHEMES)
@pytest.mark.parametrize(("first", "second"), PAIRS)
def test_one_chambers_history_then_anothers_keeps_both(remote, scheme, first, second) -> None:
    remote.refresh(bill(passed(first)))
    remote.rename(scheme)
    [stored] = remote.actions()

    for _ in range(2):
        remote.refresh(bill(passed(second, source_url="https://example.test/new")))
        kept, added = remote.actions()
        assert kept == stored
        assert added["chamber"] == (second and second.value)
    assert "bill_actions" not in remote.writes


@pytest.mark.parametrize(("first", "second"), PAIRS)
def test_an_undated_action_of_another_chamber_keeps_both(remote, first, second) -> None:
    remote.refresh(bill(passed(first, undated=True)))
    [stored] = remote.actions()
    remote.refresh(bill(passed(second, undated=True)))
    kept, added = remote.actions()
    assert kept == stored
    assert added["chamber"] == (second and second.value)


@pytest.mark.parametrize("scheme", SCHEMES)
def test_a_history_with_both_chambers_adds_only_the_missing_one(remote, scheme) -> None:
    remote.refresh(bill(passed(LOWER)))
    remote.rename(scheme)
    [stored] = remote.actions()
    for history in ([passed(UPPER), passed(LOWER)], [passed(UPPER)], [passed(LOWER)], []):
        remote.refresh(bill(*history))
        kept, added = remote.actions()
        assert (kept, added["chamber"]) == (stored, "upper")


@pytest.mark.parametrize("scheme", SCHEMES)
def test_an_unchanged_history_writes_no_action(remote, scheme) -> None:
    history = bill(passed(), passed(when=NOON + timedelta(days=1)), passed(text="Signed"))
    remote.refresh(history)
    remote.rename(scheme)
    before = remote.actions()
    remote.refresh(history)
    assert remote.actions() == before
    assert "bill_actions" not in remote.writes


@pytest.mark.parametrize("scheme", ["a2", "a1"])
def test_a_named_row_stored_at_a_shifted_time_still_stands_for_its_action(remote, scheme) -> None:
    # Postgres reads a time with no zone in its session's zone. The name keeps the moment.
    remote.refresh(bill(passed()))
    remote.rename(scheme)
    [row] = remote.tables["bill_actions"].values()
    row["occurred_at"] = (NOON + timedelta(hours=5)).isoformat()
    before = remote.actions()
    remote.refresh(bill(passed()))
    assert remote.actions() == before
    remote.refresh(bill(passed(), passed(when=NOON + timedelta(hours=5))))
    assert len(remote.actions()) == 2


@pytest.mark.parametrize("scheme", [*SCHEMES, "undated"])
@pytest.mark.parametrize("change", [{"normalized_status": NormalizedStatus.PASSED_CHAMBER},
                                    {"source_url": "https://example.test/new"}])
def test_a_new_status_or_url_changes_only_that(remote, scheme, change) -> None:
    undated = scheme == "undated"
    remote.refresh(bill(passed(undated=undated)))
    if not undated:
        remote.rename(scheme)
    [row] = remote.tables["bill_actions"].values()
    row["ingested_at"] = "2026-01-01T00:00:00+00:00"
    [stored] = remote.actions()
    later = NOON + timedelta(days=9) if undated else NOON
    remote.refresh(bill(passed(undated=undated, when=later, **change)))
    assert remote.actions() == [{**stored, **change}]


@pytest.mark.parametrize("scheme", SCHEMES)
def test_copies_stored_under_older_names_gain_no_undated_copy(remote, scheme) -> None:
    # Earlier syncs stored an undated status again at the time of each scrape.
    remote.refresh(bill(*(passed(when=NOON + timedelta(days=n)) for n in range(3))))
    remote.rename(scheme)
    before = remote.actions()
    remote.refresh(bill(passed(when=NOON + timedelta(days=9), undated=True)))
    assert remote.actions() == before
    remote.refresh(bill(passed(UPPER, undated=True)))
    assert len(remote.actions()) == 4


def test_an_undated_row_never_stands_for_a_dated_action_at_the_same_time(remote) -> None:
    remote.refresh(bill(passed(undated=True)))
    both = {"source_url": "https://example.test/new"}
    remote.refresh(bill(passed(undated=True, **both), passed(**both)))
    assert len({row["fingerprint"] for row in remote.actions()}) == 2


def test_a_dated_action_joins_the_undated_one_and_speaks_for_a_new_one(remote) -> None:
    remote.refresh(bill(passed(undated=True)))
    remote.refresh(bill(passed(when=NOON + timedelta(days=1))))
    assert len(remote.actions()) == 2
    remote.refresh(bill(passed(undated=True), passed(when=NOON + timedelta(days=1)), number="HB2"))
    assert len(remote.actions()) == 3


def test_a_time_with_no_zone_is_stored_as_utc(remote) -> None:
    remote.refresh(bill(passed(when=NOON.replace(tzinfo=None))))
    assert [row["occurred_at"] for row in remote.actions()] == [NOON.isoformat()]


def test_two_local_bills_that_are_one_stored_bill_send_an_action_once(tmp_path, remote) -> None:
    # Postgres refuses a write that names one conflict key twice.
    db = make_db(tmp_path)
    write_streaming("us-md", Session(name="2026"), iter([bill(passed()), bill(passed(), number="HB2")]), db_path=db)
    with connect(db) as conn, supabase_sync._client() as client:
        ids = {row["id"]: "one" for row in conn.execute("SELECT id FROM bills")}
        assert len(ids) == 2
        rows, _ = supabase_sync._action_rows(client, conn, ids)
        assert [row["bill_id"] for row in rows] == ["one"]


def test_an_undated_action_updates_nothing_beside_a_dated_row_even_with_its_own_row_stored(remote) -> None:
    remote.refresh(bill(passed(undated=True)))
    remote.refresh(bill(passed(when=NOON + timedelta(days=1))))
    before = remote.actions()
    remote.refresh(bill(passed(undated=True, source_url="https://example.test/new")))
    assert remote.actions() == before


def signed(day: int, **fields) -> BillAction:
    return passed(when=NOON + timedelta(days=day), text="Signed", normalized_status=NormalizedStatus.SIGNED, **fields)


@pytest.mark.parametrize("scheme", ["undated", *SCHEMES])
def test_a_bills_status_has_the_date_of_the_action_that_is_stored_for_it(remote, scheme) -> None:
    # Earlier syncs stored a dated copy at each scrape; the first one counts.
    first = [signed(0, undated=True)] if scheme == "undated" else [signed(1), signed(0)]
    remote.refresh(bill(*first))
    if scheme != "undated":
        remote.rename(scheme)
    for day in (5, 9):
        remote.refresh(bill(passed(), signed(day, undated=True)))
        [row] = remote.tables["bills"].values()
        assert (row["current_status"], row["current_status_at"]) == ("signed", NOON.isoformat())


def test_a_dated_status_keeps_its_own_date(remote) -> None:
    remote.refresh(bill(signed(0, undated=True)))
    remote.refresh(bill(signed(3)))
    [row] = remote.tables["bills"].values()
    assert row["current_status_at"] == (NOON + timedelta(days=3)).isoformat()


HISTORY = st.lists(st.builds(
    passed, chamber=st.sampled_from([None, LOWER, UPPER]), undated=st.booleans(),
    when=st.sampled_from([NOON, NOON + timedelta(days=1)]), text=st.sampled_from(["Passed", "Read"]),
    normalized_status=st.sampled_from([None, NormalizedStatus.PASSED_CHAMBER]),
), max_size=5)


def test_no_sequence_of_scrapes_loses_or_repeats_an_action(remote) -> None:
    @settings(max_examples=60, deadline=None, database=None)
    @given(first=HISTORY, rest=st.lists(HISTORY, min_size=1, max_size=3), scheme=st.sampled_from(["a2", "bare"]))
    def check(first, rest, scheme) -> None:
        remote.tables.clear()
        remote.refresh(bill(*first))
        remote.rename(scheme)
        seen = list(first)
        for history in rest:
            before = {row["id"]: row for row in remote.actions()}
            remote.refresh(bill(*history))
            after = {row["id"]: row for row in remote.actions()}
            for id_, row in before.items():
                assert {**after[id_], "normalized_status": None} == {**row, "normalized_status": None}
            seen += history
            dated = {(a.occurred_at, a.chamber, a.action_text) for a in seen if not a.undated}
            undated = {(a.chamber, a.action_text) for a in seen if a.undated}
            stored = [(datetime.fromisoformat(r["occurred_at"]), r["chamber"], r["action_text"]) for r in after.values()]
            assert dated <= set(stored)
            assert undated <= {event[1:] for event in stored}
            assert len(stored) <= len(dated) + len(undated)

    check()


@pytest.mark.parametrize("scheme", ["a1", "bare"])
def test_a_scrape_into_an_older_local_file_keeps_its_rows(tmp_path, scheme) -> None:
    db = make_db(tmp_path)
    write_streaming("us-md", Session(name="2026"), iter([bill(passed(LOWER))]), db_path=db)
    old = event_fingerprint(NOON, "Passed") if scheme == "a1" else "f" * 64
    with connect(db) as conn:
        conn.execute("UPDATE bill_actions SET fingerprint = ?", (old,))
    write_streaming("us-md", Session(name="2026"), iter([bill(passed(LOWER), passed(UPPER))]), db_path=db)
    with connect(db) as conn:
        rows = conn.execute("SELECT chamber, fingerprint FROM bill_actions ORDER BY rowid").fetchall()
    assert [tuple(row) for row in rows] == [
        ("lower", old), ("upper", action_fingerprint(NOON, "Passed", UPPER))]


@pytest.mark.parametrize("scheme", SCHEMES)
def test_an_undated_action_adds_no_copy_beside_a_dated_row_of_a_local_file(tmp_path, scheme) -> None:
    db = make_db(tmp_path)
    write_streaming("us-md", Session(name="2026"), iter([bill(passed())]), db_path=db)
    old = {"a2": action_fingerprint(NOON, "Passed", LOWER), "a1": event_fingerprint(NOON, "Passed"), "bare": "f" * 64}
    with connect(db) as conn:
        conn.execute("UPDATE bill_actions SET fingerprint = ?", (old[scheme],))
    again = [passed(undated=True), passed(when=NOON + timedelta(days=9), undated=True)]
    counts = write_streaming("us-md", Session(name="2026"), iter([bill(*again)]), db_path=db)
    assert counts["actions_new"] == 0
    counts = write_streaming("us-md", Session(name="2026"), iter([bill(passed(UPPER, undated=True))]), db_path=db)
    assert counts["actions_new"] == 1


@pytest.mark.parametrize("scheme", ["a1", "bare"])
def test_an_older_local_file_syncs_under_current_names(tmp_path, remote, scheme) -> None:
    db = make_db(tmp_path)
    write_streaming("us-md", Session(name="2026"), iter([bill(passed())]), db_path=db)
    with connect(db) as conn:
        conn.execute("UPDATE bill_actions SET fingerprint = ?",
                     (event_fingerprint(NOON, "Passed") if scheme == "a1" else "f" * 64,))
    supabase_sync.sync(db)
    [row] = remote.actions()
    assert row["fingerprint"] == action_fingerprint(NOON, "Passed", LOWER)
    assert EVENT not in row["fingerprint"]


# --- A sync that stops ------------------------------------------------------

JUNE, JULY, NEVER = "2026-06-01 09:00:00", "2026-07-01 09:00:00", "1970-01-01T00:00:00+00:00"


@pytest.mark.parametrize("table", ["bill_actions", "bill_versions", "bill_citations"])
def test_a_sync_that_stops_before_its_last_step_moves_no_scrape_time(remote, table) -> None:
    # The next federal refresh starts from the newest scrape time.
    remote.refresh(bill(), scraped_at=JUNE)
    later = [bill(passed()), bill(passed(), number="HB2")]
    remote.refuse = lambda name, nth: name == table
    with pytest.raises(RuntimeError, match="refused"):
        remote.refresh(*later, scraped_at=JULY)
    assert remote.scraped_at() == {"HB1": JUNE, "HB2": NEVER}

    remote.refuse = lambda name, nth: False
    remote.refresh(*later, scraped_at=JULY)
    assert remote.scraped_at() == {"HB1": JULY, "HB2": JULY}
    assert remote.writes[-1] == "bills"


def test_a_stored_bill_with_the_local_files_own_id_keeps_its_scrape_time(tmp_path, remote) -> None:
    # A local file that is synced twice gives the stored bill the id it already has.
    db = make_db(tmp_path)
    write_streaming("us-md", Session(name="2026"), iter([bill(passed())]), db_path=db)
    with connect(db) as conn:
        conn.execute("UPDATE bills SET last_scraped_at = ?", (JUNE,))
    supabase_sync.sync(db)
    assert remote.scraped_at() == {"HB1": JUNE}
    with connect(db) as conn:
        conn.execute("UPDATE bills SET last_scraped_at = ?", (JULY,))
        conn.execute("UPDATE bill_actions SET source_url = 'https://example.test/new'")
    remote.writes.clear()
    remote.refuse = lambda name, nth: name == "bill_actions"
    with pytest.raises(RuntimeError, match="refused"):
        supabase_sync.sync(db)
    assert remote.scraped_at() == {"HB1": JUNE}


def test_a_failure_between_batches_of_scrape_times_leaves_a_stored_bill_behind(remote, monkeypatch) -> None:
    # The README states this limit: only the time is wrong, not what is stored.
    chunks = supabase_sync._chunks
    monkeypatch.setattr(supabase_sync, "_chunks", lambda seq, n: chunks(seq, 1))
    remote.refuse = lambda name, nth: name == "bills" and nth == 4
    with pytest.raises(RuntimeError, match="refused"):
        remote.refresh(bill(passed()), bill(passed(), number="HB2"), scraped_at=JULY)
    assert sorted(remote.scraped_at().values()) == [NEVER, JULY]
    assert len(remote.actions()) == len(remote.tables["bill_versions"]) == 2


# --- The four states --------------------------------------------------------

MARYLAND = {"BillNumber": "HB0001", "Title": "An Act", "Status": "In the House - Hearing",
            "FirstReadingDateHouseOfOrigin": "2026-01-14T00:00:00", "PassedByMGA": True}
OREGON = {"SessionKey": "2026R1", "MeasurePrefix": "HB", "MeasureNumber": 1, "CurrentLocation": "In committee"}
OREGON_HISTORY = [{"ActionDate": "2026-02-02T09:51:51", "ActionText": "First reading.", "Chamber": "H"}]


def maryland(day: int) -> Bill:
    return parse_maryland({**MARYLAND, "StatusCurrentAsOf": f"2026-02-0{day}T17:45:08.947"}, "2026", 2026)


def oregon(day: int) -> Bill:
    return parse_measure({**OREGON, "ModifiedDate": f"2026-02-0{day}T09:51:51"}, "2026", OREGON_HISTORY, [], [])


@pytest.mark.parametrize(("parse", "undated"), [
    (maryland, {"Passed by the General Assembly", "In the House - Hearing"}), (oregon, {"In committee"})])
def test_a_status_that_only_the_feeds_time_moves_stays_one_row(remote, parse, undated) -> None:
    assert {a.action_text for a in parse(1).actions if a.undated} == undated
    assert len(parse(1).actions) == len(undated) + 1
    remote.refresh(parse(1).model_copy(update={"jurisdiction": "us-md", "session_name": "2026"}))
    before = remote.actions()
    remote.refresh(parse(2).model_copy(update={"jurisdiction": "us-md", "session_name": "2026"}))
    assert remote.actions() == before


@pytest.mark.parametrize("zone", ["UTC", "America/New_York", "Asia/Tokyo"])
def test_maryland_reads_a_time_with_no_zone_as_utc_on_any_machine(zone, monkeypatch) -> None:
    with monkeypatch.context() as patch:
        patch.setenv("TZ", zone)
        time.tzset()
        [first, *_] = maryland(1).actions
    time.tzset()
    assert first.occurred_at == datetime(2026, 1, 14, tzinfo=UTC)


@pytest.mark.parametrize("empty", ["0001-01-01T00:00:00", "0001-01-01T00:00:00Z", "0001-01-01T12:00:00-05:00"])
def test_a_year_1_date_in_maryland_is_no_date(empty) -> None:
    row = {**MARYLAND, "HearingDateTimePrimaryHouseOfOrigin": empty}
    assert parse_maryland(row, "2026", 2026).actions[0].action_text == "First reading"
    assert "Hearing" not in {a.action_text for a in parse_maryland(row, "2026", 2026).actions}


def sponsor(raw) -> dict:
    return {"BillNumber": "H1", "PrimarySponsor": {"Name": "A. Member", "ResponseDate": raw}}


NAMED, GOOD, BAD = {"BillNumber": "H1", "PrimarySponsor": {"Name": "A. Member"}}, "2025-01-16T10:11:12", "16/01/2025"


def filed(detail: dict, summary: dict) -> tuple[datetime, bool]:
    session = Session(name="194th", start_date=date(2025, 1, 1))
    [action] = parse_massachusetts(detail, [], summary=summary, session=session).actions
    return action.occurred_at, action.undated


@pytest.mark.parametrize(("detail", "summary"), [
    (sponsor(GOOD), sponsor("2025-02-02T00:00:00")), (NAMED, sponsor(GOOD)), (sponsor(None), sponsor(GOOD)),
    (sponsor(BAD), sponsor(GOOD)), (sponsor(GOOD), sponsor(BAD)), ({"PrimarySponsor": None}, sponsor(GOOD))])
def test_massachusetts_takes_the_detail_date_then_the_summary_date(detail, summary) -> None:
    assert filed(detail, summary) == (datetime(2025, 1, 16, 10, 11, 12), False)


@pytest.mark.parametrize("detail", [NAMED, sponsor(None), sponsor(" "), {"BillNumber": "H1"}])
def test_a_massachusetts_filing_with_no_date_is_undated(detail) -> None:
    assert filed(detail, NAMED) == (datetime(2025, 1, 1), True)


@pytest.mark.parametrize(("detail", "summary"), [(sponsor(BAD), NAMED), (NAMED, sponsor(BAD)), (sponsor(BAD), sponsor(BAD))])
def test_a_massachusetts_date_that_cannot_be_read_stops_and_names_the_bill(detail, summary) -> None:
    with pytest.raises(ValueError, match="Massachusetts gives H1: '16/01/2025'"):
        filed(detail, summary)


def delaware(feed: str, *items: dict, limit: int | None = None) -> list[Bill]:
    class Http:
        def get_json(self, url: str) -> dict:
            return {"Items": [{"Link": item.get("Title"), **item} for item in items] if url.endswith(f"/{feed}") else []}

        def close(self) -> None:
            pass

    with closing(DelawareScraper(limit=limit)) as scraper:
        scraper.http = Http()
        return scraper.scrape().bills


@pytest.mark.parametrize("feed", [name for name, _, _ in FEEDS])
@pytest.mark.parametrize(("dates", "day"), [
    ({"IntroducedDate": "2026-01-05", "ActionDate": "2026-03-06", "Date": "2026-04-07"}, "2026-01-05"),
    ({"ActionDate": "2026-03-06", "Date": "2026-04-07"}, "2026-03-06"),
    ({"IntroducedDate": "5 January", "ActionDate": "2026-03-06"}, "2026-03-06"),
    ({"IntroducedDate": "", "Date": "2026-04-07"}, "2026-04-07")])
def test_delaware_takes_the_first_readable_date_on_every_feed(feed, dates, day) -> None:
    [scraped] = delaware(feed, {"Title": "HB 1", **dates})
    assert [(a.occurred_at.date().isoformat(), a.undated) for a in scraped.actions] == [(day, False)]


def test_a_delaware_item_with_no_date_is_undated() -> None:
    [scraped] = delaware("IntroducedLegislation", {"Title": "HB 1", "IntroducedDate": " ", "Date": None})
    assert [a.undated for a in scraped.actions] == [True]


@pytest.mark.parametrize(("raw", "moment"), [
    ("2026-03-01T12:00Z", NOON), ("2026-03-01T12:00:00+02:00", NOON - timedelta(hours=2)),
    ("2026-03-01T12:00", NOON + timedelta(hours=5))])
def test_delaware_keeps_a_zone_that_the_date_names(raw, moment) -> None:
    [scraped] = delaware("IntroducedLegislation", {"Title": "HB 1", "IntroducedDate": raw})
    assert [a.occurred_at for a in scraped.actions] == [moment]


@pytest.mark.parametrize("raw", [0, False, "bad"])
@pytest.mark.parametrize("link", ["", None, "/9"])
def test_a_delaware_date_that_is_no_date_stops_the_refresh_with_or_without_a_link(raw, link) -> None:
    with pytest.raises(ValueError, match=f"Delaware gives HB 9: ActionDate '{raw}'"):
        delaware("IntroducedLegislation", {"Title": "HB 9", "Link": link, "ActionDate": raw})


@pytest.mark.parametrize(("item", "name"), [
    ({"Title": "HB 9"}, "HB 9"), ({"Title": "HA 1 to HB 9"}, "HA 1 to HB 9"), ({"Title": "", "Link": "/9"}, "/9"),
], ids=["a bill", "an amendment, never kept", "no title"])
def test_one_unreadable_delaware_date_stops_every_bill_and_names_the_item(item, name) -> None:
    good = {"Title": "HB 1", "IntroducedDate": "2026-01-05"}
    with pytest.raises(ValueError, match=f"Delaware gives {name}: ActionDate '6 March'"):
        delaware("HousePassedLegislation", good, {**item, "ActionDate": "6 March"}, limit=1)


@pytest.mark.parametrize("empty", ["0001-01-01T00:00:00Z", "0001-07-12", "0001-12-31T23:00:00-05:00"])
def test_delaware_skips_year_one_before_converting_zones(empty) -> None:
    item = {"Title": "HB 1", "IntroducedDate": empty}
    [missing, dated] = delaware("IntroducedLegislation", item, {**item, "Title": "HB 2", "Date": GOOD})
    assert missing.actions[0].undated
    assert not dated.actions[0].undated
    assert dated.actions[0].occurred_at.date() == date(2025, 1, 16)
    with pytest.raises(ValueError, match="Delaware gives HB 1: Date '16/01/2025'"):
        delaware("IntroducedLegislation", {**item, "Date": BAD})


@pytest.mark.parametrize("empty", ["0001-01-01T00:00:00Z", "0001-07-12", "0001-12-31T23:00:00-05:00"])
def test_massachusetts_skips_year_one_in_either_filing_date(empty) -> None:
    assert filed(sponsor(empty), sponsor(empty)) == (datetime(2025, 1, 1), True)
    assert filed(sponsor(empty), sponsor(GOOD)) == (datetime.fromisoformat(GOOD), False)
    with pytest.raises(ValueError, match="Massachusetts gives H1: '16/01/2025'"):
        filed(sponsor(BAD), sponsor(empty))


def test_a_bad_date_still_allows_a_real_fallback_after_year_one() -> None:
    item = {"Title": "HB 1", "IntroducedDate": BAD, "ActionDate": "0001-02-01", "Date": GOOD}
    [scraped] = delaware("IntroducedLegislation", item)
    assert scraped.actions[0].occurred_at.date() == date(2025, 1, 16)


def massachusetts(*history: tuple[str, str | None], detail: dict = NAMED) -> Bill:
    rows = [{"Action": text, "Date": raw} for text, raw in history]
    session = Session(name="194th", start_date=date(2025, 1, 1))
    return parse_massachusetts(detail, rows, summary={}, session=session)


COMMITTEE = ("Referred to the committee on Education", "2025-02-27T10:00:00")
EMPTY = pytest.mark.parametrize("empty", [None, "", " ", "0001-01-01T00:00:00", "0001-01-01T00:00:00Z"])


@EMPTY
def test_massachusetts_keeps_a_history_row_with_an_empty_date(remote, empty) -> None:
    scraped = massachusetts(("Signed by the Governor", empty), COMMITTEE)
    assert [(a.action_text, a.occurred_at, a.undated) for a in scraped.actions] == [
        (COMMITTEE[0], datetime(2025, 2, 27, 10), False), ("Signed by the Governor", datetime(2025, 1, 1), True)]
    remote.refresh(scraped)
    [row] = remote.tables["bills"].values()
    assert (row["current_status"], row["current_status_at"][:10]) == ("signed", "2025-01-01")


@EMPTY
def test_a_massachusetts_status_with_a_date_goes_before_one_without(remote, empty) -> None:
    remote.refresh(massachusetts(("Rules suspended", empty), COMMITTEE))
    [row] = remote.tables["bills"].values()
    assert (row["current_status"], row["current_status_at"][:10]) == ("in_committee", "2025-02-27")


@EMPTY
def test_a_massachusetts_history_with_no_date_still_has_its_filing(empty) -> None:
    scraped = massachusetts(("Read", empty), detail=sponsor(GOOD))
    assert [(a.action_text, a.occurred_at, a.undated) for a in scraped.actions] == [
        ("Filed", datetime.fromisoformat(GOOD), False), ("Read", datetime(2025, 1, 1), True)]


def test_massachusetts_still_leaves_out_a_history_row_whose_date_cannot_be_read() -> None:
    assert [a.action_text for a in massachusetts(("Read", BAD), COMMITTEE).actions] == [COMMITTEE[0]]


YEAR_ONE = datetime(1, 1, 1, tzinfo=UTC)


def test_a_stored_year_one_row_does_not_date_a_status(remote) -> None:
    old = signed(0).model_copy(update={"occurred_at": YEAR_ONE})
    remote.refresh(bill(signed(0, undated=True)))
    remote.refresh(bill(old))
    assert len(remote.actions()) == 2
    remote.refresh(bill(signed(5, undated=True)))
    [row] = remote.tables["bills"].values()
    assert row["current_status_at"] == signed(0).occurred_at.isoformat()


def test_a_stored_year_one_filing_gives_way_to_the_stand_in(remote) -> None:
    scraped = massachusetts(detail=sponsor("0001-01-01T00:00:00"))
    [filing] = scraped.actions
    old = filing.model_copy(update={"occurred_at": YEAR_ONE, "undated": False})
    remote.refresh(scraped.model_copy(update={"actions": [old]}))
    for _ in range(2):
        remote.refresh(scraped)
        [row] = remote.tables["bills"].values()
        assert row["current_status_at"][:10] == "2025-01-01"
        assert len(remote.actions()) == 2


@pytest.mark.parametrize("days", [(0, 3, 5), (5, 3, 0)])
def test_an_undated_refresh_keeps_the_known_status_date(remote, days) -> None:
    first, real, last = days
    remote.refresh(bill(signed(first, undated=True)))
    remote.refresh(bill(signed(real)))
    before = remote.actions()
    remote.refresh(bill(signed(last, undated=True)))
    [row] = remote.tables["bills"].values()
    assert row["current_status_at"] == signed(real).occurred_at.isoformat()
    assert remote.actions() == before


@pytest.mark.parametrize("order", [1, -1])
def test_a_second_undated_row_of_the_status_can_hold_the_real_date(remote, order) -> None:
    remote.refresh(massachusetts(COMMITTEE))
    undated = [("Referred to the committee on Ways and Means", None), (COMMITTEE[0], None)]
    for _ in range(2):
        remote.refresh(massachusetts(*undated[::order]))
        [row] = remote.tables["bills"].values()
        assert (row["current_status"], row["current_status_at"][:10]) == ("in_committee", "2025-02-27")


def test_a_new_undated_filing_keeps_the_real_date_of_an_undated_row(remote) -> None:
    remote.refresh(massachusetts(("Bill filed", "2025-02-01T10:00:00")))
    remote.refresh(massachusetts(("Bill filed", None), detail=sponsor(None)))
    [row] = remote.tables["bills"].values()
    assert (row["current_status"], row["current_status_at"][:10]) == ("introduced", "2025-02-01")


def test_the_earliest_dated_copy_can_be_in_the_middle(remote) -> None:
    remote.refresh(bill(signed(4), signed(1), signed(2)))
    remote.refresh(bill(signed(9, undated=True)))
    [row] = remote.tables["bills"].values()
    assert row["current_status_at"] == signed(1).occurred_at.isoformat()


@pytest.mark.parametrize(("batch", "error"), [
    ([{"id": "1", "source_url": "url"}, {"id": "2", "source_url": "url", "title": "Act"}], "mixed columns"),
    ([{"id": "1"}], "missing source_url"),
    ([{"id": "1", "source_url": None}], "missing source_url"),
])
def test_fake_rejects_invalid_bill_writes(remote, batch, error) -> None:
    with supabase_sync._client() as client, pytest.raises(AssertionError, match=error):
        client.post("/bills", params={"on_conflict": "id"}, json=batch)


def test_the_last_write_includes_the_source_url(remote) -> None:
    remote.refresh(bill())
    assert remote.writes[-1] == "bills"
    assert remote.bill_batches[-1][0]["source_url"] == bill().source_url


def test_new_bills_go_in_a_separate_request(remote) -> None:
    remote.refresh(bill())
    remote.refresh(bill(), bill(number="HB2"))
    first, second, final = remote.bill_batches
    assert sorted([row["number"] for row in batch] for batch in (first, second)) == [["HB1"], ["HB2"]]
    assert {row["number"] for row in final} == {"HB1", "HB2"}
