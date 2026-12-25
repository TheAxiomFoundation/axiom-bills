"""Bills that reach the list on the day of an earlier refresh."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from axiom_bills import cli
from axiom_bills.jurisdictions.us_federal.bill import scrape as federal

from .test_federal_failures import NOT_FOUND, FakeCongress, collect, congress  # noqa: F401
from .test_new_session_sync import NEW_YORK, _on

MINUTE = timedelta(minutes=1)
REAL_CURRENT_CONGRESS = federal._current_congress


def _day(at: datetime, number: int) -> str:
    return at.astimezone(NEW_YORK).date().isoformat()


def _utc_day(at: datetime, number: int) -> str:
    return at.date().isoformat()


def _time(at: datetime, number: int) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def _local_time(at: datetime, number: int) -> str:
    return at.astimezone(NEW_YORK).isoformat()


def _mixed(at: datetime, number: int) -> str:
    return (_day, _time)[number % 2](at, number)


def _mixed_utc(at: datetime, number: int) -> str:
    return (_time, _utc_day)[number % 2](at, number)


FORMS = [_day, _utc_day, _time, _local_time, _mixed, _mixed_utc]


def _at(day: str, time: str, fold: int = 0) -> datetime:
    """A time in Washington, in UTC, where two times can be compared across a clock change."""
    return datetime.fromisoformat(f"{day}T{time}").replace(tzinfo=NEW_YORK, fold=fold).astimezone(UTC)


def _list(api: FakeCongress, updates: list[datetime], now: datetime, form) -> None:
    """List the bills updated so far, newest first, bill 1 being the first update."""
    listed = [(form(at, number), f"hr/{number}")
              for number, at in enumerate(updates, start=1) if at <= now]
    listed.sort(reverse=True)
    api.listed = [bill_id for _, bill_id in listed]
    api.updated = {bill_id: date for date, bill_id in listed}


def _missed(api: FakeCongress, updates: list[datetime], runs: list[datetime], form) -> list[str]:
    """Refresh at each time, each from the start of the one before, as Supabase stores
    it. Returns the updates that the next refresh didn't read."""
    missed = []
    for earlier, now in zip(runs, runs[1:]):
        _list(api, updates, now, form)
        read, message = collect(since=cli._parse_since_cursor(earlier.isoformat()))
        assert message == ""
        missed += [f"H.R.{number} at {at:%d %H:%M}Z" for number, at in enumerate(updates, start=1)
                   if earlier < at <= now and f"H.R.{number}" not in read]
    return missed


SPRING, FALL = "2027-03-14", "2027-11-07"  # 2:00 becomes 3:00, and 2:00 becomes 1:00
DAYS = {
    "January 3 before noon": [_at("2027-01-03", time) for time in ("00:20", "08:00", "11:30")],
    "January 3 after noon": [_at("2027-01-03", time) for time in ("13:00", "16:00", "23:40")],
    "January 3 around noon": [_at("2027-01-03", time) for time in ("11:00", "11:59", "12:30")],
    "summer": [_at("2027-07-06", time) for time in ("09:00", "13:00", "21:00")],
    "clocks go forward": [_at(SPRING, time) for time in ("00:30", "01:45", "03:15")],
    "clocks go back": [_at(FALL, "00:30"), _at(FALL, "01:45"), _at(FALL, "01:30", fold=1)],
}


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("runs", DAYS.values(), ids=DAYS)
def test_three_refreshes_in_a_day_miss_no_bill(congress, runs, form) -> None:  # noqa: F811
    # Bills arrive before, between and after the three, with a refresh the day before and after.
    runs = [runs[0] - timedelta(days=1), *runs, runs[-1] + timedelta(days=1)]
    updates = sorted(at for run in runs for at in (run - 8 * MINUTE, run - MINUTE, run + MINUTE, run + 8 * MINUTE))

    assert _missed(congress, updates, runs, form) == []


@pytest.mark.parametrize("form", FORMS)
def test_a_bill_listed_some_minutes_after_its_time_is_read(congress, form) -> None:  # noqa: F811
    """Updated at 12:55, and on the list only after the 13:00 refresh had read it."""
    _list(congress, [_at("2027-01-03", "12:55")], _at("2027-01-03", "16:00"), form)

    assert collect(since=datetime(2027, 1, 3, 13)) == (["H.R.1"], "")


