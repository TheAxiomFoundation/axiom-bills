"""A session Supabase doesn't hold yet must not take over an older session's bills.

Bill numbers restart with each session. These tests run the real scrapers, the
real mapping and whole syncs against a stand-in database that enforces the
primary keys and the bills key (jurisdiction, session_id, chamber, number).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from textwrap import dedent
from zoneinfo import ZoneInfo

import httpx
import pytest
import yaml
from click.testing import CliRunner

from axiom_bills import cli
from axiom_bills._common import base, supabase_sync
from axiom_bills._common.db import connect, write, write_streaming
from axiom_bills._common.reconcile_llm import verdict_fingerprint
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
WORKFLOW = Path(__file__).parents[3] / ".github/workflows/refresh-federal-bills.yml"


class FakeHttp:
    """Congress.gov with an H.R.1 and an S.1, and Maryland with two bills."""

    def close(self) -> None:
        pass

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
        return {"bills": [{"type": "HR", "number": "1", "updateDate": "2027-01-01"},
                          {"type": "S", "number": "1", "updateDate": "2027-01-01"}]}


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


@pytest.mark.parametrize("other", [
    {"jurisdiction": "us-md"}, {"session_id": "S120"}, {"chamber": "upper"}, {"number": "H.R.2"},
])
def test_each_part_of_the_key_tells_two_bills_apart(other):
    bill = {"jurisdiction": "us", "session_id": "S119", "chamber": "lower", "number": "H.R.1"}
    stored = [{**bill, "id": "stored"}, {**bill, **other, "id": "stored-other"}]
    local = [{**bill, "id": "local"}, {**bill, **other, "id": "local-other"}]

    assert supabase_sync._map_bill_ids(local, stored) == {
        "local": "stored", "local-other": "stored-other"}
    assert supabase_sync._map_bill_ids(local, stored[:1]) == {
        "local": "stored", "local-other": "local-other"}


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
                 verdict_fingerprint(conn, bill_id, {}, encoded)))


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
    (datetime(2027, 1, 3, 11, 59, tzinfo=NEW_YORK), 119, True),
    (datetime(2027, 1, 3, 11, 59, tzinfo=NEW_YORK), 120, False),
    (datetime(2027, 1, 3, 12, 0, tzinfo=NEW_YORK), 119, False),
    (datetime(2027, 1, 3, 12, 0, tzinfo=NEW_YORK), 120, True),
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
    (datetime(2027, 1, 1, 0, 0, tzinfo=NEW_YORK), 119),
    (datetime(2027, 1, 2, 23, 59, tzinfo=NEW_YORK), 119),
    (datetime(2027, 1, 3, 11, 59, tzinfo=NEW_YORK), 119),
    (datetime(2027, 1, 3, 12, 0, tzinfo=NEW_YORK), 120),
])
def test_the_default_congress_changes_at_noon_on_january_3(monkeypatch, now, congress):
    _on(monkeypatch, now)
    assert federal.FederalScraper().congress == congress


@pytest.mark.parametrize("congress, ordinal", [
    (101, "101st"), (111, "111th"), (112, "112th"), (113, "113th"), (118, "118th"),
    (119, "119th"), (120, "120th"), (121, "121st"), (122, "122nd"), (123, "123rd"),
])
def test_a_congress_is_named_by_its_ordinal(monkeypatch, congress, ordinal):
    monkeypatch.setenv("CONGRESS_API_KEY", "test-key")
    scraper = federal.FederalScraper(congress=congress)
    scraper.http = FakeHttp()
    bill = next(scraper.bills_iter())

    assert scraper.session().name == bill.session_name == f"{ordinal} Congress"
    assert bill.source_url == f"https://www.congress.gov/bill/{ordinal}-congress/house-bill/1"


# ----------------------------------------------------------- the refresh cursor

BEFORE, AFTER = "2026-12-30 12:00:00", "2027-01-02 12:00:00"


@pytest.fixture
def refresh(tmp_path, monkeypatch, remote_db):
    """Run `scrape -j us` on January 3 and count the bills it stores. Each of the
    two bills Congress.gov lists was updated on January 1."""
    _on(monkeypatch, datetime(2027, 1, 3, 13, tzinfo=NEW_YORK))
    monkeypatch.setattr(base, "RateLimitedClient", lambda **_: FakeHttp())
    monkeypatch.setattr(supabase_sync, "SUPABASE_KEY", "test-key")

    def run(db: str, *args: str) -> int:
        monkeypatch.setattr(cli, "DEFAULT_DB", db)
        monkeypatch.setattr(cli, "write_streaming", lambda *a, db_path: write_streaming(*a, db_path=db))
        result = CliRunner().invoke(cli.main, ["scrape", "-j", "us", *args])
        assert result.exit_code == 0, result.output
        return int(result.output.split("bills_seen=")[1].split()[0])

    return run


def _store(db: str, congress: int, scraped: str, error: str | None = None) -> None:
    """An earlier scrape of a Congress."""
    _scrape_congress(db, congress)
    with connect(db) as conn:
        conn.execute(
            "UPDATE bills SET last_scraped_at = ? WHERE session_id ="
            " (SELECT id FROM sessions WHERE name = ?)", (scraped, f"{congress}th Congress"))
        # The newest bill counts, so leave an older one next to it.
        conn.execute("UPDATE bills SET last_scraped_at = '2026-11-01 12:00:00' WHERE number = 'S.1'")
        conn.execute("UPDATE scrape_runs SET started_at = ?, finished_at = ?, error = ?"
                     " WHERE rowid = (SELECT max(rowid) FROM scrape_runs)", (scraped, scraped, error))


@pytest.fixture
def workflow(tmp_path, monkeypatch, capsys):
    """Run the refresh workflow's cursor step and the start of its refresh step in
    bash, as GitHub does, and return the arguments it gives `scrape`. In place of
    `uv`, a stub prints what the cursor step's Python printed here."""
    steps = {step.get("name"): step.get("run")
             for step in yaml.safe_load(WORKFLOW.read_text())["jobs"]["refresh"]["steps"]}
    cursor, refresh = steps["Determine federal cursor"], steps["Refresh federal bills"]
    script = re.search(r"<<'PY'.*?\n(.*?)^PY$", cursor, re.DOTALL | re.MULTILINE)[1]
    outputs, arguments, stub = (tmp_path / name for name in ("outputs", "arguments", "uv"))
    stub.write_text(dedent("""\
        #!/usr/bin/env bash
        case "$*" in
          *" python -") printf '%s' "$PRINTED" ;;
          *" scrape "*) printf '%s\\n' "${@:6}" > "$ARGUMENTS"; exit 9 ;;
        esac
    """))
    stub.chmod(0o755)

    def run(**inputs: str) -> list[str]:
        monkeypatch.setenv("REQUESTED_CONGRESS", inputs.get("congress", ""))
        capsys.readouterr()
        exec(script, {})
        env = {
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "CONGRESS_API_KEY": "test-key",
            "FULL_REFRESH": inputs.get("full_refresh", "false"), "REQUESTED_LIMIT": "",
            **{f"REQUESTED_{name}": inputs.get(name.lower(), "") for name in ("SINCE", "BILLS", "CONGRESS")},
            "PRINTED": capsys.readouterr().out, "GITHUB_OUTPUT": str(outputs), "ARGUMENTS": str(arguments),
        }
        outputs.write_text("")
        bash = ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c"]
        subprocess.run([*bash, cursor], env=env, check=True, timeout=30)
        printed = dict(line.split("=", 1) for line in outputs.read_text().splitlines())
        filled = re.sub(r"\$\{\{ steps\.cursor\.outputs\.(\w+) \}\}",
                        lambda output: printed.get(output[1], ""), refresh)
        assert subprocess.run([*bash, filled], env=env, timeout=30).returncode == 9
        return arguments.read_text().splitlines()

    return run


