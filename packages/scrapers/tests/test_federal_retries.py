"""Retrying missed federal bills, with the real sync, SQLite and Postgres (or skipped)."""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime
from itertools import count
from pathlib import Path
from tempfile import mkdtemp
from types import SimpleNamespace

import httpx
import pytest
from click.testing import CliRunner

from axiom_bills import cli
from axiom_bills._common import db as db_module
from axiom_bills._common import supabase_sync
from axiom_bills.jurisdictions.us_federal.bill import scrape as federal

from .new_york_fakes import make_db
from .test_federal_failures import HTTP_503, NOT_FOUND, congress  # noqa: F401
from .test_new_session_sync import NEW_YORK, _on, workflow  # noqa: F401
from .test_supabase_row_level_security import MIGRATIONS, replayable, server  # noqa: F401

REAL_CURRENT_CONGRESS = federal._current_congress
TESTS = {"eq": "= '{}'", "lt": "< '{}'", "in": "= any('{{{}}}')"}
QUERIES = {
    "misses": "select split_part(session_name, 'th', 1) || '/' || bill_id as word "
              "from bills.federal_misses order by failed_at, bill_id",
    "failed_at": "select failed_at as word from bills.federal_misses order by 1",
    "now": "select clock_timestamp() as word",
    "date": "select feed_cursor as word from bills.refresh_state",
    "date_saved": "select updated_at as word from bills.refresh_state",
    "newest": "select max(last_scraped_at) as word from bills.bills",
    "bills": "select left(s.name, 3) || ' ' || b.number as word from bills.bills b "
             "join bills.sessions s on s.id = b.session_id order by 1",
}


class Remote:
    """Runs PostgREST's requests on Postgres, and fails the next of those in `fail`."""
    def __init__(self, database) -> None:
        self.database, self.fail = database, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        table, params = request.url.path.rsplit("/", 1)[1], dict(request.url.params)
        if (request.method, table) in self.fail:
            self.fail.remove((request.method, table))
            return httpx.Response(400, json={"message": "down"})
        order, columns = params.pop("order", "1").replace(".", " "), params.pop("select", None)
        key, where, body = params.pop("on_conflict", None), "true", request.content.decode()
        limit = params.pop("limit", "all")
        for column, (test, value) in ((c, v.split(".", 1)) for c, v in params.items()):
            where += f" and {column} {TESTS[test].format(value.strip('()'))}"
        if request.method == "GET":
            source = f"{table}()" if "/rpc/" in request.url.path else table
            return httpx.Response(200, json=self.rows(
                f"select {columns} from bills.{source} where {where} order by {order} limit {limit}"))
        query = f"delete from bills.{table} where {where}"
        if request.method == "POST":
            names = ", ".join(json.loads(body)[0])
            query = (f"insert into bills.{table} ({names}) select {names} from "
                     f"json_populate_recordset(null::bills.{table}, $body${body}$body$) on conflict "
                     f"({key}) do update set ({names}) = row(excluded.{names.replace(', ', ', excluded.')})")
        self.database.run(query)
        return httpx.Response(204)

    def rows(self, query: str) -> list:
        return json.loads(self.database.run(f"select coalesce(json_agg(r), '[]') from ({query}) r"))

    def __getattr__(self, name: str) -> list[str]:
        return [row["word"] for row in self.rows(QUERIES[name])]


@pytest.fixture
def remote(replayable, congress, monkeypatch) -> Remote:  # noqa: F811
    remote = Remote(replayable.create_database())
    remote.database.run("".join(path.read_text() for path in sorted(MIGRATIONS.glob("*.sql"))))
    monkeypatch.setattr(supabase_sync, "SUPABASE_KEY", "service")
    monkeypatch.setattr(supabase_sync, "_client", lambda: httpx.Client(
        base_url="https://supabase.test", transport=httpx.MockTransport(remote)))
    return remote