@pytest.mark.parametrize("form", [_day, _utc_day, _time, _local_time])
def test_only_a_plain_day_is_read_again_in_full(congress, form) -> None:  # noqa: F811
    """At 16:00 from 13:00: never the bill from noon the day before, and the one from
    9:00 only if the list doesn't give its time."""
    updates = [_at("2027-01-02", "12:00"), _at("2027-01-03", "09:00"), _at("2027-01-03", "15:00")]
    _list(congress, updates, _at("2027-01-03", "16:00"), form)

    assert sorted(collect(since=datetime(2027, 1, 3, 13))[0]) == (
        ["H.R.2", "H.R.3"] if form in (_day, _utc_day) else ["H.R.3"])


@pytest.mark.parametrize("date", ["2027-01-03T00:00:00Z", "2027-01-03T00:00:00-05:00", "2027-01-03T00:00:00"])
def test_midnight_is_taken_for_a_plain_day(congress, date) -> None:  # noqa: F811
    congress.listed, congress.updated = ["hr/1"], {"hr/1": date}
    assert collect(since=datetime(2027, 1, 3, 13)) == (["H.R.1"], "")


def test_a_time_from_the_evening_before_does_not_hide_a_plain_day(congress) -> None:  # noqa: F811
    """hr/1 was updated at 21:00 on January 2, when it was January 3 in UTC."""
    congress.listed = ["hr/1", "hr/2", "hr/3"]
    congress.updated = {"hr/1": "2027-01-03T02:00:00Z", "hr/2": "2027-01-03", "hr/3": "2027-01-02T23:00:00Z"}

    assert collect(since=datetime(2027, 1, 3, 13)) == (["H.R.2"], "")


def test_the_new_congress_keeps_the_bills_of_its_first_day(congress, monkeypatch) -> None:  # noqa: F811
    """The first refresh after noon on January 3 has no date. The next two have one."""
    monkeypatch.setattr(federal, "_current_congress", REAL_CURRENT_CONGRESS)
    updates = [_at("2027-01-03", time) for time in ("10:00", "12:10", "14:00", "18:00")]
    since, read = None, []
    for time in ("12:30", "16:00", "20:00"):
        now = _at("2027-01-03", time)
        _on(monkeypatch, now)
        _list(congress, updates, now, _day)
        congress.requested.clear()
        read.append(sorted(collect(since=since)[0]))
        assert {path.split("/")[0] for path in congress.requested} == {"120"}
        since = cli._parse_since_cursor(now.isoformat())

    assert read == [["H.R.1", "H.R.2"], ["H.R.1", "H.R.2", "H.R.3"], ["H.R.1", "H.R.2", "H.R.3", "H.R.4"]]


def test_bills_read_again_do_not_keep_others_from_a_retry(congress, monkeypatch) -> None:  # noqa: F811
    """Two retries fit in a run. hr/1 and hr/2 fail all day and stay on the day's list."""
    monkeypatch.setattr(federal, "MAX_RETRIES", 2)
    congress.listed = ["hr/4", "hr/3", "hr/2", "hr/1"]
    congress.updated = {**dict.fromkeys(congress.listed, "2027-01-03"), "hr/4": "2027-01-04"}
    congress.broken = {"hr/1": NOT_FOUND, "hr/2": NOT_FOUND}

    def refresh(*pending: str) -> tuple[list[str], list[str]]:
        congress.requested.clear()
        scraper, saved = federal.FederalScraper(since=datetime(2027, 1, 3, 13)), []
        scraper.pending, scraper.save_misses = list(pending), saved.extend
        list(scraper.bills_iter())
        return [path[4:] for path in congress.requested if path.count("/") == 2], saved

    # s/9 has waited longest, and isn't on the list. What wasn't tried is saved first.
    assert refresh("s/9", "hr/1", "hr/2") == (["hr/4", "hr/3", "s/9", "hr/1"], ["hr/2", "hr/1"])
    # hr/4 has certainly changed since the last refresh, so it still goes first.
    assert refresh("s/9", "hr/1", "hr/4") == (["hr/3", "hr/2", "hr/4", "s/9"], ["hr/1", "hr/2"])


