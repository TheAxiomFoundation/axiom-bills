"""The federal scrape when Congress.gov withholds a bill or the bill list.

Congress.gov and Supabase are fakes. Each `Runner` starts from a fresh database,
as the refresh workflow does, so only what reached Supabase carries over.
"""
from __future__ import annotations

import sqlite3

import httpx
import pytest
from click.testing import CliRunner, Result

from axiom_bills import cli
from axiom_bills._common import http as http_module
from axiom_bills._common import supabase_sync
from axiom_bills._common.base import ScrapeFailed
from axiom_bills._common.db import read_refresh_state
from axiom_bills.jurisdictions.us_federal.bill.scrape import FederalScraper

from .new_york_fakes import SimClock, make_db
from .test_refresh_state import FakeRefreshStateTable, _serve

KEY = "SENTINEL-KEY-VALUE"
SESSION = "119th Congress"
NOT_FOUND = httpx.Response(404, json={"error": "Unknown resource"})


class FakeCongress:
    """Bills by id with their update date, and the replies that break some paths."""

    def __init__(self, **updated: str) -> None:
        self.updated = {name.replace("_", "/"): date for name, date in updated.items()}
        self.broken: dict[str, httpx.Response | Exception] = {}
        self.requested: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v3/bill/119").strip("/")
        self.requested.append(path)
        offset = int(request.url.params.get("offset", 0))
        broken = self.broken.get(f"{path}@{offset}" if not path else path)
        if isinstance(broken, Exception):
            raise broken
        if broken is not None:
            return broken
        if not path:
            newest = sorted(self.updated.items(), key=lambda item: item[1], reverse=True)
            page = [
                {"type": name.split("/")[0].upper(), "number": name.split("/")[1], "updateDate": date}
                for name, date in newest[offset : offset + 250]
            ]
            more = {"next": "more"} if offset + 250 < len(newest) else {}
            return httpx.Response(200, json={"bills": page, "pagination": more})
        if path.endswith("/actions"):
            action = {"actionDate": "2026-11-01", "text": "Introduced in House"}
            return httpx.Response(200, json={"actions": [action]})
        if path.endswith("/text"):
            return httpx.Response(200, json={"textVersions": []})
        return httpx.Response(200, json={"bill": {"title": f"Title of {path}"}})


@pytest.fixture
def congress(monkeypatch) -> FakeCongress:
    api = FakeCongress(hr_1="2026-11-03", hr_2="2026-11-02", s_3="2026-11-01")
    monkeypatch.setenv("CONGRESS_API_KEY", KEY)
    monkeypatch.setattr(http_module, "time", SimClock())
    monkeypatch.setattr(
        "axiom_bills.jurisdictions.us_federal.bill.scrape._current_congress", lambda: 119
    )
    start = FederalScraper.__init__

    def init(self, **kwargs) -> None:
        start(self, **kwargs)
        self.http._client = httpx.Client(transport=httpx.MockTransport(api))

    monkeypatch.setattr(FederalScraper, "__init__", init)
    return api


def collect(scraper: FederalScraper) -> tuple[list[str], str]:
    numbers = []
    with pytest.raises(ScrapeFailed) as caught:
        for bill in scraper.bills_iter():
            numbers.append(bill.number)
    return numbers, str(caught.value)


# --- The scraper --------------------------------------------------------------


def test_a_scrape_yields_the_rest_then_names_each_bill_it_missed(congress) -> None:
    congress.broken = {"hr/1": NOT_FOUND, "s/3": httpx.Response(500)}

    numbers, message = collect(FederalScraper())

    assert numbers == ["H.R.2"]
    assert message == "Couldn't fetch 2 of 3 bills: hr/1 (the reply has no bill), s/3 (HTTP 500)"


def test_a_bill_whose_actions_fail_does_not_stop_the_others(congress) -> None:
    congress.broken = {"hr/1/actions": httpx.Response(503)}

    numbers, message = collect(FederalScraper())

    assert numbers == ["H.R.2", "S.3"]
    assert "hr/1 (HTTP 503)" in message


@pytest.mark.parametrize("offset", [0, 250])
def test_a_list_reply_without_bills_fails_before_any_bill(congress, offset) -> None:
    # Saving the newest page alone would move the since-cursor past the others.
    congress.updated = {f"hr/{n}": "2026-11-01" for n in range(251)}
    congress.broken = {f"@{offset}": httpx.Response(200, json={"error": {"code": "OVER_RATE_LIMIT"}})}

    numbers, message = collect(FederalScraper())

    assert numbers == []
    assert message == "Couldn't read the bill list to the end: the reply has no bills key"