@pytest.fixture
def machine(remote, tmp_path, monkeypatch):
    """Make a machine with a fresh database: call it to scrape, or with "sync"."""
    def make():
        db = make_db(Path(mkdtemp(dir=tmp_path)))
        def run(*args: str) -> int:
            monkeypatch.setattr(cli, "DEFAULT_DB", db)
            monkeypatch.setattr(db_module, "DEFAULT_DB", db)
            args = ("sync-supabase",) if args == ("sync",) else ("scrape", "-j", "us", *args)
            result = CliRunner().invoke(cli.main, args)
            run.output = result.output
            return result.exit_code
        return run
    return make


@pytest.fixture
def refresh(machine):
    """The workflow's scrape and sync. Its --since is past every update. "--since", ""
    makes it a full refresh."""
    def refresh(*args: str) -> tuple[int, int]:
        run = machine()
        return run("--since", "2099-01-01", *args), run("sync")
    return refresh


def test_an_unreadable_bill_is_retried_until_it_can_be_read(congress, remote, refresh) -> None:
    congress.broken = {"hr/2/actions": HTTP_503, "s/3": NOT_FOUND}
    assert refresh() == (0, 3)
    assert (remote.bills, remote.misses) == (["119 H.R.1"], ["119/hr/2", "119/s/3"])
    congress.listed, congress.broken = [], {"hr/2": NOT_FOUND}
    assert refresh() == (0, 3)
    congress.broken = {}
    assert refresh() == (0, 0)
    assert (remote.bills, remote.misses) == (["119 H.R.1", "119 H.R.2", "119 S.3"], [])


def test_an_older_fetch_never_erases_a_newer_failure(congress, remote, machine) -> None:
    older, newer = machine(), machine()
    assert older() == 0
    congress.broken = {"hr/1": NOT_FOUND}
    assert (newer(), newer("sync"), older("sync")) == (0, 3, 3)
    assert remote.misses == ["119/hr/1"]


def test_the_times_come_from_the_database(remote) -> None:
    before = remote.now
    rows = [{"session_name": "119th Congress", "bill_id": "hr/9", "failed_at": "2020-01-01"}]
    with supabase_sync._client() as client:
        for _ in range(2):  # an insert, then an update
            supabase_sync._upsert(client, "federal_misses", rows, on_conflict="session_name,bill_id")
            assert before < remote.failed_at < remote.now
            before = remote.failed_at


def test_a_retry_does_not_move_the_date(congress, remote, refresh, monkeypatch) -> None:
    congress.broken, congress.listed = {"hr/2": NOT_FOUND}, ["hr/2"]
    refresh()
    congress.broken, congress.listed, asked = {}, [], remote.now
    monkeypatch.setattr(congress, "get", lambda *a, get=congress.get, **k: (
        asked.extend(remote.now) or get(*a, **k)))
    refresh()
    assert asked[0] < remote.date[0] < asked[1]
    # s/2 changes after that run read the list, but before it stored hr/2.
    congress.updated = {"s/2": remote.date[0], "s/1": "2020-01-01"}
    congress.listed = ["s/2", "s/1"]
    assert refresh() == (0, 0)
    assert remote.bills == ["119 H.R.2", "119 S.2"]


@pytest.mark.parametrize(("args", "codes", "advances", "misses"), [
    (("--bill", "hr/2"), (0, 0), False, []), (("--bill", "s/3"), (1, 3), False, ["119/hr/2"]),
    (("--limit", "1"), (0, 3), False, ["119/hr/2"]), ((), (0, 3), True, ["119/s/3"]),
    (("--since", "2020-01-01"), (0, 3), True, ["119/s/3"]),
])
def test_the_date_needs_the_whole_list(
    congress, remote, refresh, machine, args, codes, advances, misses) -> None:
    congress.broken = {"hr/2": NOT_FOUND}
    refresh()
    date, saved, run, congress.broken = remote.date, remote.date_saved, machine(), {"s/3": NOT_FOUND}
    assert (run(*args), run("sync")) == codes
    assert (remote.date > date, remote.date_saved > saved, remote.misses) == (advances, advances, misses)