@pytest.mark.parametrize("stored, inputs, congress, fetched", [
    ({}, {}, 120, 2),
    ({119: AFTER}, {}, 120, 2),
    ({120: BEFORE, 119: AFTER}, {}, 120, 2),
    ({119: BEFORE, 120: AFTER}, {}, 120, 0),
    ({119: BEFORE, 120: AFTER}, {"congress": "119"}, 119, 2),
    ({120: BEFORE, 119: AFTER}, {"congress": "119"}, 119, 0),
    # What a person asks for goes before the stored bills.
    ({120: BEFORE}, {"since": "2027-01-02"}, 120, 0),
    ({}, {"since": "2027-01-02", "congress": "118"}, 118, 0),
    ({120: AFTER}, {"since": "2026-12-30"}, 120, 2),
    ({120: AFTER}, {"full_refresh": "true"}, 120, 2),
])
def test_the_refresh_workflow_has_a_cursor_for_each_congress(
    tmp_path, remote_db, refresh, workflow, stored, inputs, congress, fetched
):
    earlier, fresh = _db(tmp_path, "earlier"), _db(tmp_path, "fresh")
    for stored_congress, scraped in stored.items():
        _store(earlier, stored_congress, scraped)
    supabase_sync.sync(earlier)

    assert refresh(fresh, *workflow(**inputs)) == fetched
    with connect(fresh) as conn:
        [[name]] = conn.execute("SELECT name FROM sessions WHERE jurisdiction = 'us'").fetchall()
    assert name == f"{congress}th Congress"


