"""Whole syncs against real PostgREST on real Postgres.

test_bill_action_identity.py runs the sync against a stand-in for PostgREST. This
file checks what the stand-in assumes, and that these tests can see the bug:

- Two runs of the old sync store every action twice.
- A repeat run of the new sync touches no row: id, ingested_at and xmin stay put.
- An insert takes the defaults for id and ingested_at, and a metadata update keeps
  them. A concurrent insert never replaces the first row or its identity: one
  that loses on the fingerprint changes nothing, and a dated one that loses on
  the event key updates the first row's metadata. Unrelated inserts in the same
  batch still succeed.
- Each chamber's action has its own row under the event key. A corrected chamber
  changes its row in place, unless another sync has stored that action first.
- A sync that stops partway leaves the newest last_scraped_at, where the next
  federal refresh starts, and one that ends moves it.
- A read pages past PostgREST's 1,000-row limit.

These tests need the Postgres URL the row-level security tests use, plus the
PostgREST binary:

    AXIOM_BILLS_TEST_POSTGREST=/path/to/postgrest pytest

Without it they skip, except under CI, where they fail.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import socket
import sqlite3
import subprocess
import time
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime

import httpx
import pytest

from axiom_bills._common import supabase_sync
from axiom_bills._common.models import BillAction
from axiom_bills.jurisdictions.us_md.bill.scrape import parse_bill as parse_maryland

from .test_bill_action_identity import (
    ACTIONS,
    MARYLAND_ROW,
    _bill,
    _ci_run,
    _passed_by,
    _scrape_db,
    _scraped,
)
from .test_supabase_row_level_security import (
    IN_CI,
    MIGRATIONS,
    Database,
    Server,
    replayable,  # noqa: F401 - a fixture
    server,  # noqa: F401 - a fixture
)

POSTGREST = os.environ.get("AXIOM_BILLS_TEST_POSTGREST")
JWT_SECRET = "a-secret-for-these-tests-and-nothing-else"


def _base64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _service_token() -> str:
    signing_input = ".".join(
        _base64url(json.dumps(part).encode())
        for part in ({"alg": "HS256", "typ": "JWT"}, {"role": "service_role"})
    )
    signature = hmac.new(JWT_SECRET.encode(), signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{_base64url(signature)}"


@pytest.fixture(scope="session")
def bills_schema(replayable: Server) -> Database:  # noqa: F811 - a fixture
    database = replayable.create_database()
    for path in sorted(MIGRATIONS.glob("*.sql")):
        database.run_file(path)
    return database


@dataclass(frozen=True)
class LiveRest:
    database: Database
    url: str

    def actions(self) -> list[dict]:
        """Every stored action, with what shows whether a write touched it."""
        return json.loads(self.database.run(
            "select coalesce(jsonb_agg(to_jsonb(row) order by row.id), '[]') from ("
            " select *, xmin::text as stored_by, ctid::text as place from bills.bill_actions"
            ") as row"
        ))


def _columns(row: dict) -> dict:
    """The table's own columns, without the marks any write leaves."""
    return {name: value for name, value in row.items() if name not in ("stored_by", "place")}