@pytest.mark.parametrize("args", [("--bill", "s/3", "--bill", "hr/2"), ("--limit", "3"), ()])
def test_a_failed_fetch_removes_nothing(congress, remote, refresh, machine, args) -> None:
    congress.broken = {"hr/2": NOT_FOUND}
    refresh()
    date, run = remote.date, machine()
    remote.fail = [("POST", "federal_misses")]
    assert run(*args) == 1  # so the workflow doesn't sync, but someone might
    assert run("sync") == 3
    assert (remote.misses, remote.date) == (["119/hr/2"], date)


@pytest.mark.parametrize("table", ["federal_misses", "refresh_state", "federal_clock"])
def test_an_unreadable_list_stops_the_run_before_any_request(congress, remote, machine, table) -> None:
    remote.fail = [("GET", table)] * 2
    assert (machine()(), congress.requested) == (1, [])
    remote.fail = [("GET", table)]
    assert machine()() == 0


def test_a_sync_that_fails_halfway_can_be_repeated(congress, remote, machine) -> None:
    congress.broken, run = {"hr/2": NOT_FOUND}, machine()
    run()
    date = remote.date
    for request in [("GET", "federal_misses"), ("POST", "refresh_state")]:
        remote.fail = [request]
        assert (run("sync"), remote.date) == (1, date)
    assert run("sync") == 3 and remote.date > date
    congress.broken, remote.fail = {}, [("DELETE", "federal_misses")]
    assert (run(), run("sync"), run("sync")) == (0, 1, 0)
    assert remote.misses == []


def test_scrapes_add_up_until_a_sync(congress, remote, machine) -> None:
    congress.broken, run = {"hr/2": NOT_FOUND}, machine()
    run()
    began, congress.broken = remote.now, {"s/3": NOT_FOUND}
    assert (run(), run("--bill", "hr/1"), run("sync")) == (0, 0, 3)
    assert remote.misses == ["119/s/3"] and remote.date > began
    assert run("sync") == 3  # still waiting, even without new fetches


def test_other_sessions_misses_are_reported_and_left_alone(congress, remote, machine) -> None:
    remote.database.run("insert into bills.federal_misses (session_name, bill_id) values ('0119th Congress', 'hr/8'), "
                        "('118th Congress', 'hr/1'), ('119th Congress', 'hr/1')")
    run = machine()
    assert run("sync") == 0  # nothing federal to settle
    with sqlite3.connect(cli.DEFAULT_DB) as conn:
        conn.execute("DROP TABLE refresh_state")  # as in an older database
    assert (run(), run("sync")) == (0, 3)
    assert "hr/8 (0119th Congress)" in run.output
    assert "119/hr/8" not in congress.requested
    assert sorted(remote.misses) == ["0119/hr/8", "118/hr/1"]


def test_retries_come_last_and_stop_at_both_limits(congress, remote, refresh, monkeypatch) -> None:
    congress.listed = ["hr/1", "hr/2", "hr/3", "hr/4"]
    congress.broken = dict.fromkeys(congress.listed, NOT_FOUND)
    refresh()
    monkeypatch.setattr(federal, "MAX_RETRIES", 2)

    def tried(*listed: str) -> list[str]:
        congress.requested.clear()
        congress.listed = list(listed)
        refresh()
        return [path for path in congress.requested if path.count("/") == 2]
    # hr/3 is listed again, so it goes before those that haven't changed.
    assert tried("hr/3", "s/5") == ["119/s/5", "119/hr/3", "119/hr/1"]
    assert remote.misses == ["119/hr/2", "119/hr/4", "119/hr/3", "119/hr/1"]
    # Listed again but not tried, hr/2 has a new miss. Those that failed again go last.
    assert tried("hr/1", "hr/3", "hr/2") == ["119/hr/1", "119/hr/3"]
    assert remote.misses == ["119/hr/4", "119/hr/2", "119/hr/1", "119/hr/3"]
    congress.broken = {}
    # Ten minutes pass at each look at the clock.
    monkeypatch.setattr(federal, "time", SimpleNamespace(monotonic=count(0, 600).__next__))
    assert tried("hr/3", "s/5") == ["119/s/5", "119/hr/3"]
    assert remote.misses == ["119/hr/4", "119/hr/2", "119/hr/1"]


