"""The federal scrape when Congress.gov withholds a bill or the bill list."""
from __future__ import annotations

import sqlite3

import httpx
import pytest
from click.testing import CliRunner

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
        *(("hr/1/actions", httpx.Response(200, json=body), "no list of actions in the reply")
          for body in [{"error": KEY}, {"actions": None}, {"actions": {}}, {"actions": ""}]),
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


def test_named_ids_are_tidied_and_odd_ones_are_reported(congress) -> None:
    assert collect(bill_ids=["HR/1", " hr/1"]) == (["H.R.1"], "")
    why = "not an id like hr/7024"
    assert collect(bill_ids=["hr1", "xx/1", "hr/1x", "s/3"]) == (
        ["S.3"], f"Couldn't fetch 3 bills: hr1 ({why}), xx/1 ({why}), hr/1x ({why})"
    )


def test_the_limit_applies_to_the_list_and_not_to_named_bills(congress) -> None:
    assert collect(limit=0) == collect(limit=1) == (["H.R.1"], "")
    assert collect(limit=1, bill_ids=["hr/1", "s/3"]) == (["H.R.1", "S.3"], "")


@pytest.fixture
def run(congress, tmp_path, monkeypatch):
    """Run one command on a fresh database, with a stand-in for the upload."""
    db = make_db(tmp_path)
    monkeypatch.setattr(cli, "DEFAULT_DB", db)
    monkeypatch.setattr(db_module, "DEFAULT_DB", db)
    monkeypatch.setattr(supabase_sync, "SUPABASE_KEY", "service")

    def sync(path: str) -> dict[str, int]:
        with sqlite3.connect(path) as conn:
            return dict(conn.execute("SELECT number, 1 FROM bills"))

    monkeypatch.setattr(supabase_sync, "sync", sync)
    # As if the migration for retries isn't applied yet.
    no_table = httpx.MockTransport(lambda _: httpx.Response(404, json={"code": "PGRST205"}))
    monkeypatch.setattr(supabase_sync, "_client", lambda: httpx.Client(
        base_url="https://supabase.test", transport=no_table))
    return lambda *args: CliRunner().invoke(cli.main, args)


SCRAPE = ("scrape", "-j", "us", "--since", "2026-11-01")


def test_the_workflow_saves_the_rest_and_then_fails_with_the_missed_bills(congress, run) -> None:
    congress.broken = {"hr/2": NOT_FOUND}
    # The workflow stops at a failed scrape, before it has saved anything.
    scrape = run(*SCRAPE)
    assert scrape.exit_code == 0 and cli.FEDERAL_MISSES_MIGRATION in scrape.output
    result = run("sync-supabase")
    assert result.exit_code == 3
    assert "H.R.1" in result.output and "S.3" in result.output
    assert "missed 1 federal bills: hr/2 (HTTP 404)" in result.output
    # A later sync, of a state say, doesn't report it again.
    assert run("sync-supabase").exit_code == 0


def test_a_clean_scrape_forgets_what_an_earlier_one_missed(congress, run) -> None:
    congress.broken = {"hr/2": NOT_FOUND}
    run(*SCRAPE)
    congress.broken = {}
    assert (run(*SCRAPE).exit_code, run("sync-supabase").exit_code) == (0, 0)


def test_a_scrape_with_nobody_to_report_for_it_exits_1(congress, run, monkeypatch) -> None:
    congress.broken = {"list@0": ERROR_BODY}
    assert run(*SCRAPE).exit_code == 1
    congress.broken = {"hr/2": NOT_FOUND}
    assert run(*SCRAPE, "--dry-run").exit_code == 1
    monkeypatch.setattr(supabase_sync, "SUPABASE_KEY", "")
    result = run(*SCRAPE)
    assert result.exit_code == 1 and "retry" not in result.output