def test_a_refresh_that_begins_before_noon_stays_with_its_congress(
    tmp_path, monkeypatch, remote_db, refresh, workflow
):
    earlier, fresh = _db(tmp_path, "earlier"), _db(tmp_path, "fresh")
    _store(earlier, 119, AFTER)
    supabase_sync.sync(earlier)
    _on(monkeypatch, datetime(2027, 1, 3, 11, 59, tzinfo=NEW_YORK))
    arguments = workflow()
    _on(monkeypatch, datetime(2027, 1, 3, 12, 0, tzinfo=NEW_YORK))

    assert refresh(fresh, *arguments) == 0
    with connect(fresh) as conn:
        [session] = conn.execute("SELECT * FROM sessions WHERE jurisdiction = 'us'").fetchall()
    assert (session["name"], session["is_current"]) == ("119th Congress", 0)


@pytest.mark.parametrize("stored, fetched", [
    ([], 2),
    ([(119, AFTER)], 2),
    ([(120, BEFORE), (119, AFTER)], 2),
    ([(119, BEFORE), (120, AFTER)], 0),
    # After a scrape that failed halfway, the older bills are still unread.
    ([(119, AFTER), (120, "2027-01-03 12:00:00", "ScrapeFailed: HTTP 503")], 2),
])
def test_the_local_cursor_is_kept_to_the_congress(tmp_path, refresh, stored, fetched):
    db = _db(tmp_path, "local")
    for scrape in stored:
        _store(db, *scrape)

    assert refresh(db) == fetched


@pytest.mark.parametrize("month, hour", [(1, 13), (7, 14)])
def test_transition_local_time(monkeypatch, month, hour):
    from unittest.mock import MagicMock
    from axiom_bills._common import db

    conn = MagicMock()
    monkeypatch.setattr(db.sqlite3, "connect", lambda _: conn)
    day = f"2027-{month:02}-03"
    conn.execute.return_value.fetchone.return_value = {"started_at": f"{day} 18:00:00"}
    since = db.last_successful_scrape("us", "120th Congress")
    assert since == datetime(2027, month, 3, hour)
    assert federal._parse_update_date(f"{day}T17:59:59Z") < since
    assert federal._parse_update_date(f"{day}T19:00:00Z") > since