def test_an_update_after_an_outage_is_read_in_the_next_run(congress, remote, refresh, monkeypatch) -> None:
    congress.listed = [f"hr/{number}" for number in range(1, 10)]
    congress.broken = dict.fromkeys(congress.listed, httpx.Response(403))
    assert refresh("--since", "") == (0, 3)
    monkeypatch.setattr(federal, "MAX_RETRIES", 2)
    congress.listed, congress.broken = ["hr/7"], {}
    assert refresh() == (0, 3)
    assert remote.bills == ["119 H.R.1", "119 H.R.7"]


@pytest.mark.parametrize(("limit", "minutes"), [(1, 0), (200, 30)])
def test_a_full_refresh_tries_every_bill(congress, remote, refresh, monkeypatch, limit, minutes) -> None:
    congress.broken = dict.fromkeys(congress.listed, NOT_FOUND)
    refresh()
    monkeypatch.setattr(federal, "MAX_RETRIES", limit)
    monkeypatch.setattr(federal, "time", SimpleNamespace(monotonic=count(0, minutes * 60).__next__))
    congress.broken = {}
    assert refresh("--since", "") == (0, 0)
    assert (remote.bills, remote.misses) == (["119 H.R.1", "119 H.R.2", "119 S.3"], [])


def test_a_first_sync_that_fails_does_not_lose_updates(congress, remote, machine) -> None:
    congress.listed, congress.updated = ["hr/1"], {"hr/1": "2026-12-24T01:00:00Z"}
    run, remote.fail = machine(), [("POST", "bills")]
    assert (run("--since", "2026-12-23"), run("sync")) == (0, 1)
    run = machine()  # the workflow now asks for less, as if hr/1 had been synced
    assert (run("--since", "2026-12-25"), run("sync")) == (0, 0)
    assert remote.bills == ["119 H.R.1"]


def half_a_sync(client, table, rows, upsert=supabase_sync._upsert, **options):
    done = upsert(client, table, rows[:1] if table == "bills" else rows, **options)
    if table == "bills":
        raise RuntimeError("down")
    return done


BEFORE, EARLIER = "2026-12-01T07:00:00-05:00", "2026-10-01T00:00:00-04:00"
BEGINNING = "1970-01-01T00:00:00-05:00"


@pytest.mark.parametrize(("args", "synced", "starts"), [
    (("--limit", "1"), True, {BEFORE}),
    (("--limit", "1", "--since", "2026-10-01"), True, {BEFORE}),
    (("--bill", "hr/4"), True, {BEFORE}),
    (("--congress", "118", "--bill", "hr/4"), True, {BEFORE, BEGINNING}),
    (("--congress", "118", "--since", "2026-10-01"), False, {BEFORE, EARLIER}),
    (("--since", ""), False, {BEFORE}),
    (("--since", "2099-01-01"), False, {BEFORE}),
    (("--since", "2099-01-01"), True, {BEFORE}),
    (("--since", "2026-10-01"), False, {EARLIER}),
])
def test_the_first_run_of_any_kind_stores_where_the_next_one_starts(
    congress, remote, refresh, machine, monkeypatch, args, synced, starts) -> None:
    refresh()
    # As when the migration has just been applied, and two more bills have changed.
    remote.database.run("delete from bills.refresh_state; "
                        "update bills.bills set last_scraped_at = '2026-12-01T12:00:00Z'")
    congress.listed = ["hr/4", "hr/5"]
    congress.updated = dict.fromkeys(congress.listed, "2026-12-10T00:00:00Z")
    run = machine()
    assert (run(*args), set(remote.date)) == (0, starts)
    with monkeypatch.context() as patch:
        if not synced:
            patch.setattr(supabase_sync, "_upsert", half_a_sync)
        assert run("sync") == (0 if synced else 1)
    # A sync moves last_scraped_at at its end, so one that fails leaves it.
    assert (remote.newest[0] > "2026-12-10") == synced
    assert refresh("--since", remote.newest[0]) == (0, 0)
    assert {"119 H.R.4", "119 H.R.5"} <= set(remote.bills)


