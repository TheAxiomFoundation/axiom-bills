"""The federal scrape when Congress.gov withholds a bill or the bill list."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from tempfile import mkdtemp

import httpx
import pytest
from click.testing import CliRunner, Result

from axiom_bills import cli
from axiom_bills._common import base, supabase_sync
from axiom_bills._common import db as db_module
from axiom_bills._common.base import ScrapeFailed
from axiom_bills.jurisdictions.us_federal.bill import scrape as federal

from .new_york_fakes import make_db
from .test_refresh_state import FakeRefreshStateTable, _serve

KEY = "SENTINEL-KEY-VALUE"
URL = f"https://api.congress.gov/v3?api_key={KEY}"
ERROR_BODY = httpx.Response(200, json={"error": KEY})
NOT_FOUND = httpx.Response(404, json={"error": "Unknown resource"})
HTTP_503 = httpx.HTTPStatusError(URL, request=httpx.Request("GET", URL), response=httpx.Response(503))


def _bill(**body) -> httpx.Response:
    return httpx.Response(200, json={"bill": body})


class FakeCongress:
    """Stands in for the HTTP client. `broken` maps a path to a reply or an error."""

    def __init__(self) -> None:
        self.current = 119
        self.listed = ["hr/1", "hr/2", "s/3"]
        self.broken: dict[str, httpx.Response | Exception] = {}
        self.requested: list[str] = []

    def get(self, url: str, *, params: dict) -> httpx.Response:
        congress, _, path = url.partition("/bill/")[2].partition("/")
        self.requested.append(f"{congress}/{path}")
        path = path or f"list@{params['offset']}"
        reply = self.broken.get(path)
        if isinstance(reply, Exception):
            raise reply
        kind, _, number = path.partition("/")
        bill = {"congress": int(congress), "type": kind.upper(), "number": number, "title": path}
        body = {"bill": bill, "actions": [], "textVersions": []}
        if path.startswith("list@"):
            ids = [bill_id.split("/") for bill_id in self.listed[params["offset"] :][:250]]
            body = {"bills": [{"type": kind.upper(), "number": number} for kind, number in ids]}
            body["pagination"] = {"next": "more"}
        return reply or httpx.Response(200, json=body)

    def get_json(self, url: str, *, params: dict) -> dict:
        return self.get(url, params=params).json()

    def close(self) -> None:
        pass


@pytest.fixture
def congress(monkeypatch) -> FakeCongress:
    api = FakeCongress()
    monkeypatch.setenv("CONGRESS_API_KEY", KEY)
    monkeypatch.setattr(base, "RateLimitedClient", lambda **_: api)
    monkeypatch.setattr(federal, "_current_congress", lambda: api.current)
    return api


def collect(**options) -> tuple[list[str], str]:
    numbers, message = [], ""
    try:
        numbers.extend(bill.number for bill in federal.FederalScraper(**options).bills_iter())
    except ScrapeFailed as failure:
        message = str(failure)
    return numbers, message


@pytest.mark.parametrize(
    ("path", "reply", "reason"), [
        ("hr/1", NOT_FOUND, "HTTP 404"),
        ("hr/1", ERROR_BODY, "no bill in the reply"),
        ("hr/1", HTTP_503, "HTTP 503"),
        *(("hr/1", _bill(**bill), "the reply is for another bill, or names none") for bill in [
            {}, {"congress": 118, "type": "HR", "number": "1"},
            {"congress": 119, "type": "S", "number": "1"},
            {"congress": 119, "type": "HR", "number": "9"},
        ]),
        ("hr/1/actions", ERROR_BODY, "no actions in the reply"),
        ("hr/1/actions", httpx.ConnectError(URL), "ConnectError"),
    ],
)
def test_a_scrape_yields_the_rest_then_names_what_it_missed(congress, path, reply, reason) -> None:
    congress.broken = {path: reply, "s/3": NOT_FOUND}

    assert collect() == (["H.R.2"], f"Couldn't fetch 2 bills: hr/1 ({reason}), s/3 (HTTP 404)")


@pytest.mark.parametrize("offset", [0, 250])
@pytest.mark.parametrize("body", [{"error": KEY}, {"bills": None}, {"bills": {}}, {"bills": ""}])
def test_a_list_reply_without_bills_fails_before_any_bill(congress, offset, body) -> None:
    congress.listed = [f"hr/{n}" for n in range(251)]
    congress.broken = {f"list@{offset}": httpx.Response(200, json=body)}

    assert collect() == ([], "The bill list reply has no list of bills")


def test_named_ids_can_be_upper_case(congress) -> None:
    assert collect(bill_ids=["HR/1", "hr/1"]) == (["H.R.1"], "")


def test_the_limit_applies_to_the_list_and_not_to_named_bills(congress) -> None:
    assert collect(limit=0) == collect(limit=1) == (["H.R.1"], "")
    assert collect(limit=1, bill_ids=["hr/1", "s/3"]) == (["H.R.1", "S.3"], "")


class Runner:
    """The refresh workflow's scrape and sync, from a fresh database each run."""

    def __init__(self, tmp_path, monkeypatch) -> None:
        self.tmp_path, self.monkeypatch = tmp_path, monkeypatch
        self.table = FakeRefreshStateTable()
        self.synced: list[str] = []
        self.sessions: dict[str, int] = {}
        _serve(monkeypatch, self.table)
        monkeypatch.setattr(supabase_sync, "SUPABASE_KEY", "service")
        monkeypatch.setattr(supabase_sync, "sync", self._sync)

    def _sync(self, db: str) -> dict[str, int]:
        with sqlite3.connect(db) as conn:
            self.synced = [n for (n,) in conn.execute("SELECT number FROM bills ORDER BY number")]
            self.sessions = dict(conn.execute("SELECT name, is_current FROM sessions"))
        return {"bills": len(self.synced)}

    def scrape(self, *args: str) -> Result:
        db = make_db(Path(mkdtemp(dir=self.tmp_path)))
        self.monkeypatch.setattr(cli, "DEFAULT_DB", db)
        self.monkeypatch.setattr(db_module, "DEFAULT_DB", db)
        args = ("-j", "us", "--since", "2026-11-01", *args)
        return CliRunner().invoke(cli.main, ["scrape", *args])

    def sync(self) -> int:
        return CliRunner().invoke(cli.main, ["sync-supabase"]).exit_code

    def run(self, *args: str) -> tuple[int, int]:
        return self.scrape(*args).exit_code, self.sync()

    @property
    def pending(self) -> list[str]:
        return self.table.rows[("us", "119th Congress")]["pending"]


