"""The federal scrape when Congress.gov withholds a bill or the bill list.

Congress.gov and Supabase are fakes. Each run starts from a fresh database, as
the refresh workflow does, so only what reached Supabase carries over.
"""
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
from axiom_bills.jurisdictions.us_federal.bill.scrape import FederalScraper

from .new_york_fakes import make_db
from .test_refresh_state import FakeRefreshStateTable, _serve

KEY = "SENTINEL-KEY-VALUE"
NOT_FOUND = {"error": "Unknown resource"}
URL = f"https://api.congress.gov/v3?api_key={KEY}"
HTTP_503 = httpx.HTTPStatusError(URL, request=httpx.Request("GET", URL), response=httpx.Response(503))


class FakeCongress:
    """Stands in for the HTTP client. `broken` maps a path to a reply or an error."""

    def __init__(self) -> None:
        self.listed = ["hr/1", "hr/2", "s/3"]
        self.broken: dict[str, dict | Exception] = {}

    def get_json(self, url: str, *, params: dict) -> dict:
        path = url.partition("/bill/119")[2].strip("/") or f"list@{params['offset']}"
        reply = self.broken.get(path)
        if isinstance(reply, Exception):
            raise reply
        if reply is not None:
            return reply
        if path.startswith("list@"):
            ids = [bill_id.split("/") for bill_id in self.listed[params["offset"] :][:250]]
            bills = [{"type": kind.upper(), "number": number} for kind, number in ids]
            return {"bills": bills, "pagination": {"next": "more"}}
        if path.endswith("/actions"):
            return {"actions": [{"actionDate": "2026-11-01", "text": "Introduced"}]}
        return {"textVersions": []} if path.endswith("/text") else {"bill": {"title": path}}

    def close(self) -> None:
        pass


@pytest.fixture
def congress(monkeypatch) -> FakeCongress:
    api = FakeCongress()
    monkeypatch.setenv("CONGRESS_API_KEY", KEY)
    monkeypatch.setattr(base, "RateLimitedClient", lambda **_: api)
    return api


def collect(**options) -> tuple[list[str], str]:
    numbers = []
    try:
        for bill in FederalScraper(congress=119, **options).bills_iter():
            numbers.append(bill.number)
    except ScrapeFailed as failure:
        return numbers, str(failure)
    return numbers, ""


@pytest.mark.parametrize(
    ("path", "reply", "reason"),
    [
        ("hr/1", NOT_FOUND, "no bill in the reply"),
        ("hr/1", HTTP_503, "HTTP 503"),
        ("hr/1/actions", httpx.ConnectError(URL), "ConnectError"),
    ],
)
def test_a_scrape_yields_the_rest_then_names_what_it_missed(congress, path, reply, reason) -> None:
    congress.broken = {path: reply, "s/3": NOT_FOUND}

    numbers, message = collect()

    assert numbers == ["H.R.2"]
    assert message == f"Couldn't fetch 2 bills: hr/1 ({reason}), s/3 (no bill in the reply)"
    assert KEY not in message


@pytest.mark.parametrize("offset", [0, 250])
def test_a_list_reply_without_bills_fails_before_any_bill(congress, offset) -> None:
    congress.listed = [f"hr/{n}" for n in range(251)]
    congress.broken = {f"list@{offset}": {"error": KEY}}

    assert collect() == ([], "The bill list reply has no bills key")


def test_the_limit_applies_to_the_list_and_not_to_named_bills(congress) -> None:
    assert collect(limit=1) == (["H.R.1"], "")
    assert collect(limit=1, bill_ids=["HR/1", "s/3"]) == (["H.R.1", "S.3"], "")