@pytest.mark.parametrize("form", [_day, _time, _mixed])
def test_what_a_day_of_refreshes_reads(congress, form) -> None:  # noqa: F811
    """A refresh each hour with ten updates before each, after a day like it. Plain days
    are read again all day, the day before until 2:00, and times only for two hours."""
    runs = [_at("2027-01-10", "23:30") + timedelta(hours=hour) for hour in range(50)]
    updates = [run + 6 * MINUTE * n - MINUTE for run in runs for n in range(1, 11)]
    read = []
    for earlier, now in zip(runs, runs[1:]):
        _list(congress, updates, now, form)
        read.append(len(collect(since=cli._parse_since_cursor(earlier.isoformat()))[0]))

    plain, times = [255, 265, *range(35, 246, 10)], [30] * 24
    mixed = [(p + t + 1) // 2 for p, t in zip(plain, times)]
    assert read[25:] == {_day: plain, _time: times, _mixed: mixed}[form]


@pytest.mark.parametrize(("minutes_a_bill", "retried"), [(1, 9), (30, 1)])
def test_a_long_day_still_leaves_time_for_retries(congress, monkeypatch, minutes_a_bill, retried) -> None:  # noqa: F811
    """After more than 20 minutes on the list, waiting bills still get five."""
    now = [0.0]
    monkeypatch.setattr(federal, "time", SimpleNamespace(monotonic=lambda: now[0]))
    congress.listed = ["s/1"]
    scraper = federal.FederalScraper(since=datetime(2027, 1, 3, 13))
    scraper.pending = [f"hr/{number}" for number in range(1, 10)]
    numbers = []
    for bill in scraper.bills_iter():
        numbers.append(bill.number)
        now[0] += minutes_a_bill * 60
    assert numbers == ["S.1", *(f"H.R.{number}" for number in range(1, retried + 1))]


@pytest.mark.parametrize(("cursor", "updated", "read", "uncertain"), [
    ("2027-01-03T00:05", "2027-01-02T23:55:00-08:00", True, False),
    ("2027-01-03T00:05", "2027-01-02T23:55:00-05:00", True, True),
    ("2027-01-03T00:05", "2027-01-02", True, True),
    ("2027-01-03T02:00", "2027-01-02", False, False),
    ("2027-03-14T03:56", "2027-03-14T01:55:00-05:00", True, True),
    ("2027-03-14T03:56", "2027-03-14T00:56", True, True),
    ("2027-03-14T03:56", "2027-03-14T00:55:59", False, False),
    ("2027-11-07T01:30-05:00", "2027-11-07T01:15-05:00", True, False),
    ("2027-11-07T02:30", "2027-11-07T01:29:59-04:00", False, False),
    ("0001-01-01", "2027-01-03T13:00Z", True, False),
    ("2027-01-03T13:00", "2027-01-03T11:00", True, True),
    ("2027-01-03T13:00", "2027-01-03T10:59:59", False, False),
    ("2027-01-03T13:00", "2027-01-03T13:00", True, True),
    ("2027-01-03T00:00", "2027-01-03T00:00Z", True, True),
    ("2027-01-03T13:00", "2027-01-03T00:00:00.001", False, False),
    ("2027-12-31T00:00", "2027-12-30T22:00", True, True),
    # The second 1:45 of that night is an hour and 45 minutes before the cursor.
    ("2027-11-07T03:30", "2027-11-07T01:45", True, True),
    ("2027-11-07T03:30", "2027-11-07T01:29:59", False, False),
    # It may have been the first 1:45, before this cursor.
    ("2027-11-07T01:50", "2027-11-07T01:45", True, True),
    ("2027-01-03T13:00", "2027-01-04Z", True, False),
])
def test_refresh_window(congress, cursor, updated, read, uncertain):  # noqa: F811
    congress.listed = ["hr/1"]
    congress.updated = {"hr/1": updated}
    scraper = federal.FederalScraper(since=cli._parse_since_cursor(cursor))
    assert list(scraper._list_bill_ids()) == (["hr/1"] if read else [])
    assert scraper.maybe_unchanged == ({"hr/1"} if uncertain else set())


@pytest.mark.parametrize(("last", "pages"), [
    ("2027-01-02T11:00", 2),
    ("2027-01-02T10:59:59", 1),
])
def test_list_stops_only_beyond_the_extra_day(congress, last, pages):  # noqa: F811
    congress.listed = ["hr/1"]
    congress.updated = {"hr/1": last}
    assert collect(since=datetime(2027, 1, 3, 13)) == ([], "")
    assert congress.requested == ["119/"] * pages


def test_out_of_order_page_does_not_hide_a_newer_bill(congress):  # noqa: F811
    congress.listed = ["hr/1"] * 249 + ["hr/2", "hr/3"]
    congress.updated = {"hr/1": "2026-12-31", "hr/2": "2027-01-03", "hr/3": "2027-01-03T14:00"}
    assert collect(since=datetime(2027, 1, 3, 13)) == (["H.R.2", "H.R.3"], "")


def test_extreme_offsets_across_pages(congress):  # noqa: F811
    # The written times descend, but the instants are almost 26 hours apart.
    congress.listed = ["hr/1"] * 250 + ["hr/2"]
    congress.updated = {"hr/1": "2027-01-02T22:01+14:00", "hr/2": "2027-01-02T22:00-12:00"}
    assert collect(since=datetime(2027, 1, 3, 7)) == (["H.R.2"], "")


@pytest.mark.parametrize("cursor", [
    "2027-01-03T11:59", "2027-01-03T12:01", "2027-03-14T03:56",
    "2027-11-07T01:30", "2027-12-31T00:00",
])
def test_offsets_at_the_overlap_edges(congress, cursor):  # noqa: F811
    since = datetime.fromisoformat(cursor)
    edge = since.replace(tzinfo=NEW_YORK).astimezone(UTC) - timedelta(hours=2)
    congress.updated = {
        f"hr/{number}": (edge - timedelta(seconds=second)).astimezone(timezone(timedelta(hours=offset))).isoformat()
        for offset in range(-12, 15)
        for second, number in enumerate((2 * offset + 25, 2 * offset + 26))
    }
    congress.listed = sorted(congress.updated, key=congress.updated.get, reverse=True)
    scraper = federal.FederalScraper(since=since)
    assert set(scraper._list_bill_ids()) == {f"hr/{n}" for n in range(1, 55, 2)}


def test_five_minutes_after_a_slow_list(congress, monkeypatch):  # noqa: F811
    clock = iter([0, 1800, 2099, 2100])
    monkeypatch.setattr(federal, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    congress.listed = ["s/1"]
    scraper = federal.FederalScraper(since=datetime(2027, 1, 3, 13))
    scraper.pending = ["hr/1", "hr/2", "hr/3"]
    assert [b.number for b in scraper.bills_iter()] == ["S.1", "H.R.1", "H.R.2"]


@pytest.mark.parametrize("waiting", [["hr/2", "hr/3"], ["hr/3", "hr/2"]])
def test_save_only_relisted_waiting_bills_in_order(congress, monkeypatch, waiting):  # noqa: F811
    monkeypatch.setattr(federal, "MAX_RETRIES", 1)
    congress.listed = ["hr/5", "hr/4", "hr/3", "hr/2"]
    congress.updated = {"hr/5": "2027-01-05", "hr/4": "2027-01-04",
                        "hr/3": "2027-01-03", "hr/2": "2027-01-03"}
    scraper = federal.FederalScraper(since=datetime(2027, 1, 3, 13))
    scraper.pending = ["s/1", *waiting, "hr/4", "hr/5"]
    saved = []
    scraper.save_misses = saved.extend
    assert [b.number for b in scraper.bills_iter()] == ["H.R.5"]
    assert saved == ["hr/4", *waiting]


def test_plain_day_on_next_page_after_eastern_offset(congress):  # noqa: F811
    congress.listed = ["hr/1"] * 250 + ["hr/2"]
    congress.updated = {"hr/1": "2027-01-03T01:00+14:00", "hr/2": "2027-01-03"}
    assert collect(since=datetime(2027, 1, 3, 13)) == (["H.R.2"], "")


def test_plain_day_on_next_page_after_an_evening_in_washington(congress):  # noqa: F811
    # A list sorted by the instant puts a plain day at midnight UTC.
    congress.listed = ["hr/1"] * 250 + ["hr/2"]
    congress.updated = {"hr/1": "2027-01-02T20:30:00-05:00", "hr/2": "2027-01-03"}
    assert collect(since=datetime(2027, 1, 3, 22, 45)) == (["H.R.2"], "")


@pytest.mark.parametrize("day", ["2027-01-11", "2027-01-11T00:00:00Z"])
def test_a_plain_day_below_an_older_time_opens_no_further_pages(congress, day):  # noqa: F811
    congress.listed = ["hr/1"] * 249 + ["hr/2", "hr/3"]
    congress.updated = {"hr/1": "2027-01-11T05:00:00Z", "hr/2": day, "hr/3": "2027-01-10"}
    assert collect(since=datetime(2027, 1, 12, 13)) == ([], "")
    assert congress.requested == ["119/"]


def test_a_miss_given_twice_keeps_its_oldest_place(congress, monkeypatch):  # noqa: F811
    monkeypatch.setattr(federal, "MAX_RETRIES", 1)
    congress.listed = []
    scraper = federal.FederalScraper(since=datetime(2027, 1, 3, 13))
    scraper.pending = ["hr/1", "s/1", "hr/1"]
    assert [b.number for b in scraper.bills_iter()] == ["H.R.1"]