def test_a_failed_sync_does_not_move_a_stored_date(congress, remote, refresh, machine) -> None:
    refresh()
    date, run = remote.date, machine()
    congress.listed, congress.updated = ["hr/9"], {"hr/9": "2098-01-01T00:00:00Z"}
    remote.fail = [("POST", "bills")]
    assert run("--since", "2098-06-01") == 0
    assert f"Refresh since {cli._parse_since_cursor(date[0]).isoformat()} instead" in run.output
    assert (run("sync"), remote.date) == (1, date)
    assert refresh() == (0, 0)
    assert "119 H.R.9" in remote.bills


@pytest.mark.parametrize(("since", "read"), [("2099-01-01", False), ("2020-01-01", True), ("", True)])
def test_an_earlier_since_and_a_full_refresh_go_past_the_stored_date(
    congress, remote, refresh, since, read) -> None:
    refresh()
    congress.listed, congress.updated = ["hr/9"], {"hr/9": "2020-06-01T00:00:00Z"}
    assert refresh("--since", since) == (0, 0)
    assert ("119 H.R.9" in remote.bills) == read


def test_the_undo_steps_leave_nothing_behind(congress, remote, refresh) -> None:
    refresh()
    migration = (MIGRATIONS / cli.FEDERAL_MISSES_MIGRATION).read_text()
    remote.database.run("\n".join(re.findall(r"^--      (.+;)$", migration, re.MULTILINE)))
    assert remote.date == []
    assert remote.database.run(
        "select to_regclass('bills.federal_misses'), to_regproc('bills.stamp_federal_miss'), "
        "to_regproc('bills.federal_clock')") == "||"
    remote.database.run(migration)
    assert refresh() == (0, 0)


def test_a_waiting_bill_listed_twice_is_saved_once(congress, remote, refresh, monkeypatch) -> None:
    congress.listed, congress.broken = ["hr/1"], {"hr/1": NOT_FOUND}
    refresh()
    monkeypatch.setattr(federal, "MAX_RETRIES", 0)
    congress.listed = ["s/4", "hr/1", "hr/1"]
    assert refresh() == (0, 3)
    assert remote.misses == ["119/hr/1"]


@pytest.fixture
def clock(congress, monkeypatch):
    """Set the time in Washington on January 3, 2027, for the real choice of Congress."""
    monkeypatch.setattr(federal, "_current_congress", REAL_CURRENT_CONGRESS)
    return lambda *time: _on(monkeypatch, datetime(2027, 1, 3, *time, tzinfo=NEW_YORK))


@pytest.mark.parametrize("has_table", [True, False])
def test_the_first_refresh_of_a_new_congress(
    congress, remote, machine, workflow, clock, has_table) -> None:  # noqa: F811
    """The workflow's runs just before and at noon, with a bill of the 119th waiting."""
    clock(11, 59)
    run, congress.broken = machine(), {"hr/2": NOT_FOUND}
    assert (run(*workflow()), run("sync")) == (0, 3)
    old = ["119 H.R.1", "119 S.3"]
    assert (remote.bills, remote.misses) == (old, ["119/hr/2"])
    if not has_table:
        remote.database.run("drop table bills.federal_misses")

    clock(12, 0)
    congress.requested, congress.broken = [], {"s/3": NOT_FOUND} if has_table else {}
    # Older than the 119th's newest scrape, so its date would hide them.
    congress.updated = dict.fromkeys(congress.listed, "2020-01-01T00:00:00Z")
    run = machine()
    assert run(*workflow()) == 0
    assert ("Can't keep unreadable bills" in run.output) != has_table
    assert {path.split("/")[0] for path in congress.requested} == {"120"}
    assert run("sync") == (3 if has_table else 0)
    if not has_table:
        assert remote.bills == [*old, "120 H.R.1", "120 H.R.2", "120 S.3"]
        return
    assert "hr/2 (119th Congress), s/3 (120th Congress)" in run.output
    assert remote.bills == [*old, "120 H.R.1", "120 H.R.2"]
    assert remote.misses == ["119/hr/2", "120/s/3"]

    # Each Congress takes up its own waiting bills, whichever is sitting.
    congress.listed, congress.broken, run = [], {}, machine()
    assert (run(*workflow(congress="119")), run("sync")) == (0, 3)
    assert remote.misses == ["120/s/3"]
    run = machine()
    assert (run(*workflow()), run("sync"), remote.misses) == (0, 0, [])
    assert remote.bills == ["119 H.R.1", "119 H.R.2", "119 S.3", "120 H.R.1", "120 H.R.2", "120 S.3"]


