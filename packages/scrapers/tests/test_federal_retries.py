"""Retrying missed federal bills, with the real sync: local SQLite, and a real
Postgres behind a stand-in for PostgREST. Skips without a server."""
from __future__ import annotations

import json
from pathlib import Path
from tempfile import mkdtemp

import httpx
import pytest
from click.testing import CliRunner

from axiom_bills import cli
from axiom_bills._common import db as db_module
from axiom_bills._common import supabase_sync
from axiom_bills.jurisdictions.us_federal.bill import scrape as federal

from .new_york_fakes import make_db
from .test_federal_failures import NOT_FOUND, congress  # noqa: F401
from .test_supabase_row_level_security import MIGRATIONS, replayable, server  # noqa: F401

TESTS = {"eq": "= '{}'", "lt": "< '{}'", "in": "= any('{{{}}}')"}
QUERIES = {
    "misses": "select split_part(session_name, 'th', 1) || '/' || bill_id as word "
              "from bills.federal_misses order by failed_at, bill_id",
    "failed_at": "select failed_at as word from bills.federal_misses order by 1",
    "date": "select feed_cursor as word from bills.refresh_state",
    "bills": "select left(s.name, 3) || ' ' || b.number as word from bills.bills b "
             "join bills.sessions s on s.id = b.session_id order by 1",
}


class Remote:
    """Runs PostgREST's requests on Postgres. It fails the next of the requests in `fail`."""

    def __init__(self, database) -> None:
        self.database, self.fail = database, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        table, params = request.url.path.rsplit("/", 1)[1], dict(request.url.params)
        if (request.method, table) in self.fail:
            self.fail.remove((request.method, table))
            return httpx.Response(400, json={"message": "down"})
        order, columns = params.pop("order", "1").replace(".", " "), params.pop("select", None)
        key, where, body = params.pop("on_conflict", None), "true", request.content.decode()
        for column, (test, value) in ((c, v.split(".", 1)) for c, v in params.items()):
            where += f" and {column} {TESTS[test].format(value.strip('()'))}"
        if request.method == "GET":
            return httpx.Response(200, json=self.rows(
                f"select {columns} from bills.{table} where {where} order by {order}"))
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
            return CliRunner().invoke(cli.main, args).exit_code
        return run
    return make


@pytest.fixture
def refresh(machine):
    """The workflow's scrape and sync. Its --since is past every update."""
    def refresh(*args: str) -> tuple[int, int]:
        run = machine()
        return run("--since", "2099-01-01", *args), run("sync")
    return refresh


def test_a_missed_bill_is_retried_until_a_fetch_succeeds(congress, remote, refresh) -> None:
    congress.broken = {"hr/2": NOT_FOUND}
    assert refresh() == (0, 3)
    assert (remote.bills, remote.misses) == (["119 H.R.1", "119 S.3"], ["119/hr/2"])
    congress.listed = []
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
    # Nor does saving an older failure turn its time back.
    row = {"session_name": "119th Congress", "bill_id": "hr/1", "failed_at": "2020-01-01T00:00Z"}
    with supabase_sync._client() as client:
        supabase_sync._upsert(client, "federal_misses", [row], on_conflict="session_name,bill_id")
    assert remote.failed_at > ["2026"]


def test_a_retry_does_not_move_the_date(congress, remote, refresh, monkeypatch) -> None:
    congress.broken, congress.listed = {"hr/2": NOT_FOUND}, ["hr/2"]
    refresh()
    congress.broken, congress.listed, asked = {}, [], [federal._now()]
    monkeypatch.setattr(congress, "get", lambda *a, get=congress.get, **k: (
        asked.append(federal._now()) or get(*a, **k)))
    refresh()
    assert asked[0] < remote.date[0] < asked[1]
    # s/2 changes after that run read the list, but before it stored hr/2.
    congress.updated = {"s/2": remote.date[0], "s/1": asked[0]}
    congress.listed = ["s/2", "s/1"]
    assert refresh() == (0, 0)
    assert remote.bills == ["119 H.R.2", "119 S.2"]