@pytest.fixture
def live_rest(
    replayable: Server,  # noqa: F811 - a fixture
    bills_schema: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[LiveRest]:
    if not POSTGREST:
        if IN_CI:
            pytest.fail("CI is set, but AXIOM_BILLS_TEST_POSTGREST isn't, so these checks can't run")
        pytest.skip("AXIOM_BILLS_TEST_POSTGREST is not set")
    database = replayable.create_database(template=bills_schema)
    # Simulate the schema before the cleanup adds the event key.
    database.run("drop index if exists bills.bill_actions_event_key")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    process = subprocess.Popen(
        [POSTGREST],
        env={
            "PGRST_DB_URI": database.url,
            "PGRST_DB_SCHEMAS": "bills",
            "PGRST_DB_ANON_ROLE": "anon",
            "PGRST_DB_MAX_ROWS": "1000",
            "PGRST_DB_POOL": "2",
            "PGRST_JWT_SECRET": JWT_SECRET,
            "PGRST_SERVER_HOST": "127.0.0.1",
            "PGRST_SERVER_PORT": str(port),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    url = f"http://127.0.0.1:{port}"
    token = _service_token()
    try:
        deadline = time.monotonic() + 30
        while True:
            if process.poll() is not None:
                pytest.fail(f"PostgREST exited: {process.stdout.read()}")
            try:
                if httpx.get(url, headers={"Authorization": f"Bearer {token}"}).status_code == 200:
                    break
            except httpx.TransportError:
                pass
            if time.monotonic() > deadline:
                pytest.fail("PostgREST didn't start within 30 seconds")
            time.sleep(0.2)
        monkeypatch.setattr(supabase_sync, "SUPABASE_URL", url)
        monkeypatch.setattr(supabase_sync, "SUPABASE_KEY", token)
        monkeypatch.setattr(supabase_sync, "REST", url)
        yield LiveRest(database, url)
    finally:
        process.terminate()
        process.wait(timeout=10)
        replayable.drop_database(database)


def _old_sync_actions(client: httpx.Client, local: sqlite3.Connection,
                      bill_id_map: dict[str, str]) -> int:
    """Section 4 of sync() as it ran until #109, with its fingerprint."""
    rows = []
    for r in local.execute("""
        SELECT id, bill_id, occurred_at, chamber, action_text,
               normalized_status, source_url, ingested_at
          FROM bill_actions
    """):
        digest = hashlib.sha256()
        digest.update(r["bill_id"].encode())
        digest.update(r["occurred_at"].encode())
        digest.update(r["action_text"].encode())
        rows.append({
            "id": r["id"],
            "bill_id": bill_id_map.get(r["bill_id"], r["bill_id"]),
            "occurred_at": r["occurred_at"],
            "chamber": r["chamber"],
            "action_text": r["action_text"],
            "normalized_status": r["normalized_status"],
            "source_url": r["source_url"],
            "fingerprint": digest.hexdigest(),
            "ingested_at": r["ingested_at"],
        })
    child_id_map = supabase_sync._remote_child_ids(
        client, "bill_actions", rows=rows, select="fingerprint", key_columns=("fingerprint",),
    )
    for row in rows:
        row["id"] = child_id_map[row["id"]]
    return supabase_sync._upsert(client, "bill_actions", rows, on_conflict="bill_id,fingerprint")


def test_the_old_sync_stores_a_copy_per_run_and_the_new_one_adds_none(
    tmp_path, live_rest, monkeypatch
) -> None:
    with monkeypatch.context() as old_code:
        old_code.setattr(supabase_sync, "_sync_actions", _old_sync_actions)
        _ci_run(tmp_path, [_bill(ACTIONS)], "old-first")
        _ci_run(tmp_path, [_bill(ACTIONS)], "old-second")
    copies = live_rest.actions()
    assert len(copies) == 2 * len(ACTIONS)

    counts = _ci_run(tmp_path, [_bill(ACTIONS)], "new")

    assert counts["bill_actions"] == 0
    assert live_rest.actions() == copies


def test_a_repeat_run_touches_no_row(tmp_path, live_rest) -> None:
    first = _ci_run(tmp_path, [_bill(ACTIONS), _bill(ACTIONS, number="HB2")], "first")
    stored = live_rest.actions()
    assert first["bill_actions"] == len(stored) == 2 * len(ACTIONS)

    second = _ci_run(tmp_path, [_bill(ACTIONS), _bill(ACTIONS, number="HB2")], "second")

    assert second["bill_actions"] == 0
    assert live_rest.actions() == stored


def test_a_new_row_takes_the_column_defaults(tmp_path, live_rest) -> None:
    path = _scrape_db(tmp_path, [_bill(ACTIONS)], "first", "us-zz")
    local = sqlite3.connect(path)
    # An old local time, so a sync that copied it would show.
    local.execute("UPDATE bill_actions SET ingested_at = '2001-01-01 00:00:00'")
    local.commit()
    local_ids = {row[0] for row in local.execute("SELECT id FROM bill_actions")}
    local.close()
    supabase_sync.sync(str(path))

    stored = live_rest.actions()

    assert {row["id"].replace("-", "") for row in stored}.isdisjoint(local_ids)
    assert live_rest.database.run(
        "select bool_and(ingested_at > now() - interval '5 minutes') from bills.bill_actions"
    ) == "t"


def test_a_metadata_fix_keeps_the_id_and_first_stored_time(tmp_path, live_rest) -> None:
    _ci_run(tmp_path, [_bill(ACTIONS)], "first")
    before = {row["fingerprint"]: row for row in live_rest.actions()}
    fixed = [ACTIONS[0].model_copy(update={"source_url": "https://example.test/fixed"}), *ACTIONS[1:]]

    counts = _ci_run(tmp_path, [_bill(fixed)], "second")

    after = {row["fingerprint"]: row for row in live_rest.actions()}
    assert counts["bill_actions"] == 1
    assert after.keys() == before.keys()
    changed = [f for f in after if after[f] != before[f]]
    assert len(changed) == 1
    row, original = after[changed[0]], before[changed[0]]
    assert row["source_url"] == "https://example.test/fixed"
    assert row["id"] == original["id"]
    assert row["ingested_at"] == original["ingested_at"]
    assert row["occurred_at"] == original["occurred_at"]


def test_a_concurrent_insert_on_the_same_undated_key_keeps_the_first_row(tmp_path, live_rest) -> None:
    _ci_run(tmp_path, [_bill([])], "parent-bill")
    live_rest.database.run_file(MIGRATIONS / "20261208120000_bill_action_event_key.sql")
    bill_id = live_rest.database.run("select id from bills.bills")
    first, later = [supabase_sync._action_changes([_scraped(
        f"2026-06-0{day}T00:00:00+00:00", undated=True, bill_id=bill_id,
    )], []) for day in (1, 2)]

    with supabase_sync._client() as client:
        supabase_sync._write_action_changes(client, first)
        stored = live_rest.actions()
        supabase_sync._write_action_changes(client, later)

    assert len(stored) == 1
    assert stored[0]["occurred_at"] == "2026-06-01T00:00:00+00:00"
    assert live_rest.actions() == stored


@pytest.mark.parametrize("competing_url", [None, "https://example.test/competing"],
                         ids=["same-metadata", "new-url"])
@pytest.mark.parametrize("first_is_undated", [False, True], ids=["dated-first", "undated-first"])
def test_a_concurrent_insert_on_the_event_key_does_not_drop_the_batch(
    tmp_path, live_rest, monkeypatch, first_is_undated, competing_url,
) -> None:
    """The losing sync ends where it would have run second: the stored row
    keeps its identity, a dated action updates its metadata, and an undated one
    changes no dated row."""
    _ci_run(tmp_path, [_bill([])], "parent-bill")
    live_rest.database.run_file(MIGRATIONS / "20261208120000_bill_action_event_key.sql")
    first = BillAction(
        occurred_at=datetime(2026, 6, 1), action_text="Amended", undated=first_is_undated,
    )
    competing = first.model_copy(update={"undated": not first_is_undated, "source_url": competing_url})
    unrelated = BillAction(occurred_at=datetime(2026, 6, 2), action_text="Reported")
    first_rows = []
    racing = False
    original_client = supabase_sync._client

    def insert_first(request: httpx.Request) -> None:
        nonlocal racing, first_rows
        if racing or request.method != "POST" or request.url.path != "/bill_actions":
            return
        racing = True
        # The competing request has planned both inserts from an empty read.
        payload = {row["action_text"]: row for row in json.loads(request.content)}
        assert payload.keys() == {competing.action_text, unrelated.action_text}
        assert _ci_run(tmp_path, [_bill([first])], "first")["bill_actions"] == 1
        first_rows = live_rest.actions()
        assert len(first_rows) == 1
        assert payload[competing.action_text]["occurred_at"] == first_rows[0]["occurred_at"]
        assert payload[competing.action_text]["fingerprint"] != first_rows[0]["fingerprint"]

    def client_with_race() -> httpx.Client:
        client = original_client()
        client.event_hooks["request"].append(insert_first)
        return client

    monkeypatch.setattr(supabase_sync, "_client", client_with_race)
    both_actions = _bill([competing, unrelated])
    _ci_run(tmp_path, [both_actions], "competing")

    stored = live_rest.actions()
    assert len(stored) == 2
    assert {row["action_text"] for row in stored} == {first.action_text, unrelated.action_text}
    (kept,) = [row for row in stored if row["action_text"] == first.action_text]
    if first_is_undated and competing_url is not None:
        assert _columns(kept) == {**_columns(first_rows[0]), "source_url": competing_url}
    else:
        # Nothing to change, so no write touched the row.
        assert kept == first_rows[0]
    assert _ci_run(tmp_path, [both_actions], "repeat")["bill_actions"] == 0
    assert live_rest.actions() == stored


def test_each_chamber_keeps_its_own_action_under_the_event_key(tmp_path, live_rest) -> None:
    live_rest.database.run_file(MIGRATIONS / "20261208120000_bill_action_event_key.sql")
    assert _ci_run(tmp_path, [_passed_by("House")], "house")["bill_actions"] == 1
    [house] = live_rest.actions()

    assert _ci_run(tmp_path, [_passed_by("House", "Senate")], "both")["bill_actions"] == 1

    stored = live_rest.actions()
    assert house in stored
    assert {row["chamber"] for row in stored} == {"lower", "upper"}
    assert _ci_run(tmp_path, [_passed_by("Senate", "House")], "repeat")["bill_actions"] == 0
    assert live_rest.actions() == stored


def test_a_corrected_chamber_keeps_the_id_and_first_stored_time(tmp_path, live_rest) -> None:
    live_rest.database.run_file(MIGRATIONS / "20261208120000_bill_action_event_key.sql")
    _ci_run(tmp_path, [_passed_by("House")], "house")
    [house] = live_rest.actions()

    assert _ci_run(tmp_path, [_passed_by("Senate")], "senate")["bill_actions"] == 1

    [senate] = live_rest.actions()
    fingerprint = _scraped(house["occurred_at"], chamber="upper")["fingerprint"]
    assert _columns(senate) == {**_columns(house), "chamber": "upper", "fingerprint": fingerprint}
    assert _ci_run(tmp_path, [_passed_by("Senate")], "repeat")["bill_actions"] == 0
    assert live_rest.actions() == [senate]


@pytest.mark.parametrize("undated_winner", [False, True], ids=["fingerprint-key", "event-key"])
def test_a_chamber_correction_that_loses_a_race_leaves_both_rows(
    tmp_path, live_rest, monkeypatch, undated_winner,
) -> None:
    """The winner stores the corrected action between this sync's read and its
    update. Postgres names the first key it breaks: the fingerprint's when the
    winner dated the action too, the event key otherwise."""
    live_rest.database.run_file(MIGRATIONS / "20261208120000_bill_action_event_key.sql")
    _ci_run(tmp_path, [_passed_by("House")], "house")
    [house] = live_rest.actions()
    winner = _scraped(house["occurred_at"], chamber="upper", undated=undated_winner)
    corrections = 0
    original_client = supabase_sync._client

    def insert_first(request: httpx.Request) -> None:
        nonlocal corrections
        if request.method != "PATCH":
            return
        corrections += 1
        assert corrections == 1
        live_rest.database.run(f"""
            insert into bills.bill_actions (bill_id, occurred_at, chamber, action_text, source_url, fingerprint)
            values ('{house["bill_id"]}', '{house["occurred_at"]}', 'upper', 'Passed', null, '{winner["fingerprint"]}')
        """)

    def client_with_race() -> httpx.Client:
        client = original_client()
        client.event_hooks["request"].append(insert_first)
        return client

    monkeypatch.setattr(supabase_sync, "_client", client_with_race)
    counts = _ci_run(tmp_path, [_passed_by("Senate")], "loser")

    assert (corrections, counts["bill_actions"]) == (1, 0)
    stored = live_rest.actions()
    assert house in stored
    assert {row["fingerprint"] for row in stored} == {house["fingerprint"], winner["fingerprint"]}
    assert _ci_run(tmp_path, [_passed_by("Senate")], "repeat")["bill_actions"] == 0
    assert live_rest.actions() == stored


def test_maryland_keeps_one_row_and_its_first_date_when_the_feed_moves(tmp_path, live_rest) -> None:
    row = {**MARYLAND_ROW, "PassedByMGA": True}

    def scrape(stamp: str):
        bill = parse_maryland({**row, "StatusCurrentAsOf": stamp}, "2026", 2026)
        assert bill is not None
        return bill.model_copy(update={"jurisdiction": "us-zz"})

    _ci_run(tmp_path, [scrape("2026-02-04T17:45:08.947")], "first")
    stored = live_rest.actions()

    counts = _ci_run(tmp_path, [scrape("2026-02-05T09:12:44.103")], "second")

    assert counts["bill_actions"] == 0
    assert live_rest.actions() == stored
    assert live_rest.database.run(
        "select occurred_at from bills.bill_actions where action_text = 'Passed by the General Assembly'"
    ) == "2026-02-04 17:45:08.947+00"


def test_a_sync_that_stops_partway_leaves_the_next_refresh_its_starting_point(tmp_path, live_rest) -> None:
    def scraped(bills_seen: list, at: str) -> str:
        path = _scrape_db(tmp_path, bills_seen, at[:10], "us-zz")
        with closing(sqlite3.connect(path)) as local, local:
            local.execute("UPDATE bills SET last_scraped_at = ?", (at,))
        return str(path)

    def starting_point() -> str:
        return live_rest.database.run("set timezone = 'UTC'; select max(last_scraped_at) from bills.bills")

    supabase_sync.sync(scraped([_bill(ACTIONS)], "2026-06-01 09:00:00"))
    assert starting_point() == "2026-06-01 09:00:00+00"
    new_action = BillAction(occurred_at=datetime(2026, 6, 20), action_text="Passed")
    later = scraped([_bill([*ACTIONS, new_action]), _bill(ACTIONS, number="HB2")], "2026-07-01 09:00:00")

    live_rest.database.run(
        "alter table bills.bill_actions add constraint refused check (action_text <> 'Passed') not valid")
    with pytest.raises(RuntimeError, match="refused"):
        supabase_sync.sync(later)
    assert live_rest.database.run("select count(*) from bills.bills") == "2"
    assert starting_point() == "2026-06-01 09:00:00+00"

    live_rest.database.run("alter table bills.bill_actions drop constraint refused")
    supabase_sync.sync(later)
    assert starting_point() == "2026-07-01 09:00:00+00"
    assert live_rest.database.run("select count(distinct last_scraped_at) from bills.bills") == "1"
    assert len(live_rest.actions()) == 2 * len(ACTIONS) + 1


def test_a_read_pages_past_the_row_limit(tmp_path, live_rest) -> None:
    action = BillAction(occurred_at=datetime(2026, 1, 5), action_text="Introduced")
    _ci_run(tmp_path, [_bill([action])], "first")
    # 1,500 old copies. The latest ingest sorts last by fingerprint, so a read
    # that stops at PostgREST's limit never sees it.
    live_rest.database.run("""
        insert into bills.bill_actions (bill_id, occurred_at, action_text, fingerprint, ingested_at)
        select bill_id, occurred_at, action_text, md5(i::text) || md5(i::text),
               timestamptz '2026-06-02' + i * interval '1 minute'
          from bills.bill_actions, generate_series(1, 1500) as i;
        insert into bills.bill_actions (bill_id, occurred_at, action_text, fingerprint, ingested_at)
        select bill_id, occurred_at, action_text, repeat('f', 64), timestamptz '2026-08-13'
          from bills.bill_actions limit 1;
        update bills.bill_actions
           set fingerprint = md5(ingested_at::text) || md5(ingested_at::text),
               ingested_at = timestamptz '2026-06-01'
         where fingerprint like 'a2:%';
    """)
    before = len(live_rest.actions())
    fixed = action.model_copy(update={"source_url": "https://example.test/fixed"})

    counts = _ci_run(tmp_path, [_bill([fixed])], "second")

    assert counts["bill_actions"] == 1
    assert len(live_rest.actions()) == before
    assert live_rest.database.run(
        "select fingerprint from bills.bill_actions where source_url is not null"
    ) == "f" * 64