def test_an_empty_list_is_not_a_failure(congress) -> None:
    congress.updated = {}

    assert list(FederalScraper().bills_iter()) == []


def test_a_named_bill_that_fails_is_reported_too(congress) -> None:
    congress.broken = {"hr/1": NOT_FOUND}

    numbers, message = collect(FederalScraper(bill_ids=["HR/1", "s/3", "xx/9"]))

    assert numbers == ["S.3"]
    assert "2 of 3" in message
    assert "hr/1 (" in message and "xx/9 (unknown bill type)" in message


def test_the_limit_counts_fetched_bills_and_still_reports_a_miss(congress) -> None:
    congress.broken = {"hr/1": NOT_FOUND}

    numbers, message = collect(FederalScraper(limit=1))

    assert numbers == ["H.R.2"]
    assert "1 of 2" in message


def test_the_limit_does_not_apply_to_named_bills(congress) -> None:
    scraper = FederalScraper(bill_ids=["hr/1", "s/3"], limit=1)

    assert [bill.number for bill in scraper.bills_iter()] == ["H.R.1", "S.3"]


@pytest.mark.parametrize("path", ["hr/1", "@0"])
def test_no_message_holds_a_url_or_the_key(congress, capsys, path) -> None:
    url = f"https://api.congress.gov/v3/bill?api_key={KEY}"
    congress.broken = {path: httpx.ConnectError(f"no route to {url}")}

    _, message = collect(FederalScraper())

    assert "ConnectError" in message
    assert KEY not in message + capsys.readouterr().err


# --- The commands -------------------------------------------------------------


class Runner:
    """The refresh workflow's scrape and sync, from a fresh database each time."""

    def __init__(self, tmp_path, monkeypatch) -> None:
        self.tmp_path, self.monkeypatch = tmp_path, monkeypatch
        self.table = FakeRefreshStateTable()
        self.synced: list[str] = []
        self.sync_fails = False
        self.runs = 0
        _serve(monkeypatch, self.table)
        monkeypatch.setattr(supabase_sync, "SUPABASE_URL", "https://supabase.test")
        monkeypatch.setattr(supabase_sync, "SUPABASE_KEY", "service")
        monkeypatch.setattr(supabase_sync, "sync", self._sync)

    def _sync(self, db: str) -> dict[str, int]:
        self.synced = stored(db)
        if self.sync_fails:
            raise RuntimeError("sync broke after the bills table")
        return {"bills": len(self.synced)}

    def scrape(self, *args: str) -> Result:
        self.runs += 1
        folder = self.tmp_path / str(self.runs)
        folder.mkdir()
        self.db = make_db(folder)
        self.monkeypatch.setattr(cli, "DEFAULT_DB", self.db)
        return invoke("scrape", "-j", "us", *args)

    def sync(self) -> Result:
        return invoke("sync-supabase")

    @property
    def pending(self) -> list[str] | None:
        row = self.table.rows.get(("us", SESSION))
        return row and row["pending"]


def invoke(*args: str) -> Result:
    return CliRunner().invoke(cli.main, args)


def stored(db: str) -> list[str]:
    conn = sqlite3.connect(db)
    try:
        return [row[0] for row in conn.execute("SELECT number FROM bills ORDER BY number")]
    finally:
        conn.close()


@pytest.fixture
def runner(congress, tmp_path, monkeypatch) -> Runner:
    return Runner(tmp_path, monkeypatch)


MOVED_CURSOR = ("--since", "2026-11-20T00:00:00")


def test_the_next_run_retries_a_missed_bill_behind_a_moved_cursor(congress, runner) -> None:
    congress.broken = {"hr/2": NOT_FOUND}

    first = runner.scrape()
    # Exit 0, because the workflow stops at a failed scrape and would sync nothing.
    assert first.exit_code == 0, first.output
    assert "Couldn't fetch 1 of 3 bills: hr/2" in first.output
    synced = runner.sync()
    assert synced.exit_code == cli.EXIT_BILLS_FAILED
    assert "hr/2" in synced.output
    assert runner.synced == ["H.R.1", "S.3"]
    assert runner.pending == ["hr/2"]

    # It fails again: still reported, still pending, and nothing else is held up.
    congress.updated["s/4"] = "2026-11-21"
    again = runner.scrape(*MOVED_CURSOR)
    assert again.exit_code == 0 and "hr/2" in again.output
    assert runner.sync().exit_code == cli.EXIT_BILLS_FAILED
    assert runner.synced == ["S.4"]
    assert runner.pending == ["hr/2"]

    congress.broken = {}
    congress.requested.clear()
    assert runner.scrape(*MOVED_CURSOR).exit_code == 0
    assert runner.sync().exit_code == 0
    assert runner.synced == ["H.R.2", "S.4"]
    assert "hr/1" not in congress.requested
    assert runner.pending == []