@pytest.mark.parametrize("args", [
    ("--limit", "1"), ("--bill", "hr/1"), ("--congress", "119", "--limit", "1")])
def test_a_smaller_run_does_not_hide_a_new_congress(
    congress, remote, machine, workflow, clock, args) -> None:  # noqa: F811
    clock(11, 59)
    run = machine()
    assert (run(*workflow()), run("sync")) == (0, 0)
    clock(12, 0)
    congress.updated = dict.fromkeys(congress.listed, "2020-01-01T00:00:00Z")
    for step in (args, workflow):
        run = machine()
        assert (run(*(step() if callable(step) else step)), run("sync")) == (0, 0)
    assert remote.bills[-3:] == ["120 H.R.1", "120 H.R.2", "120 S.3"]


def test_the_date_of_the_121st_congress_has_its_name(congress, remote, refresh) -> None:
    congress.current = 121
    assert refresh("--congress", "120") == (0, 0)
    assert {row["word"] for row in remote.rows(
        "select session_name as word from bills.refresh_state")} == {"120th Congress", "121st Congress"}


@pytest.fixture
def retry_service(monkeypatch, congress):  # noqa: F811
    from unittest.mock import MagicMock

    client = MagicMock()
    client.congress = congress
    client.__enter__.return_value = client
    monkeypatch.setattr(supabase_sync, "SUPABASE_KEY", "test")
    monkeypatch.setattr(supabase_sync, "_client", lambda: client)
    monkeypatch.setattr(supabase_sync, "_select_all", client.select)
    monkeypatch.setattr(supabase_sync, "newest_federal_scrape", client.newest)
    monkeypatch.setattr(cli, "_store_federal_dates", client.store)
    monkeypatch.setattr(cli, "_federal_fetches", client.fetches)
    monkeypatch.setattr(cli, "connect", client.connect)
    monkeypatch.setattr(supabase_sync, "sync", lambda _: {"sessions": 1})
    client.newest.return_value = None
    client.fetches.return_value = []
    return client


def test_transition_read_retries(retry_service):
    retry_service.congress.listed = []
    rows = [{"session_name": name + " Congress", "bill_id": f"hr/{i}"}
            for i, name in enumerate(["102nd", "102th", "102st", "103th"], 1)]

    def select(client, table, query):
        if table == "federal_misses":
            return [r for r in rows if r["session_name"] in query["session_name"]]
        return [{"began_at": BEFORE}] if table == "rpc/federal_clock" else []

    retry_service.select.side_effect = select
    scraper = federal.FederalScraper(congress=102)
    cli._take_up_federal_misses(scraper)
    assert [b.number for b in scraper.bills_iter()] == ["H.R.1", "H.R.2"]


def test_transition_settle_retries(retry_service):
    retry_service.fetches.return_value = [
        {"session_name": "102nd Congress", "bill_id": "hr/2", "began_at": BEFORE}]
    rows = [{"session_name": name + " Congress", "bill_id": "hr/2"}
            for name in ("102nd", "102th", "102st", "103th")]
    retry_service.select.side_effect = [rows, rows[2:]]
    assert cli._settle_federal_misses() == ["hr/2 (102st Congress)", "hr/2 (103th Congress)"]
    assert [call.kwargs["params"] for call in retry_service.delete.call_args_list] == [
        {"session_name": f"eq.{name} Congress", "bill_id": "eq.hr/2", "failed_at": f"lt.{BEFORE}"}
        for name in ("102nd", "102th")]