@pytest.mark.parametrize(("args", "advances", "misses"), [
    (("--bill", "hr/2", "--bill", "hr/9"), False, []), (("--limit", "1"), False, ["119/hr/2"]),
    ((), True, ["119/s/3"]), (("--since", "2020-01-01"), True, ["119/s/3"]),
])
def test_the_date_needs_the_whole_list(
    congress, remote, refresh, machine, args, advances, misses) -> None:
    congress.broken = {"hr/2": NOT_FOUND}
    refresh()
    date, run = remote.date, machine()
    congress.broken = {"hr/9": NOT_FOUND, "s/3": NOT_FOUND}
    run(*args), run("sync")
    assert (remote.date > date, remote.misses) == (advances, misses)


@pytest.mark.parametrize("table", ["federal_misses", "refresh_state"])
def test_an_unreadable_list_stops_the_run_before_any_request(congress, remote, machine, table) -> None:
    remote.fail = [("GET", table)] * 2
    assert (machine()(), congress.requested) == (1, [])
    remote.fail = [("GET", table)]
    assert machine()() == 0


def test_nothing_is_lost_when_supabase_fails_halfway(congress, remote, machine) -> None:
    congress.broken, run = {"hr/2": NOT_FOUND}, machine()
    remote.fail = [("POST", "federal_misses")]
    assert (run(), run()) == (1, 0)  # after a 1 the workflow doesn't sync
    for request in [("GET", "federal_misses"), ("POST", "refresh_state")]:
        remote.fail = [request]
        assert (run("sync"), remote.date) == (1, [])
    assert run("sync") == 3 and remote.date

    congress.broken, remote.fail = {}, [("DELETE", "federal_misses")]
    assert (run(), run("sync"), run("sync")) == (0, 1, 0)
    assert remote.misses == []


def test_other_sessions_misses_are_reported_and_left_alone(congress, remote, machine, refresh) -> None:
    remote.database.run("insert into bills.federal_misses values ('0119th Congress', 'hr/8', now()), "
                        "('118th Congress', 'hr/1', now()), ('119th Congress', 'hr/1', now())")
    assert machine()("sync") == 0  # nothing federal to settle
    assert refresh() == (0, 3)
    assert "119/hr/8" not in congress.requested
    assert remote.misses == ["118/hr/1", "0119/hr/8"]


def test_a_new_congress_leaves_the_last_ones_bills_alone(congress, remote, refresh) -> None:
    congress.broken = {"hr/2": NOT_FOUND}
    refresh()
    congress.current, congress.broken = 120, {}
    # The first sync stops: _map_bill_ids gives a new session's bills the old ones' ids.
    assert (refresh(), refresh()) == ((0, 1), (0, 3))
    assert remote.bills == ["119 H.R.1", "119 S.3", "120 H.R.1", "120 H.R.2", "120 S.3"]
    assert remote.misses == ["119/hr/2"]
    assert refresh("--congress", "119") == (0, 0)


def test_retries_come_last_and_stop_at_both_limits(congress, remote, refresh, monkeypatch) -> None:
    congress.listed = ["hr/1", "hr/2", "hr/3"]
    congress.broken = dict.fromkeys(congress.listed, NOT_FOUND)
    refresh()
    monkeypatch.setattr(federal, "MAX_RETRIES", 2)
    congress.listed, before = ["hr/3", "s/4"], federal._now()

    def tried() -> list[str]:
        congress.requested.clear()
        refresh()
        return [path for path in congress.requested if path.count("/") == 2]
    assert tried() == ["119/s/4", "119/hr/1", "119/hr/2"]
    # hr/3 is listed again, so its miss counts from now. Those that failed again go last.
    assert remote.misses == ["119/hr/3", "119/hr/1", "119/hr/2"] and remote.failed_at > [before]
    assert tried() == ["119/s/4", "119/hr/3", "119/hr/1"]
    monkeypatch.setattr(federal, "RETRY_MINUTES", 0)
    assert tried() == ["119/s/4"]
