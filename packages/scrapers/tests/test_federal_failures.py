"""The federal scrape when Congress.gov withholds a bill or the bill list."""
from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

import httpx
import pytest
from click.testing import CliRunner, Result

from axiom_bills import cli
from axiom_bills._common import base, supabase_sync
from axiom_bills._common import db as db_module
from axiom_bills._common.base import ScrapeFailed
from axiom_bills.jurisdictions.us_federal.bill import scrape as federal

from .new_york_fakes import make_db

KEY = "SENTINEL-KEY-VALUE"
URL = f"https://api.congress.gov/v3?api_key={KEY}"
ERROR_BODY = httpx.Response(200, json={"error": KEY})
NOT_FOUND = httpx.Response(404, json={"error": "Unknown resource"})
HTTP_503 = httpx.HTTPStatusError(URL, request=httpx.Request("GET", URL), response=httpx.Response(503))


GOOD_BILL = {"bill": {"congress": 119, "type": "HR", "number": "1"}}


def _bill(**body) -> httpx.Response:
    return httpx.Response(200, json={"bill": body})


class FakeCongress:
    """Stands in for the HTTP client. `broken` maps a path to a reply or an error."""

    def __init__(self) -> None:
        self.current = 119
        self.listed = ["hr/1", "hr/2", "s/3"]
        self.broken: dict[str, httpx.Response | Exception] = {}
        self.requested: list[str] = []
        self.updated: dict[str, str] = {}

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
            body = {"bills": [{"type": kind.upper(), "number": number,
                               "updateDate": self.updated.get(f"{kind}/{number}")}
                              for kind, number in ids]}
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


@pytest.fixture
def workflow(congress, tmp_path, monkeypatch):
    """Scrape and then upload from a fresh database, stopping at a failed scrape as
    the refresh workflow does. Returns the scrape, the bills stored locally, and
    the bills uploaded, or None if sync-supabase wasn't reached."""

    def numbers(db: str) -> list[str]:
        with sqlite3.connect(db) as conn:
            return [number for (number,) in conn.execute("SELECT number FROM bills ORDER BY number")]

    def run(*args: str) -> tuple[Result, list[str], list[str] | None]:
        folder = tmp_path / str(len(list(tmp_path.iterdir())))
        folder.mkdir()
        db, uploaded = make_db(folder), []
        monkeypatch.setattr(cli, "DEFAULT_DB", db)
        monkeypatch.setattr(db_module, "DEFAULT_DB", db)
        monkeypatch.setattr(supabase_sync, "sync", lambda path: uploaded.append(numbers(path)) or {})
        scrape = CliRunner().invoke(cli.main, ["scrape", "-j", "us", "--since", "2026-11-01", *args])
        if scrape.exit_code == 0:
            assert CliRunner().invoke(cli.main, ["sync-supabase"]).exit_code == 0
        return scrape, numbers(db), uploaded[0] if uploaded else None

    return run


def collect(**options) -> tuple[list[str], str]:
    numbers, message = [], ""
    try:
        numbers.extend(bill.number for bill in federal.FederalScraper(**options).bills_iter())
    except ScrapeFailed as failure:
        message = str(failure)
    return numbers, message


WRONG_BILL = "the reply is for another bill, or names none"
NO_ACTIONS = "no list of actions in the reply"
FAILURES = [
    # What follows the bill's path, the reply or error, and the reason to print.
    ("", NOT_FOUND, "HTTP 404"),
    ("", HTTP_503, "HTTP 503"),
    ("", httpx.ConnectError(URL), "ConnectError"),
    ("", httpx.Response(403, json=GOOD_BILL), "HTTP 403"),
    ("", httpx.Response(300, json=GOOD_BILL), "HTTP 300"),
    ("", httpx.Response(200, text="<html>"), "a reply that isn't JSON"),
    ("", ERROR_BODY, "no bill in the reply"),
    ("", _bill(), WRONG_BILL),
    ("", _bill(congress=118, type="HR", number="1"), WRONG_BILL),
    ("", _bill(congress=119, type="S", number="1"), WRONG_BILL),
    ("", _bill(congress=119, type="HR", number="9"), WRONG_BILL),
    ("/actions", httpx.Response(404, json={"actions": []}), "its actions: HTTP 404"),
    ("/actions", HTTP_503, "its actions: HTTP 503"),
    ("/actions", ERROR_BODY, NO_ACTIONS),
    *(("/actions", httpx.Response(200, json={"actions": actions}), reason) for actions, reason in [
        (None, NO_ACTIONS), ({}, NO_ACTIONS), ("", NO_ACTIONS),
        ([None], "AttributeError"),
        ([{"text": "Filed", "actionDate": "bad"}], "ValueError"),
    ]),
]