@pytest.mark.parametrize("limited, newest, stops", [
    (True, None, True), (False, None, False), (True, BEFORE, False),
])
def test_transition_missing_table(retry_service, limited, newest, stops):
    retry_service.select.side_effect = RuntimeError("PGRST205")
    retry_service.newest.return_value = newest
    scraper = federal.FederalScraper(limit=1 if limited else None)
    if stops:
        with pytest.raises(cli.click.ClickException, match="--limit"):
            cli._take_up_federal_misses(scraper)
        assert retry_service.congress.requested == []
    else:
        assert cli._take_up_federal_misses(scraper) is None


@pytest.mark.parametrize("since, newest, expected", [
    (None, None, BEGINNING), (EARLIER, None, EARLIER),
    (EARLIER, BEFORE, EARLIER), (BEFORE, EARLIER, EARLIER),
])
def test_transition_initial_dates(retry_service, since, newest, expected):
    retry_service.select.side_effect = [[], [], [{"began_at": BEFORE}]]
    retry_service.newest.side_effect = lambda name: newest if name == "118th Congress" else BEFORE
    scraper = federal.FederalScraper(congress=118, since=cli._parse_since_cursor(since) if since else None)
    cli._take_up_federal_misses(scraper)
    retry_service.store.assert_called_once_with(
        retry_service, {"118th Congress": expected, "119th Congress": BEFORE})


def test_transition_empty_sync(retry_service):
    retry_service.select.return_value = [{"session_name": "119th Congress", "bill_id": "hr/2"}]
    result = CliRunner().invoke(cli.main, ["sync-supabase"])
    assert result.exit_code == 3, result.output
    assert "hr/2 (119th Congress)" in result.output
    retry_service.store.assert_not_called()
    retry_service.delete.assert_not_called()


def test_transition_state_only_sync(retry_service):
    retry_service.connect.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = None
    assert CliRunner().invoke(cli.main, ["sync-supabase"]).exit_code == 0
    retry_service.select.assert_not_called()


def test_transition_sync_before_migration(retry_service):
    retry_service.select.side_effect = RuntimeError("PGRST205")
    assert CliRunner().invoke(cli.main, ["sync-supabase"]).exit_code == 0
    retry_service.select.assert_called_once()


def test_transition_local_only_sync(monkeypatch, retry_service):
    monkeypatch.setattr(supabase_sync, "sync", lambda _: {})
    retry_service.select.side_effect = AssertionError("no remote configured")
    assert CliRunner().invoke(cli.main, ["sync-supabase"]).exit_code == 0
    retry_service.select.assert_not_called()


def test_transition_marker_does_not_rename_session(retry_service):
    retry_service.fetches.return_value = [
        {"session_name": "102nd Congress", "bill_id": "", "began_at": BEFORE}]
    retry_service.select.return_value = []
    assert cli._settle_federal_misses() == []
    retry_service.store.assert_called_once_with(retry_service, {"102nd Congress": BEFORE})


def test_transition_duplicate_misses(retry_service, monkeypatch):
    monkeypatch.setattr(federal, "MAX_RETRIES", 1)
    retry_service.congress.listed = ["hr/1"]
    retry_service.congress.updated = {"hr/1": "2027-01-03"}
    rows = [{"session_name": name + " Congress", "bill_id": bill}
            for name, bill in [("102th", "s/1"), ("102nd", "hr/1"), ("102th", "hr/1")]]

    def select(client, table, query):
        if table == "federal_misses":
            assert query["order"] == "failed_at.asc,bill_id.asc"
            assert query["session_name"] == "in.(102nd Congress,102th Congress)"
            return rows
        if table == "refresh_state":
            return [{"session_name": "102nd Congress", "feed_cursor": "2027-01-03T13:00"}]
        return [{"began_at": BEFORE}]

    retry_service.select.side_effect = select
    saved = []
    monkeypatch.setattr(supabase_sync, "_upsert", lambda client, table, rows, **kw: saved.extend(rows))
    scraper = federal.FederalScraper(congress=102, since=datetime(2027, 1, 3, 13))
    cli._take_up_federal_misses(scraper)
    assert [b.number for b in scraper.bills_iter()] == ["S.1"]
    assert saved == [{"session_name": "102nd Congress", "bill_id": "hr/1"}]