@pytest.fixture
def runner(congress, tmp_path, monkeypatch) -> Runner:
    return Runner(tmp_path, monkeypatch)


def test_the_next_run_retries_a_missed_bill_behind_a_moved_cursor(congress, runner) -> None:
    congress.broken = {"hr/2": NOT_FOUND}
    first = runner.scrape()
    # The workflow stops at a failed scrape, so sync-supabase reports the miss.
    assert first.exit_code == 0 and "1 bills: hr/2" in first.output
    assert runner.sync() == 3
    assert (runner.synced, runner.pending) == (["H.R.1", "S.3"], ["hr/2"])

    # The cursor has moved, so the list no longer has hr/2.
    congress.listed = ["s/4"]
    assert runner.run() == (0, 3)
    assert (runner.synced, runner.pending) == (["S.4"], ["hr/2"])

    congress.broken = {}
    assert runner.run() == (0, 0)
    assert (runner.synced, runner.pending) == (["H.R.2", "S.4"], [])


def test_retries_are_capped_and_bills_that_fail_again_go_last(congress, runner, monkeypatch) -> None:
    monkeypatch.setattr(cli, "MAX_FEDERAL_RETRIES", 2)
    congress.broken = {bill_id: NOT_FOUND for bill_id in congress.listed}
    runner.run()

    congress.listed = []
    del congress.broken["s/3"]
    runner.run()
    assert (runner.synced, runner.pending) == ([], ["s/3", "hr/1", "hr/2"])
    runner.run("--limit", "9")
    assert (runner.synced, runner.pending) == ([], ["s/3", "hr/1", "hr/2"])
    runner.run()
    assert (runner.synced, runner.pending) == (["S.3"], ["hr/2", "hr/1"])