def test_transition_local_query(monkeypatch):
    from unittest.mock import MagicMock
    from axiom_bills._common import db

    conn = MagicMock()
    monkeypatch.setattr(db.sqlite3, "connect", lambda _: conn)
    conn.execute.return_value.fetchone.return_value = None
    assert db.last_successful_scrape("us", "120th Congress") is None
    sql, params = conn.execute.call_args.args
    query = " ".join(sql.split())
    assert params == ("us", "120th Congress")
    assert "finished_at IS NOT NULL AND error IS NULL" in query
    assert "s.jurisdiction = r.jurisdiction AND s.name=?" in query
    assert "b.last_scraped_at BETWEEN r.started_at AND r.finished_at" in query
    assert "ORDER BY started_at DESC" in query
    # Even a failed or unfinished concurrent run could have written the bill.
    assert "NOT EXISTS ( SELECT 1 FROM scrape_runs other" in query
    assert "other.jurisdiction = r.jurisdiction AND other.id <> r.id" in query
    assert "other.started_at <= r.finished_at" in query
    assert "(other.finished_at IS NULL OR other.finished_at >= r.started_at)" in query


@pytest.mark.parametrize("args, expected", [
    ([], 0), (["--since", "2026-12-30"], 2), (["--bill", "hr/1"], 1),
])
def test_transition_cli_cursor(monkeypatch, args, expected):
    from unittest.mock import Mock

    _on(monkeypatch, datetime(2027, 1, 3, 12, tzinfo=NEW_YORK))
    monkeypatch.setattr(base, "RateLimitedClient", lambda **_: FakeHttp())
    lookup = Mock(return_value=datetime(2027, 1, 2))
    monkeypatch.setattr(cli, "last_successful_scrape", lookup)
    result = CliRunner().invoke(cli.main, ["scrape", "-j", "us", "--dry-run", *args])
    assert result.exit_code == 0, result.output
    assert f"Dry run: {expected} bills" in result.output
    if args:
        lookup.assert_not_called()
    else:
        lookup.assert_called_once_with("us", "120th Congress", cli.DEFAULT_DB)


@pytest.mark.parametrize("requested, number, date", [
    ("", 120, AFTER), ("119", 119, BEFORE), ("118", 118, ""),
])
def test_transition_workflow(monkeypatch, capsys, requested, number, date):
    from unittest.mock import MagicMock

    _on(monkeypatch, datetime(2027, 1, 3, 12, tzinfo=NEW_YORK))
    monkeypatch.setattr(base, "RateLimitedClient", lambda **_: FakeHttp())
    monkeypatch.setenv("REQUESTED_CONGRESS", requested)
    monkeypatch.setattr(supabase_sync, "_client", MagicMock())
    assert federal.FederalScraper(congress=number).session().is_current == (number == 120)

    def select(client, table, params):
        if table == "sessions":
            return [{"name": name, "id": name[:3], "jurisdiction": "us"}
                    for name in ("119th Congress", "120th Congress", "118th Congress ")]
        assert table == "bills"
        assert params["jurisdiction"] == "eq.us"
        assert params["session_id"] == f"eq.{number}"
        assert (params["order"], params["limit"]) == ("last_scraped_at.desc", "1")
        return [{"last_scraped_at": date}]

    monkeypatch.setattr(supabase_sync, "_select_all", select)
    steps = {s.get("name"): s.get("run")
             for s in yaml.safe_load(WORKFLOW.read_text())["jobs"]["refresh"]["steps"]}
    cursor = steps["Determine federal cursor"]
    exec(re.search(r"<<'PY'.*?\n(.*?)^PY$", cursor, re.DOTALL | re.MULTILINE)[1], {})
    assert capsys.readouterr().out.splitlines() == [f"since={date}", f"congress={number}"]
    refresh = steps["Refresh federal bills"]
    assert 'congress="${REQUESTED_CONGRESS:-${{ steps.cursor.outputs.congress }}}"' in refresh
    assert 'scrape_args+=(--congress "$congress")' in refresh
    assert 'scrape_args+=(--since "${{ steps.cursor.outputs.since }}")' in refresh
    assert 'axiom-bills scrape "${scrape_args[@]}"' in refresh