class Runner:
    """The refresh workflow's scrape and sync."""

    def __init__(self, tmp_path, monkeypatch) -> None:
        self.tmp_path, self.monkeypatch = tmp_path, monkeypatch
        self.table = FakeRefreshStateTable()
        self.synced: list[str] = []
        self.sync_error: Exception | None = None
        _serve(monkeypatch, self.table)
        monkeypatch.setattr(supabase_sync, "SUPABASE_KEY", "service")
        monkeypatch.setattr(supabase_sync, "sync", self._sync)

    def _sync(self, db: str) -> dict[str, int]:
        if self.sync_error:
            raise self.sync_error
        with sqlite3.connect(db) as conn:
            self.synced = [n for (n,) in conn.execute("SELECT number FROM bills ORDER BY number")]
        return {"bills": len(self.synced)}

    def scrape(self, *args: str) -> Result:
        db = make_db(Path(mkdtemp(dir=self.tmp_path)))
        self.monkeypatch.setattr(cli, "DEFAULT_DB", db)
        self.monkeypatch.setattr(db_module, "DEFAULT_DB", db)
        args = ("-j", "us", "--congress", "119", "--since", "2026-11-01", *args)
        return CliRunner().invoke(cli.main, ["scrape", *args])

    def sync(self) -> int:
        return CliRunner().invoke(cli.main, ["sync-supabase"]).exit_code

    @property
    def pending(self) -> list[str] | None:
        row = self.table.rows.get(("us", "119th Congress"))
        return row and row["pending"]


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

    # The cursor has moved, so the list no longer has hr/2. A second miss stays
    # on the retry list and holds nothing up.
    congress.listed = ["s/4"]
    assert "1 bills: hr/2" in runner.scrape().output
    assert runner.sync() == 3
    assert (runner.synced, runner.pending) == (["S.4"], ["hr/2"])

    congress.broken = {}
    assert runner.scrape().exit_code == 0
    assert runner.sync() == 0
    assert (runner.synced, runner.pending) == (["H.R.2", "S.4"], [])


def test_a_failed_sync_keeps_the_new_miss_and_the_bill_it_did_not_store(congress, runner) -> None:
    congress.broken = {"hr/2": NOT_FOUND}
    runner.scrape()
    runner.sync()

    congress.broken = {"s/3": NOT_FOUND}
    runner.sync_error = RuntimeError("down")
    assert runner.scrape().exit_code == 0
    assert runner.sync() == 1
    assert runner.pending == ["hr/2", "s/3"]


def test_a_miss_joins_a_retry_list_that_could_not_be_read_at_first(
    congress, runner, monkeypatch
) -> None:
    congress.broken = {"hr/2": NOT_FOUND}
    runner.scrape()

    hydrate, errors = supabase_sync.hydrate_refresh_state, [RuntimeError("down")]

    def fail_once(*args):
        if errors:
            raise errors.pop()
        return hydrate(*args)

    monkeypatch.setattr(supabase_sync, "hydrate_refresh_state", fail_once)
    congress.broken = {"s/3": NOT_FOUND}
    congress.listed = ["s/3"]
    assert runner.scrape().exit_code == 0
    assert runner.pending == ["hr/2", "s/3"]


def test_without_the_retry_table_only_a_run_that_misses_a_bill_fails(congress, runner) -> None:
    runner.table.error = httpx.Response(404, json={"code": "PGRST205"})
    assert runner.scrape().exit_code == 0
    assert runner.sync() == 0

    # Syncing would move the cursor past a bill that nothing remembers.
    congress.broken = {"hr/2": NOT_FOUND}
    assert runner.scrape().exit_code == 1


def test_a_failed_list_stops_the_workflow_before_the_sync(congress, runner) -> None:
    congress.broken = {"list@0": NOT_FOUND}

    result = runner.scrape()

    assert result.exit_code == 1 and "no bills key" in result.output


def test_a_dry_run_saves_nothing(congress, runner) -> None:
    congress.broken = {"hr/2": NOT_FOUND}

    assert runner.scrape("--dry-run").exit_code == 1
    assert runner.table.requests == []


def test_without_supabase_the_scrape_itself_fails(congress, runner, monkeypatch) -> None:
    monkeypatch.setattr(supabase_sync, "SUPABASE_KEY", "")
    congress.broken = {"hr/2": NOT_FOUND}

    assert runner.scrape().exit_code == 1
    assert runner.table.requests == []