@pytest.mark.parametrize(
    ("cap", "minutes", "expected"), [(1, 20, ["s/4", "hr/1"]), (9, 0, ["s/4"])]
)
def test_the_limits_hold_for_missed_bills_the_list_has_again(
    congress, runner, monkeypatch, cap, minutes, expected
) -> None:
    congress.broken = {bill_id: HTTP_503 for bill_id in congress.listed}
    runner.run()
    congress.broken, congress.requested = {}, []
    congress.listed = ["hr/2", "hr/1", "s/4", "s/3"]
    monkeypatch.setattr(cli, "MAX_FEDERAL_RETRIES", cap)
    monkeypatch.setattr(cli, "FEDERAL_RETRY_MINUTES", minutes)
    assert runner.run() == (0, 3)
    details = [path for path in congress.requested if path.count("/") == 2]
    assert details == [f"119/{bill_id}" for bill_id in expected]
    assert runner.pending == [b for b in ["hr/1", "hr/2", "s/3"] if b not in expected]


def test_a_later_sync_from_an_older_database_keeps_another_runs_miss(
    congress, runner, monkeypatch
) -> None:
    congress.broken = {"hr/1": NOT_FOUND}
    runner.run()
    congress.broken, congress.listed = {}, []
    runner.scrape()
    older = cli.DEFAULT_DB
    congress.broken, congress.listed = {"s/9": NOT_FOUND}, ["s/9"]
    runner.run("--limit", "9")
    assert runner.pending == ["hr/1", "s/9"]

    monkeypatch.setattr(cli, "DEFAULT_DB", older)
    assert (runner.sync(), runner.pending) == (3, ["s/9"])
    # The next sync, of a state say, has no federal scrape to settle.
    requests = len(runner.table.requests)
    assert (runner.sync(), len(runner.table.requests)) == (0, requests)


def test_the_note_of_fetched_bills_stays_out_of_supabase(congress, runner) -> None:
    runner.scrape()
    congress.broken = {"hr/1": NOT_FOUND}
    again = ["scrape", "-j", "us", "--since", "2026-11-01"]
    assert CliRunner().invoke(cli.main, again).exit_code == 0
    assert CliRunner().invoke(cli.main, ["push-refresh-state", "-j", "us"]).exit_code == 2
    assert runner.sync() == 3
    assert list(runner.table.rows) == [("us", "119th Congress")]


def test_a_list_that_cannot_be_read_does_not_pass_for_an_empty_one(congress, runner) -> None:
    congress.broken = {"hr/1": NOT_FOUND}
    runner.run()
    congress.broken, congress.listed = {}, []
    runner.table.error = httpx.Response(400, text="down")
    assert runner.run() == (0, 1)
    # Syncing the same database again finishes the job.
    assert runner.sync() == 1
    runner.table.error = None
    assert (runner.sync(), runner.pending) == (3, ["hr/1"])


def test_a_saved_row_that_names_no_congress_is_reported_and_kept(congress, runner) -> None:
    row = {"jurisdiction": "us", "session_name": "119 Congress", "feed_cursor": "", "pending": ["s/8"]}
    runner.table.rows[("us", "119 Congress")] = row
    result = runner.scrape()
    assert result.exit_code == 0 and "'119 Congress'" in result.output
    assert runner.sync() == 3
    assert runner.table.rows[("us", "119 Congress")]["pending"] == ["s/8"]


def test_retries_stop_when_their_time_is_up(congress, runner, monkeypatch) -> None:
    congress.broken = {"hr/1": HTTP_503}
    runner.run()
    congress.broken, congress.listed = {}, ["hr/2"]
    monkeypatch.setattr(cli, "FEDERAL_RETRY_MINUTES", 0)
    assert runner.run() == (0, 3)
    assert (runner.synced, runner.pending) == (["H.R.2"], ["hr/1"])
    monkeypatch.setattr(cli, "FEDERAL_RETRY_MINUTES", 20)
    assert runner.run() == (0, 0)