@pytest.mark.parametrize(("listed", "stored"), [
    (["hr/1", "s/3"], []), (["hr/2", "hr/1", "s/3"], ["H.R.2"]),
])
@pytest.mark.parametrize(("part", "reply", "reason"), FAILURES)
def test_a_bill_that_cannot_be_read_ends_the_scrape(
    congress, workflow, part, reply, reason, listed, stored
) -> None:
    congress.listed, congress.broken = listed, {f"hr/1{part}": reply}
    result, local, uploaded = workflow()
    assert result.exit_code == 1
    assert f"Scrape failed: Couldn't read hr/1: {reason}\n" in result.output
    assert KEY not in result.output
    assert (local, uploaded) == (stored, None)
    assert "119/s/3" not in congress.requested

    # Nothing was uploaded, so the next run reads the same range.
    congress.broken = {}
    assert workflow()[2] == sorted(["H.R.1", "S.3", *stored])


def test_a_scrape_without_a_table_for_misses(congress, workflow, monkeypatch) -> None:
    monkeypatch.setattr(supabase_sync, "SUPABASE_KEY", "service")
    no_table = httpx.MockTransport(lambda _: httpx.Response(404, json={"code": "PGRST205"}))
    monkeypatch.setattr(supabase_sync, "_client", lambda: httpx.Client(
        base_url="https://supabase.test", transport=no_table))
    assert workflow()[2] == ["H.R.1", "H.R.2", "S.3"]
    congress.broken = {"hr/2": NOT_FOUND}
    result, _, uploaded = workflow()
    assert (result.exit_code, uploaded) == (1, None)
    assert cli.FEDERAL_MISSES_MIGRATION in result.output

    monkeypatch.setitem(cli.REGISTRY, "us-wy", type("State", (base.BillScraper,), {"scrape": dict}))
    monkeypatch.setattr(cli, "write", lambda _: dict.fromkeys(["bills_seen", "bills_new", "actions_new"]))
    assert CliRunner().invoke(cli.main, ["scrape", "-j", "us-wy"]).exit_code == 0


@pytest.mark.parametrize("offset", [0, 250])
@pytest.mark.parametrize("body", [{"error": KEY}, {"bills": None}, {"bills": {}}, {"bills": ""}])
def test_a_list_reply_without_bills_fails_before_any_bill(congress, offset, body) -> None:
    congress.listed = [f"hr/{n}" for n in range(251)]
    congress.broken = {f"list@{offset}": httpx.Response(200, json=body)}

    assert collect() == ([], "The bill list reply has no list of bills")


@pytest.mark.parametrize(
    ("body", "status", "message"), [
        ({"bills": []}, 403, "Couldn't read the bill list: HTTP 403"),
        ({"bills": [{"type": "HR", "number": "1"}, {"type": "HR"}]}, 200,
         "The bill list has no bill type or number at page 1, position 2"),
        *(({"bills": [entry]}, 200,
           "The bill list has no bill type or number at page 1, position 1")
          for entry in [{"number": "1"}, "hr/1"]),
        ([], 200, "The bill list reply has no list of bills"),
    ],
)
def test_a_bad_list_ends_the_scrape_before_any_bill(congress, body, status, message) -> None:
    congress.broken = {"list@0": httpx.Response(status, json=body)}

    assert collect(since=datetime(2026, 11, 1)) == ([], message)


def test_a_limited_run_reads_no_further_than_its_limit(congress) -> None:
    body = {"bills": [{"type": "HR", "number": "1"}, {"type": "HR"}]}
    congress.broken = {"list@0": httpx.Response(200, json=body)}

    assert collect(limit=1) == (["H.R.1"], "")


def test_named_ids_are_tidied(congress) -> None:
    assert collect(bill_ids=["HR/99999", " hr/99999"]) == (["H.R.99999"], "")


@pytest.mark.parametrize(
    "bill_id", ["hr1", "xx/1", "hr/1x", "hr/0", "hr/01", "hr/100000", "hr/\uff11", ""]
)
def test_an_odd_id_is_quoted_and_not_requested(congress, bill_id) -> None:
    message = f"Couldn't read {bill_id!r}: not an id like hr/7024"
    assert collect(bill_ids=[bill_id]) == ([], message)
    assert congress.requested == []


def test_the_limit_applies_to_the_list_and_not_to_named_bills(congress) -> None:
    assert collect(limit=0) == collect(limit=1) == (["H.R.1"], "")
    assert collect(limit=1, bill_ids=["hr/1", "s/3"]) == (["H.R.1", "S.3"], "")


def test_the_refresh_workflow_stops_at_a_failed_scrape() -> None:
    text = (Path(__file__).parents[3] / ".github/workflows/refresh-federal-bills.yml").read_text()
    refresh = text[text.index("- name: Refresh federal bills") :]
    steps = [refresh.index(step) for step in ["set -euo pipefail", "bills scrape", "sync-supabase\n"]]
    assert steps == sorted(steps)