def test_a_clean_run_leaves_the_saved_state_alone(runner) -> None:
    assert runner.scrape().exit_code == 0
    assert runner.sync().exit_code == 0
    assert {request.method for request in runner.table.requests} == {"GET"}


def test_a_sync_that_breaks_halfway_loses_no_pending_bill(congress, runner) -> None:
    congress.broken = {"hr/2": NOT_FOUND}
    runner.scrape()
    runner.sync()

    # This run gets hr/2 and misses s/4, then its sync breaks.
    congress.updated["s/4"] = "2026-11-21"
    congress.broken = {"s/4": NOT_FOUND}
    runner.sync_fails = True
    runner.scrape(*MOVED_CURSOR)
    assert runner.sync().exit_code == 1
    assert sorted(runner.pending) == ["hr/2", "s/4"]


def test_a_bill_stored_earlier_stays_pending_when_its_update_fails(congress, runner) -> None:
    runner.scrape()
    congress.updated["hr/2"] = "2099-01-01"
    congress.broken = {"hr/2": NOT_FOUND}

    invoke("scrape", "-j", "us")  # in the same database, as on a developer's machine
    runner.sync()

    assert "H.R.2" in runner.synced
    assert runner.pending == ["hr/2"]


def test_an_unreadable_retry_list_stops_neither_the_scrape_nor_the_retries(
    congress, runner
) -> None:
    congress.broken = {"hr/2": NOT_FOUND}
    runner.scrape()
    runner.sync()

    congress.broken = {"hr/1": NOT_FOUND}
    runner.table.error = httpx.Response(400, json={"message": "no"})
    result = runner.scrape("--since", "2026-11-03T00:00:00")
    assert result.exit_code == 0
    assert "Couldn't read the bills to retry" in result.output

    # Without a place to save the misses, the sync must not move the cursor.
    runner.synced = []
    assert runner.sync().exit_code == 1
    assert runner.synced == []

    runner.table.error = None
    assert runner.sync().exit_code == cli.EXIT_BILLS_FAILED
    assert sorted(runner.pending) == ["hr/1", "hr/2"]


def test_a_failed_list_exits_1_so_nothing_syncs(congress, runner) -> None:
    congress.broken = {"@0": httpx.Response(200, json={"error": "down"})}

    result = runner.scrape()

    assert result.exit_code == 1
    assert "no bills key" in result.output
    assert read_refresh_state("us", SESSION, runner.db) is None


def test_a_limited_run_saves_its_misses_and_retries_nothing(congress, runner) -> None:
    congress.broken = {"hr/2": NOT_FOUND}
    runner.scrape()
    runner.sync()

    congress.broken = {"hr/1": NOT_FOUND}
    congress.updated = {"hr/1": "2026-11-21", "s/3": "2026-11-20"}
    congress.requested.clear()
    runner.scrape("--limit", "2")
    runner.sync()

    assert "hr/2" not in congress.requested
    assert runner.pending == ["hr/2", "hr/1"]


def test_a_named_bill_leaves_the_list_when_fetched_and_never_joins_it(congress, runner) -> None:
    congress.broken = {"hr/2": NOT_FOUND}
    runner.scrape()
    runner.sync()

    congress.broken = {"hr/999": NOT_FOUND}
    result = runner.scrape("--bill", "hr/2", "--bill", "hr/999")
    assert "hr/999" in result.output
    assert runner.sync().exit_code == cli.EXIT_BILLS_FAILED
    assert runner.pending == []


def test_without_supabase_the_scrape_itself_exits_3(congress, runner, monkeypatch) -> None:
    monkeypatch.setattr(supabase_sync, "SUPABASE_KEY", "")
    congress.broken = {"hr/2": NOT_FOUND}

    result = runner.scrape()

    assert result.exit_code == cli.EXIT_BILLS_FAILED
    assert stored(runner.db) == ["H.R.1", "S.3"]
    assert read_refresh_state("us", SESSION, runner.db).pending == ["hr/2"]
    assert runner.table.requests == []

    # A dry run in the same database retries the bill, reports it, and saves nothing.
    congress.requested.clear()
    dry = invoke("scrape", "-j", "us", "--dry-run", *MOVED_CURSOR)
    assert dry.exit_code == 1 and "hr/2" in dry.output
    assert "hr/2" in congress.requested
    assert read_refresh_state("us", SESSION, runner.db).pending == ["hr/2"]