def test_a_new_congress_still_retries_the_last_ones_bills(congress, runner, monkeypatch) -> None:
    monkeypatch.setattr(cli, "MAX_FEDERAL_RETRIES", 2)
    congress.listed = ["hr/1", "hr/2", "hr/3"]
    congress.broken = {bill_id: NOT_FOUND for bill_id in congress.listed}
    runner.run()

    empty = {"jurisdiction": "us", "session_name": "118th Congress", "feed_cursor": "", "pending": []}
    runner.table.rows[("us", "118th Congress")] = empty

    congress.current, congress.listed = 120, ["hr/2"]
    congress.broken, congress.requested = {}, []
    assert runner.run() == (0, 3)
    # The last one's list isn't read again, and only Congresses with misses share the cap.
    fetched = [path for path in congress.requested if path.count("/") < 3]
    assert fetched == ["120/", "120/", "120/hr/2", "119/hr/1", "119/hr/2"]
    assert runner.pending == ["hr/3"]
    assert runner.sessions == {"120th Congress": 1, "119th Congress": 0}
    for args in [("--congress", "118"), ("--bill", "s/3")]:
        assert runner.run(*args) == (0, 3)
    assert runner.run() == (0, 0)
    congress.requested.clear()
    runner.run()
    assert not [path for path in congress.requested if path.startswith("119/")]


@pytest.mark.parametrize("bill_id", ["hr1", "xx/1", "hr/0", "hr/1x"])
def test_a_malformed_bill_id_is_a_usage_error(congress, runner, bill_id) -> None:
    assert runner.scrape("--bill", bill_id).exit_code == 2
    assert congress.requested == []


def test_a_named_bill_that_does_not_exist_fails_and_is_not_retried(congress, runner) -> None:
    congress.broken = {"hr/9": NOT_FOUND, "hr/2": HTTP_503}
    result = runner.scrape("--bill", "hr/9", "--bill", " HR/2", "--bill", "s/3")
    assert result.exit_code == 1 and "hr/9 (HTTP 404)" in result.output
    assert runner.pending == ["hr/2"]

    # One that is on the list already stays there.
    congress.broken = {"hr/2": NOT_FOUND}
    assert runner.scrape("--bill", "hr/2").exit_code == 1
    assert runner.pending == ["hr/2"]


def test_a_failed_sync_keeps_the_new_miss_and_the_bill_it_did_not_store(
    congress, runner, monkeypatch
) -> None:
    congress.broken = {"hr/2": NOT_FOUND}
    runner.run()

    congress.broken = {"s/3": NOT_FOUND}
    monkeypatch.setattr(supabase_sync, "sync", lambda db: 1 / 0)
    assert runner.run() == (0, 1)
    assert runner.pending == ["hr/2", "s/3"]


def test_a_miss_joins_a_list_that_was_unreadable_at_first(congress, runner, monkeypatch) -> None:
    congress.broken = {"hr/2": NOT_FOUND}
    runner.scrape()

    reads = iter([lambda *_: 1 / 0, supabase_sync.hydrate_refresh_state])
    monkeypatch.setattr(supabase_sync, "hydrate_refresh_state", lambda *args: next(reads)(*args))
    congress.broken, congress.listed = {"s/3": NOT_FOUND}, ["s/3"]
    assert runner.scrape().exit_code == 0
    assert runner.pending == ["hr/2", "s/3"]


def test_without_the_retry_table_only_a_run_that_misses_a_bill_fails(congress, runner) -> None:
    runner.table.error = httpx.Response(404, json={"code": "PGRST205"})
    assert runner.run() == (0, 0)

    # Syncing would move the cursor past a bill that nothing remembers.
    congress.broken = {"hr/2": NOT_FOUND}
    assert runner.scrape().exit_code == 1


def test_a_run_with_nothing_to_sync_exits_1_and_saves_nothing(congress, runner, monkeypatch) -> None:
    congress.broken = {"list@0": ERROR_BODY}
    assert runner.scrape().exit_code == 1
    congress.broken = {"hr/2": NOT_FOUND}
    assert runner.scrape("--dry-run").exit_code == 1
    monkeypatch.setattr(supabase_sync, "SUPABASE_KEY", "")
    assert runner.scrape().exit_code == 1
    assert {request.method for request in runner.table.requests} == {"GET"}
