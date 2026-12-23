"""The cleanup in supabase/manual/bill_action_cleanup.sql, on real Postgres.

Nothing here touches production. These tests run the cleanup's real driver and
SQL on throwaway databases, as a table owner who isn't a superuser, as on Supabase.

They check that:

- the SQL fingerprint matches db.action_fingerprint, in any session zone;
- the kept rows match a model worked out without SQL: one row per action, the
  first copy's id, the earliest stored time, the latest copy's status and URL, and
  one row per Maryland text for the feed's snapshot times, found from the rows
  themselves;
- no batch size changes any kept row, however the heap mixes up the ingest times;
- actions that differ only in chamber, no chamber included, are different ones;
- a Maryland row folds only where the stored rows show a feed's snapshot: at a
  time with seconds or fractions at which a Maryland bill holds its passage, that
  passage and a bill's one other text. Anything else keeps its exact time, however
  many bills share it, and so does an event stored under its valid a2 fingerprint;
- a stop anywhere loses nothing, a batch out of order fails, a batch waits
  for any step that changes the state before it checks its place, and swap
  refuses batches that leave a gap or overlap anywhere;
- each step that changes the state locks it before it touches either table, and
  prepare starts from empty working tables, as abort leaves them;
- the kept rows are the same in any session zone, historical offsets with
  seconds included;
- the driver reads each kind of reply the real Management API gives;
- bills.bill_actions refuses inserts, updates, deletes and truncates from
  prepare until finish or abort, and the new table from the end of build, while
  API roles read the same actions as before and can't reach the cleanup's
  schemas;
- after the swap, the table's columns, constraints, indexes, policies and grants
  match what it held before prepare, plus the event key;
- the new table takes over the old one's column grants, comments, options and
  policies, and prepare refuses at once what it doesn't carry over, such as a
  trigger, a publication or a column the copy doesn't write;
- a read that a row-level security policy would filter fails;
- swap compares columns by position among live ones, past a dropped column;
- swap refuses a new table or an old table that doesn't match, naming the problem,
  including a grant that changes while it checks;
- swap-back and abort return the original table, row for row, once its unique
  index is back;
- swap-back, abort and finish take the id prepare returned, so none of them,
  run again, can undo or end a later cleanup;
- abort and finish, which also lock bills.bills, give up behind a long read and
  change nothing, and a later try lifts the write block;
- a sync through real PostgREST after the swap adds nothing, and one after an
  abort stores new actions again once the fingerprint key is back.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import queue
import re
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import ClassVar

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from axiom_bills._common import supabase_sync
from axiom_bills._common.db import action_fingerprint, action_instant, event_fingerprint
from axiom_bills._common.models import Bill, Chamber, NormalizedStatus
from axiom_bills.jurisdictions.us_md.bill.scrape import parse_bill as parse_maryland

from .test_bill_action_identity import (
    ACTIONS,
    MARYLAND_ROW,
    _bill,
    _ci_run,
    free_text,
    moments,
    rest,  # noqa: F401 - a fixture
)
from .test_bill_action_postgrest import (
    _old_sync_actions,
    bills_schema,  # noqa: F401 - a fixture
    live_rest,  # noqa: F401 - a fixture
)
from .test_supabase_row_level_security import (
    MIGRATIONS,
    PSQL_FLAGS,
    Database,
    PsqlError,
    Server,
    replayable,  # noqa: F401 - a fixture
    server,  # noqa: F401 - a fixture
)

DRIVER_PATH = Path(__file__).resolve().parents[3] / "supabase" / "manual" / "bill_action_cleanup.py"
MIGRATION = next(MIGRATIONS.glob("*_bill_action_event_key.sql"))
OWNER = "bill_action_cleanup_test_owner"
UTC = timezone.utc
UTC_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

MARYLAND = "00000000-0000-4000-8000-0000000000aa"
MARYLAND_B = "00000000-0000-4000-8000-0000000000ab"
MARYLAND_C = "00000000-0000-4000-8000-0000000000ac"
MARYLAND_BILLS = (MARYLAND, MARYLAND_B, MARYLAND_C)
OTHER = "00000000-0000-4000-8000-0000000000bb"
SESSION = "00000000-0000-4000-8000-0000000000cc"


def _load_driver():
    spec = importlib.util.spec_from_file_location("bill_action_cleanup_driver", DRIVER_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


driver = _load_driver()


class OwnerPsql(driver.Psql):
    """The driver's own connection, as a table owner without superuser rights."""

    def run(self, sql: str) -> str:
        return super().run(f"set role {OWNER};\n{sql}")


@dataclass(frozen=True)
class Cleanup:
    """A database holding the old table, and the cleanup's driver pointed at it."""

    database: Database
    connection: driver.Psql

    def step(self, step: str, **options):
        if step in driver.STEPS_BY_ID:
            options.setdefault("cleanup", self.step("status")["cleanup"])
        return driver.run_step(self.connection, step, say=lambda _: None, **options)

    def call(self, step: str) -> str:
        """The SQL call the driver makes for a step that changes the state."""
        name = {"build": "build_next", "swap-back": "swap_back"}.get(step, step)
        cleanup = f"'{self.step('status')['cleanup']}'" if step in driver.STEPS_BY_ID else ""
        return f"bill_action_cleanup.{name}({cleanup})"

    def through_build(self, **options) -> None:
        self.step("install")
        self.step("prepare")
        self.step("copy", **options)
        self.step("build")

    def through_verify(self, **options) -> None:
        self.through_build(**options)
        self.step("verify", **options)

    def actions(self) -> list[dict]:
        return json.loads(self.database.run(
            "select coalesce(jsonb_agg(to_jsonb(row) order by row.bill_id, row.occurred_at, row.action_text), '[]')"
            " from bills.bill_actions as row"
        ))


@pytest.fixture(scope="session")
def owner_role(replayable: Server) -> Iterator[str]:  # noqa: F811 - a fixture
    if replayable.admin.run(f"select count(*) from pg_roles where rolname = '{OWNER}'") == "0":
        replayable.admin.run(f"create role {OWNER} nologin")
    _pad_rows_for(replayable)
    yield OWNER
    # The databases that gave the role anything went when their tests ended.
    replayable.admin.run(f"drop role if exists {OWNER}")


def _owned_by_a_plain_role(database: Database) -> Cleanup:
    """On Supabase, the postgres role owns these and isn't a superuser."""
    database.run(f"""
        grant create on database {database.name} to {OWNER};
        alter schema bills owner to {OWNER};
        alter table bills.bill_actions owner to {OWNER};
        alter table bills.bills owner to {OWNER};
    """)
    return Cleanup(database, OwnerPsql(database.url))


def _old_table_in(database: Database) -> Cleanup:
    """Create the schema expected by prepare, before the event key is added."""
    database.run(f"""
        drop index if exists bills.bill_actions_event_key;
        insert into bills.jurisdictions (code, name, level, source_url) values
          ('us-md', 'Maryland', 'state', 'https://example.test/'),
          ('zz', 'Test state', 'state', 'https://example.test/')
          on conflict do nothing;
        insert into bills.sessions (id, jurisdiction, name) values ('{SESSION}', 'zz', 'Test session');
        insert into bills.bills (id, jurisdiction, session_id, chamber, number, source_url, title) values
          ('{MARYLAND}', 'us-md', '{SESSION}', 'lower', 'HB 1', 'https://example.test/hb1', 'Maryland bill'),
          ('{MARYLAND_B}', 'us-md', '{SESSION}', 'lower', 'HB 3', 'https://example.test/hb3', 'Maryland bill'),
          ('{MARYLAND_C}', 'us-md', '{SESSION}', 'upper', 'SB 1', 'https://example.test/sb1', 'Maryland bill'),
          ('{OTHER}', 'zz', '{SESSION}', 'lower', 'HB 2', 'https://example.test/hb2', 'Other bill');
    """)
    return _owned_by_a_plain_role(database)


@contextmanager
def _fresh_old_table(server_: Server, template: Database) -> Iterator[Cleanup]:
    database = server_.create_database(template=template)
    try:
        yield _old_table_in(database)
    finally:
        server_.drop_database(database)


@pytest.fixture
def old_table(
    replayable: Server,  # noqa: F811 - a fixture
    bills_schema: Database,  # noqa: F811 - a fixture
    owner_role: str,
) -> Iterator[Cleanup]:
    with _fresh_old_table(replayable, bills_schema) as cleanup:
        yield cleanup


def _sql_text(value: str | None) -> str:
    if value is None:
        return "null"
    return "'" + value.replace("'", "''") + "'"


@dataclass(frozen=True)
class Copy:
    """One stored row, in the order the old syncs stored them."""

    bill: str
    occurred: datetime
    text: str
    hours_in: int = 0
    chamber: str | None = None
    status: str | None = None
    url: str | None = None
    fingerprint: str | None = None


FIRST_REFRESH = datetime(2026, 6, 2, tzinfo=UTC)
# A long URL fills the page, so a few rows span several heap pages and batches.
PADDING = "x" * 1500


def _pad_rows_for(server_: Server) -> None:
    """Fit as many rows on a page, whatever page size Postgres was built with."""
    global PADDING
    PADDING = "x" * (1500 * int(server_.admin.run("show block_size")) // 8192)


METADATA = ("chamber", "normalized_status", "source_url")


def _store(database: Database, copies: list[Copy], first_place: int = 0) -> list[str]:
    """Insert in order, using a bare hash by default. Return the row IDs.

    The default hash names a row's place among all the rows stored, so a later
    call passes how many earlier calls stored.
    """
    if not copies:
        return []
    rows = ",\n".join(
        "(" + ", ".join([
            _sql_text(copy.bill) + "::uuid",
            _sql_text(copy.occurred.isoformat()) + "::timestamptz",
            f"{_sql_text(copy.chamber)}::bills.chamber",
            _sql_text(copy.text),
            f"{_sql_text(copy.status)}::bills.normalized_status",
            _sql_text(f"{copy.url}{PADDING}" if copy.url else None),
            _sql_text(copy.fingerprint) if copy.fingerprint is not None else f"md5('{place}') || md5('{place}')",
            _sql_text((FIRST_REFRESH + timedelta(hours=copy.hours_in)).isoformat()) + "::timestamptz",
        ]) + ")"
        for place, copy in enumerate(copies, first_place)
    )
    # returning gives back the insert's order. The heap needn't follow it: a
    # later, smaller row can fill room left on an earlier page. _places reads
    # where each row landed.
    out = database.run(f"""
        insert into bills.bill_actions
          (bill_id, occurred_at, chamber, action_text, normalized_status, source_url, fingerprint, ingested_at)
        values {rows}
        returning id
    """)
    return out.split()


def _heap_pages(database: Database) -> int:
    return int(database.run(
        "select pg_relation_size('bills.bill_actions') / current_setting('block_size')::bigint"))


def _places(database: Database, ids: list[str]) -> list[tuple[int, int]]:
    """Each stored row's heap page and item, in the order of ids."""
    where = {}
    for line in database.run("select id || ' ' || ctid::text from bills.bill_actions").splitlines():
        row_id, place = line.split(" ", 1)
        page, item = place.strip("()").split(",")
        where[row_id] = (int(page), int(item))
    return [where[row_id] for row_id in ids]


def _feed(moment: datetime, text: str, *, bills=MARYLAND_BILLS, **columns) -> list[Copy]:
    """One Maryland refresh: every bill's snapshot at the feed's one time."""
    return [Copy(bill, moment, text, **columns) for bill in bills]


def _dated(moment: datetime, text: str, chamber: str | None = None) -> str:
    """The fingerprint sync gives an action its parser dated."""
    return action_fingerprint(moment, text, chamber)


def _undated(text: str) -> str:
    """The fingerprint sync gives an action with no date of its own."""
    return action_fingerprint(UTC_EPOCH, text, None, undated=True)


PASSED = "Passed by the General Assembly"


def _snapshots(copies: list[Copy]) -> set[tuple]:
    """The Maryland events, as (bill, moment, text), that the rows show are snapshots.

    Only the feed's own time ever dated a passage, so a passage marks its time,
    unless that time is a whole minute or a stored row holds the passage under a
    valid a2 fingerprint, which says its parser dated it. The feed gives a bill
    one other text at most at its time.
    """
    events: dict[tuple, bool] = {}
    for copy in copies:
        moment = action_instant(copy.occurred)
        if copy.bill in MARYLAND_BILLS and moment != moment.replace(second=0, microsecond=0):
            dated = copy.fingerprint == _dated(moment, copy.text, copy.chamber)
            events[copy.bill, moment, copy.text] = events.get((copy.bill, moment, copy.text), False) or dated
    feed_times = {moment for (_, moment, text), dated in events.items() if text == PASSED and not dated}
    others = Counter((bill, moment) for bill, moment, text in events if text != PASSED)
    return {(bill, moment, text) for (bill, moment, text), dated in events.items()
            if moment in feed_times and not dated and (text == PASSED or others[bill, moment] == 1)}


def _model(copies: list[Copy], ids: list[str], places: list[tuple[int, int]]) -> list[dict]:
    """What the kept rows should hold, worked out without any SQL.

    "places" gives each copy's heap page and item. An action is one moment and
    text in one chamber. It keeps the id of its first copy in the heap, and the
    metadata of its latest: the latest ingest, then the later heap place.

    A stored u1 row goes by its text unless another copy shares its exact time
    and text, in whatever chamber. Maryland snapshots fold into a stored u1 row
    of their text and keep its metadata; otherwise they take the metadata of
    their action at its latest time, in the chamber first stored last, and that
    action's id. Either way the row takes the earliest date.
    """
    exact = Counter((copy.bill, action_instant(copy.occurred), copy.text) for copy in copies)
    events: dict[tuple, dict] = {}
    for copy, row_id, (page, item) in zip(copies, ids, places, strict=True):
        moment = action_instant(copy.occurred)
        stored_undated = (copy.fingerprint == _undated(copy.text)
                          and exact[copy.bill, moment, copy.text] == 1)
        key = ((copy.bill, None, copy.text, None) if stored_undated
               else (copy.bill, moment, copy.text, copy.chamber))
        stored = FIRST_REFRESH + timedelta(hours=copy.hours_in)
        rank = (stored, page, item)
        known = events.get(key)
        metadata = {
            "chamber": copy.chamber,
            "normalized_status": copy.status,
            "source_url": f"{copy.url}{PADDING}" if copy.url else None,
        } if known is None or rank > known["rank"] else {c: known[c] for c in METADATA}
        first = known is None or (page, item) < known["first"]
        events[key] = {
            "id": row_id if first else known["id"],
            "first": (page, item) if first else known["first"],
            "occurred_at": moment,
            "ingested_at": min(stored, known["ingested_at"]) if known else stored,
            "rank": max(rank, known["rank"]) if known else rank,
            **metadata,
        }

    snapshots = _snapshots(copies)
    kept: dict[tuple, dict] = {
        (bill, text): {**event, "bill_id": bill, "action_text": text, "fingerprint": _undated(text)}
        for (bill, moment, text, _), event in events.items() if moment is None
    }

    def build_order(item: tuple) -> tuple:
        """Latest time first, then the chamber stored last, then the enum's order."""
        (_, moment, _, chamber), event = item
        order = [None, *(c.value for c in reversed(Chamber))].index(chamber)
        return moment, event["ingested_at"], order

    dated = sorted((item for item in events.items() if item[0][1] is not None), key=build_order, reverse=True)
    for (bill, moment, text, chamber), event in dated:
        undated = (bill, moment, text) in snapshots
        key = (bill, text) if undated else (bill, moment, text, chamber)
        known = kept.get(key)
        kept[key] = {
            "id": (known or event)["id"],
            "bill_id": bill,
            "action_text": text,
            "occurred_at": min(moment, known["occurred_at"]) if known else moment,
            "ingested_at": min(event["ingested_at"], known["ingested_at"]) if known else event["ingested_at"],
            **{c: (known or event)[c] for c in METADATA},
            "fingerprint": _undated(text) if undated else _dated(moment, text, chamber),
        }
    return sorted(
        ({k: row[k] for k in ("id", "bill_id", "action_text", "occurred_at", "ingested_at", *METADATA,
                              "fingerprint")} for row in kept.values()),
        key=_reading_order,
    )


def _reading_order(row: dict) -> tuple:
    return row["bill_id"], row["occurred_at"], row["action_text"], row["chamber"] or ""


def _parsed(rows: list[dict]) -> list[dict]:
    out = []
    for row in rows:
        out.append({
            **{k: row[k] for k in ("id", "bill_id", "action_text", "chamber", "normalized_status",
                                   "source_url", "fingerprint")},
            "occurred_at": datetime.fromisoformat(row["occurred_at"]).astimezone(UTC),
            "ingested_at": datetime.fromisoformat(row["ingested_at"]).astimezone(UTC),
        })
    return sorted(out, key=_reading_order)


def _assert_matches_the_model(
    cleanup: Cleanup, copies: list[Copy], ids: list[str], places: list[tuple[int, int]],
) -> None:
    assert _parsed(cleanup.actions()) == _model(copies, ids, places)


def _catalog(database: Database) -> dict:
    """The table as the API sees it, read independently of the cleanup's checks."""
    return json.loads(database.run("""
        select jsonb_build_object(
          'columns', (select jsonb_agg(jsonb_build_array(a.attname, format_type(a.atttypid, a.atttypmod),
                                                         a.attnotnull, pg_get_expr(d.adbin, d.adrelid))
                                       order by a.attnum)
                        from pg_attribute a
                        left join pg_attrdef d on d.adrelid = a.attrelid and d.adnum = a.attnum
                       where a.attrelid = 'bills.bill_actions'::regclass and a.attnum > 0 and not a.attisdropped),
          'constraints', (select jsonb_object_agg(conname, pg_get_constraintdef(oid))
                            from pg_constraint where conrelid = 'bills.bill_actions'::regclass),
          'indexes', (select jsonb_object_agg(c.relname, pg_get_indexdef(i.indexrelid))
                        from pg_index i join pg_class c on c.oid = i.indexrelid
                       where i.indrelid = 'bills.bill_actions'::regclass),
          'policies', (select jsonb_agg(to_jsonb(p) order by p.policyname) from pg_policies p
                        where p.schemaname = 'bills' and p.tablename = 'bill_actions'),
          'acl', (select jsonb_agg(item::text order by item::text)
                    from pg_class c, unnest(c.relacl) as item where c.oid = 'bills.bill_actions'::regclass),
          'column_acl', (select jsonb_object_agg(attname, attacl::text) from pg_attribute
                          where attrelid = 'bills.bill_actions'::regclass and attacl is not null),
          'comments', (select jsonb_agg(jsonb_build_array(a.attname, d.description) order by d.objsubid)
                         from pg_description d
                         left join pg_attribute a on a.attrelid = d.objoid and a.attnum = d.objsubid
                        where d.objoid = 'bills.bill_actions'::regclass),
          'security', (select jsonb_build_array(relrowsecurity, relforcerowsecurity, reloptions, relowner::regrole,
                                                relreplident)
                         from pg_class where oid = 'bills.bill_actions'::regclass),
          'triggers', (select coalesce(jsonb_agg(tgname order by tgname), '[]') from pg_trigger
                        where tgrelid = 'bills.bill_actions'::regclass and not tgisinternal)
        )
    """))


# --- The fingerprint in two languages ----------------------------------------


@settings(max_examples=50, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    actions=st.lists(st.tuples(moments, free_text, st.sampled_from([None, *Chamber]), st.booleans()),
                     min_size=1, max_size=20),
    zone=st.sampled_from(["UTC", "America/New_York", "Asia/Kolkata"]),
)
def test_the_sql_fingerprint_matches_the_python_one(fingerprint_database, actions, zone) -> None:
    payload = json.dumps([
        {"at": action_instant(moment).isoformat(), "text": text, "chamber": chamber and chamber.value,
         "undated": undated}
        for moment, text, chamber, undated in actions
    ])
    out = fingerprint_database.run(f"""
        set timezone = '{zone}';
        select jsonb_agg(
          bill_action_cleanup.action_fingerprint(
            (item->>'at')::timestamptz, item->>'text', (item->>'chamber')::bills.chamber,
            (item->>'undated')::boolean)
          order by place)
          from jsonb_array_elements($payload$ {payload} $payload$::jsonb) with ordinality as x(item, place)
    """)

    assert json.loads(out) == [
        action_fingerprint(moment, text, chamber, undated=undated)
        for moment, text, chamber, undated in actions
    ]


@pytest.mark.parametrize(
    "moment",
    [
        datetime(1, 1, 1, tzinfo=UTC),
        # What a two-digit year in a feed would parse to.
        datetime(26, 1, 14, tzinfo=UTC),
        datetime(9999, 12, 31, 23, 59, 59, 999999, tzinfo=UTC),
    ],
)
def test_the_two_fingerprints_agree_at_the_edges_of_the_calendar(fingerprint_database, moment) -> None:
    out = fingerprint_database.run(
        f"select bill_action_cleanup.action_fingerprint('{moment.isoformat()}'::timestamptz, 'Text', 'upper', false)"
    )

    assert out == action_fingerprint(moment, "Text", Chamber.UPPER)


@pytest.fixture(scope="module")
def fingerprint_database(
    replayable: Server,  # noqa: F811 - a fixture
    bills_schema: Database,  # noqa: F811 - a fixture
) -> Iterator[Database]:
    database = replayable.create_database(template=bills_schema)
    database.run(driver.SQL_FILE.read_text(encoding="utf-8"))
    yield database
    replayable.drop_database(database)


# --- What the cleanup keeps ----------------------------------------------------

# A small pool, so copies of one action come up often, and Maryland bills
# often share a feed time.
DAYS = [datetime(2026, 1, day, tzinfo=UTC) for day in (5, 6)]


@pytest.mark.parametrize(
    ("zone", "day"),
    [
        # -0:44:30 until 1972.
        ("Africa/Monrovia", datetime(1971, 6, 1, tzinfo=UTC)),
        # Local mean time, -4:56:02, at a synthetic year-26 date.
        ("America/New_York", datetime(26, 1, 14, tzinfo=UTC)),
    ],
)
def test_a_session_zone_with_a_seconds_offset_changes_nothing(old_table, monkeypatch, zone, day) -> None:
    """A snapshot time has seconds or fractions in UTC. In these zones a whole
    UTC minute shows seconds in local time, and must still keep its date."""
    copies = [
        *_feed(day + timedelta(hours=12), PASSED),
        *_feed(day + timedelta(hours=13), PASSED),
        *_feed(day + timedelta(hours=14, seconds=7), PASSED),
    ]
    ids = _store(old_table.database, copies)
    places = _places(old_table.database, ids)
    monkeypatch.setenv("PGTZ", zone)
    assert old_table.database.run("show timezone") == zone

    old_table.through_verify()
    old_table.step("swap")

    _assert_matches_the_model(old_table, copies, ids, places)
    assert len(old_table.actions()) == 9


HEARING = [datetime(2026, 1, 20, 13, tzinfo=UTC)]
STAMPS = [
    datetime(2026, 6, 2, 11, 25, 6, 100000, tzinfo=UTC),
    datetime(2026, 6, 3, 8, 1, 44, 947000, tzinfo=UTC),
    datetime(2026, 8, 13, 10, 15, 9, 30000, tzinfo=UTC),
    datetime(2026, 7, 1, 2, 3, 4, tzinfo=UTC),
    datetime(2026, 6, 4, 10, 15, tzinfo=UTC),
]
pool_moments = st.sampled_from(DAYS + HEARING + STAMPS)
pool_texts = st.sampled_from(["Introduced", PASSED, "Signed"]) | free_text
# FEED draws a whole Maryland refresh: every Maryland bill at one time.
FEED = "feed"


def _elsewhere(moment: datetime, text: str) -> str:
    """The a1 fingerprint of a time five hours before the row's own: how a
    database session outside UTC would have stored a zone-less time (#135)."""
    return event_fingerprint(moment - timedelta(hours=5), text)


def _arriving(rows: list[tuple]) -> list[Copy]:
    """Copies in the order they arrive, so later copies have later ingest times.

    A copy keeps a current fingerprint only if no earlier copy on its bill
    holds it, as the old table's unique key requires; otherwise a bare hash.
    """
    copies, held = [], set()
    for place, (bill, moment, text, chamber, status, url, scheme) in enumerate(rows):
        for each in MARYLAND_BILLS if bill == FEED else (bill,):
            fingerprint = {
                "bare": None,
                "a1": event_fingerprint(moment, text),
                "a2": _dated(moment, text, chamber),
                "u1": _undated(text),
                "elsewhere": _elsewhere(moment, text),
                "a2 of no chamber": _dated(moment, text),
            }[scheme]
            if (each, fingerprint) in held:
                fingerprint = None
            if fingerprint is not None:
                held.add((each, fingerprint))
            copies.append(Copy(each, moment, text, hours_in=place // 4, chamber=chamber, status=status,
                               url=url, fingerprint=fingerprint))
    return copies


copies_of_actions = st.lists(
    st.tuples(
        st.sampled_from([*MARYLAND_BILLS, OTHER, FEED, FEED]),
        pool_moments,
        st.sampled_from([PASSED, "Signed"]) | pool_texts,
        st.sampled_from([None, "lower", "upper"]),
        st.sampled_from([None, "introduced", "signed"]),
        st.sampled_from([None, "https://example.test/a", "https://example.test/b"]),
        st.sampled_from(["bare", "bare", "a1", "a2", "u1", "elsewhere", "a2 of no chamber"]),
    ),
    max_size=40,
).map(_arriving)

# Snapshots of one action at three times fold into one undated row, and so does
# the status each feed gave two of the bills. A time at which no Maryland bill
# holds its passage, and a whole minute, keep their exact identities.
# The latest snapshot time, STAMPS[2], isn't the latest ingest, so its
# metadata shows which one the fold follows.
FOLDS = [
    *_feed(STAMPS[1], PASSED, hours_in=2, url="https://example.test/a"),
    Copy(MARYLAND, DAYS[0], PASSED, hours_in=0, chamber="lower"),
    *_feed(STAMPS[0], PASSED, hours_in=1, status="signed"),
    *_feed(STAMPS[2], PASSED, hours_in=0, url="https://example.test/b"),
    *_feed(STAMPS[0], "Returned Passed", bills=MARYLAND_BILLS[1:], hours_in=1),
    *_feed(STAMPS[1], "Returned Passed", bills=MARYLAND_BILLS[1:], hours_in=2, status="passed_both"),
    *_feed(STAMPS[3], "Signed", hours_in=2),
    Copy(OTHER, STAMPS[3], PASSED, hours_in=3),
    *_feed(STAMPS[4], PASSED, hours_in=3),
]

# At a feed's time each bill's passage folds, while a bill's other text stays if
# nothing shows it is the status: MARYLAND holds a parser-dated a2 event at the
# first, and MARYLAND_B two texts at both.
MIXED = [
    *_feed(STAMPS[0], PASSED),
    Copy(MARYLAND, STAMPS[0], "Amended", fingerprint=_dated(STAMPS[0], "Amended")),
    *[Copy(MARYLAND_B, STAMPS[run], text, hours_in=run) for run in range(2) for text in ("Amended", "Signed")],
    *_feed(STAMPS[1], PASSED, hours_in=1),
]

# A passage under its valid a2 fingerprint shows no feed's time, so the status
# beside it stays, at both times. Its legacy copy at the first goes by that row.
DATED_PASSAGES = [
    *[Copy(MARYLAND, STAMPS[run], PASSED, hours_in=run, fingerprint=_dated(STAMPS[run], PASSED)) for run in range(2)],
    Copy(MARYLAND, STAMPS[0], PASSED, hours_in=2),
    *[Copy(MARYLAND_B, STAMPS[run], "Signed", hours_in=run) for run in range(2)],
]

# A stored u1 row absorbs the snapshots of its text and keeps its metadata,
# while a u1 row that shares its exact time and text with another copy goes
# by that time.
ABSORBS = [
    *_feed(STAMPS[0], PASSED, hours_in=0, url="https://example.test/a"),
    Copy(MARYLAND, DAYS[1], PASSED, hours_in=1, chamber="upper", fingerprint=_undated(PASSED)),
    *_feed(STAMPS[2], PASSED, hours_in=2, url="https://example.test/b"),
    Copy(OTHER, DAYS[0], "Signed", hours_in=2, status="signed", fingerprint=_undated("Signed")),
    Copy(OTHER, DAYS[0], "Signed", hours_in=3),
]

# A u1 row and a legacy copy of the same exact time, text and chamber merge into
# one dated row, and then that row folds, because the text is its passage and no
# row holds its valid a2 fingerprint.
COINCIDES = [
    Copy(MARYLAND, STAMPS[0], PASSED, hours_in=0, status="signed", fingerprint=_undated(PASSED)),
    *_feed(STAMPS[0], PASSED, hours_in=1, url="https://example.test/a"),
]

# Both chambers act in the same words at one moment, stored in every order, with
# a copy that has no chamber and an undated row there too: each stays apart. At a
# snapshot time the chambers of one text still fold into its one undated row.
CHAMBERS = [
    *[Copy(OTHER, DAYS[0], "Passed", hours_in=run, chamber=chamber, url=f"https://example.test/{run}/{chamber}")
      for run in range(2) for chamber in ("upper", None, "lower")],
    Copy(OTHER, DAYS[1], "Passed", hours_in=1, chamber="upper"),
    Copy(OTHER, DAYS[1], "Passed", hours_in=2, chamber="lower", fingerprint=_undated("Passed")),
    *[Copy(MARYLAND, stamp, PASSED, hours_in=run, chamber=chamber, url=f"https://example.test/{chamber}")
      for run, (stamp, chamber) in enumerate([(STAMPS[0], "upper"), (STAMPS[1], "lower"), (STAMPS[1], None),
                                              (STAMPS[1], "upper")])],
    *[Copy(bill, stamp, PASSED, hours_in=5) for stamp in STAMPS[:2] for bill in MARYLAND_BILLS[1:]],
]


# A fingerprint that names another time or chamber than its row's own says
# nothing about the row: a passage there still folds, and a row that stays takes
# the fingerprint of its own time and chamber.
ELSEWHERE = [
    *[Copy(bill, STAMPS[0], PASSED, fingerprint=fingerprint) for bill, fingerprint in zip(MARYLAND_BILLS, (
        _elsewhere(STAMPS[0], PASSED), _dated(STAMPS[2], PASSED), _dated(STAMPS[0], PASSED, "upper")))],
    *_feed(STAMPS[1], PASSED, hours_in=1),
    Copy(OTHER, STAMPS[0], "Signed", fingerprint=_elsewhere(STAMPS[0], "Signed")),
]


@settings(max_examples=20, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(copies=copies_of_actions, pages=st.sampled_from([1, 2, 3, 1000]))
@example(copies=ELSEWHERE, pages=1000)
@example(copies=CHAMBERS, pages=1)
@example(copies=CHAMBERS, pages=1000)
@example(copies=FOLDS, pages=1)
@example(copies=FOLDS, pages=1000)
@example(copies=ABSORBS, pages=1)
@example(copies=ABSORBS, pages=1000)
@example(copies=MIXED, pages=1)
@example(copies=MIXED, pages=1000)
@example(copies=DATED_PASSAGES, pages=1)
@example(copies=DATED_PASSAGES, pages=1000)
@example(copies=COINCIDES, pages=1)
@example(copies=COINCIDES, pages=1000)
def test_the_kept_rows_match_the_model(
    replayable,  # noqa: F811 - a fixture
    bills_schema,  # noqa: F811 - a fixture
    owner_role,
    copies,
    pages,
) -> None:
    with _fresh_old_table(replayable, bills_schema) as cleanup:
        ids = _store(cleanup.database, copies)
        places = _places(cleanup.database, ids)

        cleanup.through_verify(pages=pages)
        status = cleanup.step("status")
        problems = cleanup.step("problems")
        cleanup.step("swap")

        _assert_matches_the_model(cleanup, copies, ids, places)
        assert problems == []
        assert status["rows_read"] == status["rows_verified"] == len(copies)
        assert status["rows_missing"] == 0
        assert status["rows_kept"] == len(_model(copies, ids, places))


@pytest.mark.parametrize("pages", [2, 3])
def test_batches_of_a_few_pages_match_the_model(old_table, pages) -> None:
    # Refreshes of 16 padded rows, at least three, and more until the rows span
    # more than two batches and every action has copies in several, however
    # many rows the server's pages hold. The second refresh holds the latest
    # ingest, so neither the first batch nor the last can decide the metadata.
    copies, ids = [], []
    for refresh in range(200):
        batch = [
            Copy(bill, moment, PASSED, hours_in=5 if refresh == 1 else -refresh,
                 url=f"https://example.test/{refresh}")
            for moment in (DAYS[0], DAYS[1], STAMPS[0], STAMPS[1])
            for bill in (*MARYLAND_BILLS, OTHER)
        ]
        ids += _store(old_table.database, batch, first_place=len(copies))
        copies += batch
        places = _places(old_table.database, ids)
        batches = {}
        for copy, (page, _) in zip(copies, places, strict=True):
            batches.setdefault((copy.bill, copy.occurred), set()).add(page // pages)
        if (refresh >= 2 and max(page for page, _ in places) // pages >= 2
                and all(len(seen) > 1 for seen in batches.values())):
            break
    else:
        pytest.fail("200 refreshes never spanned three batches")

    old_table.through_verify(pages=pages)
    walked = old_table.database.run(
        "select (select count(*) from bill_action_cleanup.copied) || ' '"
        " || (select count(*) from bill_action_cleanup.verified)"
    )
    old_table.step("swap")

    heap_pages = old_table.step("status")["heap_pages"]
    expected = -(-heap_pages // pages)
    assert expected > 2
    assert walked == f"{expected} {expected}"
    _assert_matches_the_model(old_table, copies, ids, places)


@pytest.mark.parametrize("pages", [1, 1000])
def test_the_copy_lists_each_maryland_event_once_and_nothing_else(old_table, pages) -> None:
    """Build and verify read this list for every row at a snapshot time, so it
    holds an event once however many copies the old table does. It marks an event
    dated if any of its copies, in any batch, holds its valid a2 fingerprint."""
    copies = [
        Copy(bill, moment, text, hours_in=refresh, url="https://example.test/a")
        for refresh in range(6) for bill in (MARYLAND, OTHER)
        for moment, text in ((STAMPS[0], PASSED), (STAMPS[1], PASSED), (STAMPS[1], "Signed"), (STAMPS[4], PASSED))
    ]
    copies.insert(20, Copy(MARYLAND, STAMPS[1], "Signed", chamber="upper", url="https://example.test/a",
                           fingerprint=_dated(STAMPS[1], "Signed", "upper")))
    _store(old_table.database, copies)
    old_table.step("install")
    old_table.step("prepare")
    old_table.step("copy", pages=pages)

    listed = old_table.database.run("""
        set timezone = 'UTC';
        select string_agg(concat_ws('|', bill_id, extract(day from occurred_at), action_text, dated), ','
                          order by occurred_at, action_text)
          from bill_action_cleanup.maryland_events
    """)
    assert listed.split(",") == [
        f"{MARYLAND}|2|{PASSED}|f", f"{MARYLAND}|3|{PASSED}|f", f"{MARYLAND}|3|Signed|t"]


def test_the_cleanup_looks_for_the_text_the_maryland_scraper_gives_a_passage(old_table) -> None:
    bill = parse_maryland({**MARYLAND_ROW, "PassedByMGA": True}, "2026", 2026)
    assert bill is not None
    [marker] = [action for action in bill.actions if action.normalized_status == NormalizedStatus.ENROLLED]
    old_table.step("install")

    assert old_table.database.run("select bill_action_cleanup.passage_text()") == marker.action_text == PASSED


def test_a_text_too_long_for_an_index_entry_goes_through(old_table) -> None:
    # Hex digests barely compress, so an index on the text itself would fail.
    text = "".join(hashlib.sha512(f"{part}".encode()).hexdigest() for part in range(100))
    copies = [Copy(bill, stamp, each, hours_in=run) for run, stamp in enumerate(STAMPS[:2])
              for bill, each in ((OTHER, text), (MARYLAND, text), (MARYLAND, PASSED))]
    ids = _store(old_table.database, copies)
    places = _places(old_table.database, ids)

    old_table.through_verify()
    old_table.step("swap")

    _assert_matches_the_model(old_table, copies, ids, places)
    assert Counter(row["bill_id"] for row in old_table.actions() if row["action_text"] == text) == {
        OTHER: 2, MARYLAND: 1}


def test_a_refresh_of_copies_collapses_to_one_row_per_action(old_table) -> None:
    copies = [
        Copy(OTHER, DAYS[0], "Introduced", hours_in=run, url="https://example.test/a")
        for run in range(30)
    ] + [
        Copy(OTHER, DAYS[1], "Referred", hours_in=run) for run in range(30)
    ]
    _store(old_table.database, copies)

    old_table.through_verify(pages=1)
    old_table.step("swap")

    rows = _parsed(old_table.actions())
    assert [r["action_text"] for r in rows] == ["Introduced", "Referred"]
    assert {r["ingested_at"] for r in rows} == {FIRST_REFRESH}


def test_maryland_stamps_collapse_and_real_dates_stay(old_table) -> None:
    no_passage = datetime(2026, 6, 5, 9, 30, 15, 250000, tzinfo=UTC)
    copies = [
        Copy(MARYLAND, DAYS[0], "First reading", hours_in=0),
        *_feed(STAMPS[0], PASSED, hours_in=0, url="https://example.test/first"),
        Copy(MARYLAND, DAYS[0], "First reading", hours_in=1),
        *_feed(STAMPS[1], PASSED, hours_in=1, url="https://example.test/second"),
        *_feed(STAMPS[2], PASSED, hours_in=2, url="https://example.test/latest"),
        # Whole seconds still mark a feed time. One bill's passage marks it for all.
        *_feed(STAMPS[3], "In committee", hours_in=3),
        Copy(MARYLAND_C, STAMPS[3], PASSED, hours_in=3, url="https://example.test/third"),
        # No passage at that time, or no seconds: these keep their exact times.
        *_feed(no_passage, "Hearing", hours_in=0),
        *_feed(STAMPS[4], "Reported", hours_in=4),
        *_feed(STAMPS[4], PASSED, hours_in=4),
        Copy(OTHER, STAMPS[0], "Work Session held.", hours_in=0),
        Copy(OTHER, STAMPS[1], "Work Session held.", hours_in=1),
    ]
    ids = _store(old_table.database, copies)
    places = _places(old_table.database, ids)

    old_table.through_verify(pages=1)
    status = old_table.step("status")
    old_table.step("swap")

    _assert_matches_the_model(old_table, copies, ids, places)
    assert status["snapshot_times"] == status["snapshot_times_done"] == 4
    assert status["snapshot_rows_removed"] == 7
    rows = _parsed(old_table.actions())
    assert sorted((r["action_text"], r["occurred_at"]) for r in rows if r["bill_id"] == MARYLAND) == sorted([
        ("First reading", DAYS[0]),
        ("Hearing", no_passage),
        ("In committee", STAMPS[3]),
        (PASSED, STAMPS[0]),
        (PASSED, STAMPS[4]),
        ("Reported", STAMPS[4]),
    ])
    snapshots = [r for r in rows if r["fingerprint"] == _undated(PASSED)]
    assert len(snapshots) == 3
    for row in snapshots:
        assert row["occurred_at"] == STAMPS[0]
        assert row["source_url"] == f"https://example.test/latest{PADDING}"
        assert row["ingested_at"] == FIRST_REFRESH
    assert sorted(r["occurred_at"] for r in rows if r["bill_id"] == OTHER) == STAMPS[:2]


def test_a_stored_undated_row_absorbs_the_old_snapshots_and_keeps_its_metadata(old_table) -> None:
    later = STAMPS[2] + timedelta(days=30)
    current = Copy(MARYLAND, later, PASSED, hours_in=9, url="https://example.test/current",
                   fingerprint=_undated(PASSED))
    copies = [*_feed(STAMPS[0], PASSED), *_feed(STAMPS[2], PASSED, hours_in=1), current]
    ids = _store(old_table.database, copies)

    old_table.through_verify()
    old_table.step("swap")

    rows = [r for r in _parsed(old_table.actions()) if r["bill_id"] == MARYLAND]
    assert len(rows) == 1
    assert rows[0]["id"] == ids[-1]
    assert rows[0]["occurred_at"] == STAMPS[0]
    assert rows[0]["ingested_at"] == FIRST_REFRESH
    assert rows[0]["source_url"] == f"https://example.test/current{PADDING}"


def test_build_resumes_partway_through_the_snapshot_times(old_table) -> None:
    copies = [copy for stamp in STAMPS[:4] for copy in _feed(stamp, PASSED, hours_in=stamp.day)]
    ids = _store(old_table.database, copies)
    places = _places(old_table.database, ids)
    old_table.step("install")
    old_table.step("prepare")
    old_table.step("copy")

    pieces = [old_table.connection.run("select bill_action_cleanup.build_next()") for _ in range(5)]
    assert pieces[:3] == ["bill_actions_pkey", "idx_actions_bill_occurred", "snapshot_times"]
    for left, piece in zip((3, 2), pieces[3:]):
        assert re.fullmatch(rf"snapshot \S+ \S+, {left} left", piece)
    assert old_table.step("problems") != []
    old_table.step("build")
    old_table.step("verify")
    old_table.step("swap")

    _assert_matches_the_model(old_table, copies, ids, places)
    assert len(old_table.actions()) == len(MARYLAND_BILLS)


def _amendments() -> list:
    bill = parse_maryland({
        **MARYLAND_ROW,
        "ReportDateHouseOfOrigin": "2026-02-02T12:00:03",
        "ReportActionHouseOfOrigin": "Amended",
        "SecondReadingDateHouseOfOrigin": "2026-02-03T12:00:04",
        "SecondReadingActionHouseOfOrigin": "Amended",
    }, "2026", 2026)
    assert bill is not None
    amended = [action for action in bill.actions if action.action_text == "Amended"]
    assert len(amended) == 2 and all(not action.undated for action in amended)
    return amended


@pytest.mark.parametrize("current_fingerprints", [False, True], ids=["legacy", "explicit"])
@pytest.mark.parametrize("bills", [1, 3], ids=["one-bill", "three-bills"])
@pytest.mark.parametrize("collapse", [False, True], ids=["preserved", "collapsed"])
def test_maryland_amendments_with_seconds_have_distinct_dated_identities(
    old_table, bills, current_fingerprints, collapse,
) -> None:
    """Two real amendments, on one bill or on every one, under fingerprints that
    say their parser dated them or under old hashes that say nothing. Sharing a
    time with other bills is no sign of a snapshot, so both stay, and verify
    counts a cleanup that folds them as one that lost a row."""
    amended = _amendments()
    holders = MARYLAND_BILLS[:bills]
    expected = {_dated(action.occurred_at, action.action_text, action.chamber) for action in amended}
    _store(old_table.database, [
        Copy(
            bill, action.occurred_at, action.action_text, chamber=action.chamber.value,
            fingerprint=_dated(action.occurred_at, action.action_text, action.chamber)
            if current_fingerprints else None,
        )
        for bill in holders for action in amended
    ])
    old_table.through_build()
    assert old_table.step("status")["snapshot_times"] == 0

    if collapse:
        # Simulate the earlier cleanup's single u1 row at the first date.
        _, later = sorted(action_instant(action.occurred_at) for action in amended)
        old_table.database.run(f"""
            {PAST_THE_BLOCK}
            delete from {NEW} where occurred_at = {_sql_text(later.isoformat())}::timestamptz;
            update {NEW} set fingerprint = {_sql_text(_undated("Amended"))};
        """)
        assert old_table.step("verify")["rows_missing"] == 2 * bills
        with pytest.raises(RuntimeError, match=f"verify found {2 * bills} rows"):
            old_table.step("swap")
    else:
        assert old_table.step("verify")["rows_missing"] == 0
        old_table.step("swap")
        rows = old_table.actions()
        assert len(rows) == 2 * bills
        assert {row["fingerprint"] for row in rows} == expected


def test_a_bill_with_two_other_texts_at_a_feed_time_keeps_both(old_table) -> None:
    """The feed gives a bill one status, so of two other texts at its time, one
    happened then. The rows don't say which, so neither folds."""
    copies = [
        *[copy for run, stamp in enumerate(STAMPS[:2]) for copy in _feed(stamp, PASSED, hours_in=run)],
        *[Copy(MARYLAND, stamp, text, hours_in=run)
          for run, stamp in enumerate(STAMPS[:2]) for text in ("Amended", "Returned Passed")],
        *_feed(STAMPS[0], "Returned Passed", bills=[MARYLAND_B]),
        *_feed(STAMPS[1], "Returned Passed", bills=[MARYLAND_B], hours_in=1),
    ]
    ids = _store(old_table.database, copies)
    places = _places(old_table.database, ids)

    old_table.through_verify()
    old_table.step("swap")

    _assert_matches_the_model(old_table, copies, ids, places)
    kept = Counter((row["bill_id"], row["action_text"]) for row in old_table.actions())
    assert kept == {**{(bill, PASSED): 1 for bill in MARYLAND_BILLS}, (MARYLAND_B, "Returned Passed"): 1,
                    (MARYLAND, "Amended"): 2, (MARYLAND, "Returned Passed"): 2}


@pytest.mark.parametrize("pages", [1, 1000])
def test_a_parser_dated_event_at_a_snapshot_time_keeps_its_time(old_table, pages) -> None:
    ids = _store(old_table.database, MIXED)
    places = _places(old_table.database, ids)

    old_table.through_verify(pages=pages)
    status = old_table.step("status")
    old_table.step("swap")

    assert status["snapshot_times"] == 2 and status["rows_missing"] == 0
    _assert_matches_the_model(old_table, MIXED, ids, places)
    rows = _parsed(old_table.actions())
    [amended] = [row for row in rows if (row["bill_id"], row["action_text"]) == (MARYLAND, "Amended")]
    assert (amended["occurred_at"], amended["fingerprint"]) == (STAMPS[0], _dated(STAMPS[0], "Amended"))
    passed = [row for row in rows if row["action_text"] == PASSED]
    assert sorted(row["bill_id"] for row in passed) == sorted(MARYLAND_BILLS)
    assert {(row["occurred_at"], row["fingerprint"]) for row in passed} == {(STAMPS[0], _undated(PASSED))}


@pytest.mark.parametrize("pages", [1, 1000])
def test_a_passage_its_parser_dated_shows_no_feed_time(old_table, pages) -> None:
    ids = _store(old_table.database, DATED_PASSAGES)
    places = _places(old_table.database, ids)

    old_table.through_verify(pages=pages)
    assert old_table.step("status")["snapshot_times"] == 0
    old_table.step("swap")

    _assert_matches_the_model(old_table, DATED_PASSAGES, ids, places)
    assert Counter((row["bill_id"], row["action_text"]) for row in old_table.actions()) == {
        (MARYLAND, PASSED): 2, (MARYLAND_B, "Signed"): 2}


def test_a_fingerprint_from_main_proves_no_date(old_table) -> None:
    """From #109 on, main's sync wrote an a1 fingerprint for every action, the
    Maryland snapshots included, so those fold like the ones before them."""
    copies = [Copy(bill, stamp, PASSED, hours_in=run, fingerprint=event_fingerprint(stamp, PASSED))
              for run, stamp in enumerate(STAMPS[:2]) for bill in MARYLAND_BILLS]
    ids = _store(old_table.database, copies)
    places = _places(old_table.database, ids)

    old_table.through_verify()
    assert old_table.step("status")["snapshot_times"] == 2
    old_table.step("swap")

    _assert_matches_the_model(old_table, copies, ids, places)
    assert [row["fingerprint"] for row in old_table.actions()] == [_undated(PASSED)] * len(MARYLAND_BILLS)


# The bill whose passage sits beside MARYLAND's statuses at two times, and how many
# of the statuses stay. The test moves MARYLAND_B out of Maryland and OTHER into it.
CORRECTED = {"another state's passage": (OTHER, 2), "a Maryland passage": (MARYLAND_B, 1)}


@pytest.mark.parametrize("before", ["the second batch", "build", "verify", "swap"])
@pytest.mark.parametrize("name", CORRECTED)
def test_a_corrected_jurisdiction_changes_nothing_once_prepare_has_run(old_table, name, before) -> None:
    passed, statuses = CORRECTED[name]
    feeds = [Copy(bill, stamp, text, url="https://example.test/a")
             for stamp in STAMPS[:2] for bill, text in ((MARYLAND, "Signed"), (passed, PASSED))]
    copies = [
        *feeds,
        *[Copy(MARYLAND, DAYS[1], f"Action {i}", url="https://example.test/a") for i in range(20)],
        *feeds,
    ]
    ids = _store(old_table.database, copies)
    places = _places(old_table.database, ids)
    half = _heap_pages(old_table.database) // 2
    assert places[3][0] < half <= places[-4][0]
    old_table.step("install")
    old_table.step("prepare")
    old_table.step("copy", pages=half, max_batches=1)

    for step in ("the second batch", "build", "verify", "swap"):
        if step == before:
            old_table.database.run(
                f"begin; update bills.bills set jurisdiction = 'zz' where id = '{MARYLAND_B}';"
                f" update bills.bills set jurisdiction = 'us-md' where id = '{OTHER}'; commit")
        if step == "the second batch":
            old_table.step("copy", pages=half)
        else:
            old_table.step(step)

    _assert_matches_the_model(old_table, copies, ids, places)
    assert Counter(row["action_text"] for row in old_table.actions())["Signed"] == statuses


def test_a_dated_identity_takes_precedence_at_the_same_instant(old_table) -> None:
    dated = _dated(STAMPS[0], PASSED)
    _store(old_table.database, [
        Copy(MARYLAND, STAMPS[0], PASSED, fingerprint=dated),
        Copy(MARYLAND, STAMPS[0], PASSED, fingerprint=_undated(PASSED)),
    ])

    old_table.through_verify()
    assert old_table.step("status")["rows_missing"] == 0
    old_table.step("swap")

    assert [row["fingerprint"] for row in old_table.actions()] == [dated]


# The state table of the last copy that left no rules in the schema's comment.
EARLIER_INSTALL = """
    create schema bill_action_cleanup;
    create table bill_action_cleanup.state (
      only_row boolean primary key default true check (only_row),
      heap_pages bigint not null,
      heap_file oid not null,
      prepared_at timestamptz not null default now(),
      rules text not null,
      snapshots_found_at timestamptz,
      built_at timestamptz,
      swapped_at timestamptz,
      rolled_back_at timestamptz
    );
"""
OTHER_RULES = "a copy of this file with other rules is installed"


def test_install_refuses_over_an_earlier_copy_until_its_schema_is_dropped(old_table) -> None:
    copies = [Copy(OTHER, DAYS[0], "Introduced", hours_in=run) for run in range(2)]
    ids = _store(old_table.database, copies)
    places = _places(old_table.database, ids)
    old_table.connection.run(EARLIER_INSTALL)

    with pytest.raises(RuntimeError, match=OTHER_RULES):
        old_table.step("install")
    assert old_table.database.run(
        "select string_agg(relname, ' ') from pg_class"
        " where relnamespace = 'bill_action_cleanup'::regnamespace and relkind = 'r'") == "state"

    old_table.database.run("drop schema bill_action_cleanup cascade")
    old_table.through_verify()
    old_table.step("swap")
    _assert_matches_the_model(old_table, copies, ids, places)


def test_install_refuses_over_other_rules_while_one_of_their_steps_runs(old_table, monkeypatch) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced")])
    old_table.through_verify()
    old_table.database.run("comment on schema bill_action_cleanup is 'other rules'")
    functions = (
        "select string_agg(oid || ' ' || xmin, ', ' order by oid) from pg_proc"
        " where pronamespace = 'bill_action_cleanup'::regnamespace"
    )
    before, status = old_table.database.run(functions), old_table.step("status")

    with _open_psql(old_table.database) as step:
        assert step.ask(
            "begin; lock table bill_action_cleanup.state in access exclusive mode; select 'locked';") == "locked"
        # An install that went ahead would wait on the lock to read status,
        # while the lock waits for the test: this ends it in a minute.
        monkeypatch.setenv("PGOPTIONS", "-c statement_timeout=60s")
        with pytest.raises(RuntimeError, match=OTHER_RULES):
            old_table.step("install")
        monkeypatch.delenv("PGOPTIONS")

    assert old_table.database.run(functions) == before
    assert old_table.step("status") == status
    old_table.step("swap")


def test_install_resumes_a_cleanup_prepared_under_the_same_rules(old_table) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced")])
    old_table.through_verify()
    before = old_table.step("status")

    old_table.step("install")

    assert old_table.step("status") == before
    old_table.step("swap")


def _pages_holding(database: Database, text: str) -> set[str]:
    return set(database.run(f"""
        select distinct (ctid::text::point)[0]::bigint from bills.bill_actions
         where action_text = {_sql_text(text)}
    """).split())


# Enough long rows to push whatever follows them onto another heap page.
FILLER = [
    Copy(OTHER, DAYS[1], f"Filler {place}", url="https://example.test/filler") for place in range(8)
]


def test_the_latest_copy_can_change_or_clear_a_field(old_table) -> None:
    _store(old_table.database, [
        Copy(OTHER, DAYS[0], "Introduced", hours_in=0, status="introduced", url="https://example.test/first"),
        Copy(OTHER, DAYS[0], "Referred", hours_in=0, status="introduced", url="https://example.test/first"),
        *FILLER,
        Copy(OTHER, DAYS[0], "Introduced", hours_in=2, status="signed", url="https://example.test/last"),
        Copy(OTHER, DAYS[0], "Referred", hours_in=2, url="https://example.test/last"),
    ])
    assert len(_pages_holding(old_table.database, "Introduced")) == 2
    assert len(_pages_holding(old_table.database, "Referred")) == 2

    old_table.through_verify(pages=1)
    contested = old_table.step("status")["contested"]
    old_table.step("swap")

    rows = {row["action_text"]: row for row in _parsed(old_table.actions())}
    assert contested == 2
    assert rows["Introduced"]["normalized_status"] == "signed"
    assert rows["Introduced"]["source_url"].startswith("https://example.test/last")
    assert rows["Referred"]["normalized_status"] is None
    assert rows["Introduced"]["ingested_at"] == FIRST_REFRESH


@pytest.mark.parametrize("pages", [1, 2, 1000])
@pytest.mark.parametrize("ingests", [(5, 1, 3), (1, 5, 3), (3, 1, 5), (5, 5, 1), (1, 5, 5)],
                         ids=lambda hours: "-".join(map(str, hours)))
def test_the_latest_ingest_decides_whatever_the_batch_size(old_table, ingests, pages) -> None:
    """One action in three heap pages, out of ingest order. Two copies tie on the
    latest ingest in the last cases, and then the later place decides. Another
    text and another chamber at that moment have copies later than all of them."""
    copies = [copy for hours, url in zip(ingests, "abc")
              for copy in (Copy(OTHER, DAYS[0], "Introduced", hours_in=hours, url=f"https://example.test/{url}"),
                           *FILLER)]
    copies += [Copy(OTHER, DAYS[0], "Referred", hours_in=9, url="https://example.test/another-text"),
               Copy(OTHER, DAYS[0], "Introduced", hours_in=9, chamber="upper", url="https://example.test/upper")]
    ids = _store(old_table.database, copies)
    places = _places(old_table.database, ids)
    assert len({page for copy, (page, _) in zip(copies, places)
                if (copy.text, copy.chamber) == ("Introduced", None)}) == 3

    old_table.through_verify(pages=pages)
    old_table.step("swap")

    _assert_matches_the_model(old_table, copies, ids, places)
    [row] = [row for row in _parsed(old_table.actions())
             if (row["action_text"], row["chamber"]) == ("Introduced", None)]
    latest = max(range(3), key=lambda copy: (ingests[copy], copy))
    assert row["source_url"] == f"https://example.test/{'abc'[latest]}{PADDING}"
    assert row["id"] == ids[0]
    assert row["ingested_at"] == FIRST_REFRESH + timedelta(hours=min(ingests))


def test_build_settles_a_hundred_contested_actions_per_call_and_resumes(old_table) -> None:
    copies = [Copy(OTHER, DAYS[0], f"Action {n}", hours_in=1 - run, status=status)
              for run, status in enumerate((None, "signed")) for n in range(150)]
    ids = _store(old_table.database, copies)
    places = _places(old_table.database, ids)
    old_table.step("install")
    old_table.step("prepare")
    # The two runs in a batch each, so that every action is contested.
    second = min(page for page, _ in places[150:])
    old_table.step("copy", pages=1)
    assert second > 0 and old_table.step("status")["contested"] == 150

    pieces = [old_table.connection.run("select bill_action_cleanup.build_next()") for _ in range(3)]
    assert pieces == ["bill_actions_pkey", "idx_actions_bill_occurred", "fields of 100 actions, 50 left"]
    for step in ("build", "verify", "swap"):
        old_table.step(step)

    _assert_matches_the_model(old_table, copies, ids, places)
    assert {row["normalized_status"] for row in old_table.actions()} == {None}


def test_every_scheme_the_sync_writes_lands_in_the_new_table(old_table) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced"), Copy(MARYLAND, STAMPS[0], "Passed")])

    old_table.through_verify()
    old_table.step("swap")

    assert all(
        re.fullmatch(r"(a2|u1):[0-9a-f]{64}", row["fingerprint"]) for row in old_table.actions()
    )


# --- Stops, order and refusal --------------------------------------------------


def test_a_stop_at_any_batch_loses_nothing(old_table) -> None:
    # 40 rows, or more until they fill more than three pages.
    copies, ids = [], []
    while len(copies) < 40 or _heap_pages(old_table.database) <= 3:
        batch = [Copy(OTHER, DAYS[0], f"Action {i}", hours_in=i, url="https://example.test/a")
                 for i in range(len(copies), len(copies) + 10)]
        ids += _store(old_table.database, batch, first_place=len(copies))
        copies += batch
        assert len(copies) < 10_000
    places = _places(old_table.database, ids)
    old_table.step("install")
    old_table.step("prepare")
    pages = old_table.step("status")["heap_pages"]
    assert pages > 3

    for _ in range(pages + 1):
        status = old_table.step("copy", pages=1, max_batches=1)
    assert status["copied_through"] == pages
    # Running a finished step again adds nothing.
    assert old_table.step("copy", pages=1)["rows_read"] == len(copies)

    old_table.step("build")
    old_table.step("build")
    old_table.step("verify", pages=2, max_batches=1)
    old_table.step("verify", pages=2)
    old_table.step("swap")

    _assert_matches_the_model(old_table, copies, ids, places)


def test_a_failing_batch_retries_from_the_ledger(old_table, monkeypatch) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], f"Action {i}", url="https://example.test/a") for i in range(40)])
    old_table.step("install")
    old_table.step("prepare")

    class LostReply(type(old_table.connection)):
        lost = 0

        def run(self, sql: str) -> str:
            out = super().run(sql)
            if "copy_batch" in sql and LostReply.lost < 2:
                LostReply.lost += 1
                raise RuntimeError("the reply never arrived")
            return out

    monkeypatch.setattr(driver.time, "sleep", lambda _: None)

    status = driver.run_step(LostReply(old_table.database.url), "copy", pages=1, say=lambda _: None)

    assert LostReply.lost == 2
    assert status["copied_through"] >= status["heap_pages"]
    assert status["rows_read"] == 40


def test_a_batch_out_of_order_fails(old_table) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced")])
    old_table.step("install")
    old_table.step("prepare")

    with pytest.raises(RuntimeError, match="out of order"):
        old_table.connection.call("select bill_action_cleanup.copy_batch(5, 10)")

    with pytest.raises(RuntimeError, match="out of order"):
        old_table.connection.call("select bill_action_cleanup.copy_batch(0, 0)")

    old_table.connection.call("select bill_action_cleanup.copy_batch(0, 10)")
    with pytest.raises(RuntimeError, match="out of order"):
        old_table.connection.call("select bill_action_cleanup.copy_batch(0, 10)")


def test_a_verify_batch_out_of_order_fails(old_table) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced")])
    old_table.through_build()

    for first_page, next_page in ((5, 10), (0, 0)):
        with pytest.raises(RuntimeError, match="out of order"):
            old_table.connection.call(f"select bill_action_cleanup.verify_batch({first_page}, {next_page})")

    old_table.connection.call("select bill_action_cleanup.verify_batch(0, 10)")
    with pytest.raises(RuntimeError, match="out of order"):
        old_table.connection.call("select bill_action_cleanup.verify_batch(0, 10)")


def test_the_steps_refuse_to_run_out_of_order(old_table) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced")])
    old_table.step("install")

    for early_step, message in [
        ("copy", "run prepare first"),
        ("verify", "run prepare first"),
        ("build", "the copy reached page"),
        ("swap", "not swapping"),
    ]:
        with pytest.raises(RuntimeError, match=message):
            old_table.step(early_step)
    for early_step in ("finish", "swap-back"):
        with pytest.raises(RuntimeError, match="no cleanup has id"):
            old_table.step(early_step, cleanup="00000000-0000-4000-8000-000000000000")

    old_table.step("prepare")
    with pytest.raises(RuntimeError, match="prepare already ran"):
        old_table.step("prepare")
    with pytest.raises(RuntimeError, match="swap has not run"):
        old_table.step("finish")
    with pytest.raises(RuntimeError, match="run build first"):
        old_table.step("verify")


def test_the_batch_functions_refuse_out_of_order_without_the_driver(old_table) -> None:
    """The driver reads the status before it walks, so its own checks come first
    above. The functions check too, for whoever calls them."""
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced")])
    copy, verify = (f"select bill_action_cleanup.{batch}" for batch in ("copy_batch", "verify_batch"))
    old_table.step("install")
    with pytest.raises(RuntimeError, match="run prepare first"):
        old_table.connection.call(f"{copy}(0, 1000)")
    old_table.step("prepare")
    old_table.step("copy")
    with pytest.raises(RuntimeError, match="run build first"):
        old_table.connection.call(f"{verify}(0, 1000)")
    old_table.step("build")
    with pytest.raises(RuntimeError, match="build already ran, so the copy is finished"):
        old_table.connection.call(f"{copy}(1000, 2000)")


@settings(max_examples=8, deadline=None)
@given(action=free_text, hours_later=st.integers(min_value=1, max_value=72))
def test_cleanup_collapses_snapshots_after_event_key_migration(
    replayable,  # noqa: F811 - a fixture
    bills_schema,  # noqa: F811 - a fixture
    owner_role,
    action,
    hours_later,
) -> None:
    stamps = (STAMPS[0], STAMPS[0] + timedelta(hours=hours_later))
    # Another bill's passage at each time shows that it is a feed's.
    copies = [copy for run, stamp in enumerate(stamps)
              for copy in (*_feed(stamp, action, bills=[MARYLAND], hours_in=run),
                           Copy(MARYLAND_B, stamp, PASSED, hours_in=run))]
    with _fresh_old_table(replayable, bills_schema) as cleanup:
        ids = _store(cleanup.database, copies)
        places = _places(cleanup.database, ids)
        cleanup.database.run_file(MIGRATION)
        catalog, rows = _catalog(cleanup.database), _rows_exactly(cleanup.database)
        assert "bill_actions_event_key" in catalog["indexes"]

        cleanup.through_verify()
        cleanup.step("swap")

        _assert_matches_the_model(cleanup, copies, ids, places)
        # The kept rows have the latest snapshot's ids and the first snapshot's time.
        assert [row["id"] for row in cleanup.actions()] == ids[2:]
        cleanup.step("swap-back")
        _rebuild_the_unique_index(cleanup.database)
        cleanup.step("abort")

        assert _catalog(cleanup.database) == catalog
        assert _rows_exactly(cleanup.database) == rows


class OpenPsql:
    """A psql session that stays open between statements."""

    def __init__(self, database: Database) -> None:
        self.process = subprocess.Popen(
            ["psql", database.url, "-At", *PSQL_FLAGS],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self._lines: queue.Queue[str | None] = queue.Queue()
        Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for line in self.process.stdout:
            self._lines.put(line.strip())
        self._lines.put(None)

    def send(self, sql: str) -> None:
        self.process.stdin.write(f"{sql}\n")
        self.process.stdin.flush()

    def ask(self, sql: str) -> str:
        """Send SQL and return the next line it prints."""
        self.send(sql)
        line = self._lines.get(timeout=60)
        assert line is not None, f"psql stopped: {self.process.stderr.read()}"
        return line

    def finish(self) -> tuple[int, str]:
        """End the input and return psql's exit code and errors."""
        self.process.stdin.close()
        return self.process.wait(timeout=60), self.process.stderr.read()


@contextmanager
def _open_psql(database: Database) -> Iterator[OpenPsql]:
    session = OpenPsql(database)
    try:
        yield session
    finally:
        if session.process.poll() is None:
            session.process.kill()
        session.process.wait(timeout=60)


def _waits_for(watcher: OpenPsql, session: OpenPsql, pid: str, table: str, mode: str) -> bool:
    """Wait until backend pid waits for mode on table, asking from watcher.
    False if session's psql exits first, as it does when the statement gives up
    on a lock: psql stops at the first error."""
    waiting = (f"select count(*) from pg_locks where pid = {pid}"
               f" and relation = '{table}'::regclass and mode = '{mode}' and not granted;")
    give_up = time.monotonic() + 30
    while watcher.ask(waiting) == "0":
        if session.process.poll() is not None:
            return False
        assert time.monotonic() < give_up, f"backend {pid} never waited for {mode} on {table}"
    return True


@pytest.mark.parametrize(
    "write",
    [
        "insert into {table} (bill_id, occurred_at, action_text, fingerprint) "
        f"values ('{OTHER}', now(), 'New', 'new')",
        "update {table} set source_url = 'https://example.test/changed'",
        "delete from {table}",
        "truncate {table}",
    ],
    ids=["insert", "update", "delete", "truncate"],
)
@pytest.mark.parametrize("phase", ["prepare", "build", "verify", "swap", "swap-back"])
def test_both_tables_refuse_writes_until_finish_or_abort(old_table, write, phase) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced")])
    old_table.step("install")
    steps = ["prepare", "copy", "build", "verify", "swap", "swap-back"]
    for step in steps[:steps.index(phase) + 1]:
        old_table.step(step)
    others = {"prepare": [], "swap": ["bill_action_cleanup_old.bill_actions"]}.get(phase, [NEW])
    before = old_table.actions()

    for table in ("bills.bill_actions", *others):
        with pytest.raises(PsqlError, match="frozen"):
            old_table.database.run(write.format(table=table))
    with pytest.raises(PsqlError, match="frozen"):
        old_table.database.as_role("service_role", write.format(table="bills.bill_actions"))

    assert old_table.actions() == before


AN_INSERT = f"""
    insert into bills.bill_actions (bill_id, occurred_at, action_text, fingerprint)
    values ('{OTHER}', '{DAYS[1].isoformat()}', 'Amended', 'another hash')
"""


@pytest.mark.parametrize("isolation", ["read committed", "repeatable read", "serializable"])
def test_a_transaction_older_than_the_cleanup_cannot_write_after_the_swap(old_table, isolation) -> None:
    """Its snapshot predates the write block, which stops it all the same."""
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced")])
    rows = _rows_exactly(old_table.database)
    with _open_psql(old_table.database) as early:
        assert early.ask(f"begin isolation level {isolation}; select count(*) from bills.sessions;") == "1"
        old_table.through_verify()
        old_table.step("swap")
        kept = old_table.actions()
        early.send(f"{AN_INSERT}; commit;")
        code, errors = early.finish()
    assert code != 0 and "frozen" in errors, errors

    assert old_table.actions() == kept
    old_table.step("swap-back")
    assert _rows_exactly(old_table.database) == rows


def test_prepare_gives_up_while_a_write_is_open_then_copies_it(old_table, monkeypatch) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced")])
    old_table.step("install")
    with _open_psql(old_table.database) as writer:
        assert writer.ask(f"begin; {AN_INSERT}; select 'open';") == "open"
        # Without the cleanup's own lock timeout, prepare would wait for the
        # writer, which waits for the test: this ends it in a minute.
        monkeypatch.setenv("PGOPTIONS", "-c statement_timeout=60s")
        with pytest.raises(RuntimeError, match="lock timeout"):
            old_table.step("prepare")
        monkeypatch.delenv("PGOPTIONS")
        assert old_table.step("status")["prepared"] is False
        assert writer.ask("commit; select 'done';") == "done"

    old_table.through_verify()
    old_table.step("swap")

    assert [row["action_text"] for row in old_table.actions()] == ["Introduced", "Amended"]


def test_a_bill_delete_fails_loudly_until_finish(old_table) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced")])
    old_table.through_verify()
    old_table.step("swap")

    with pytest.raises(PsqlError, match="frozen"):
        old_table.database.run(f"delete from bills.bills where id = '{OTHER}'")


# --- Who can read what ---------------------------------------------------------


@pytest.mark.parametrize("role", ["anon", "authenticated", "service_role"])
def test_no_api_role_reaches_the_cleanup(old_table, role) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced")])
    old_table.through_build()

    for sql in [
        "select * from bill_action_cleanup.state",
        "select * from bill_action_cleanup.bill_actions",
        "select bill_action_cleanup.status()",
        "select bill_action_cleanup.swap()",
        *(f"select {old_table.call(step)}" for step in driver.STEPS_BY_ID),
        "select * from bill_action_cleanup_old.bill_actions",
    ]:
        with pytest.raises(PsqlError, match="permission denied for schema"):
            old_table.database.as_role(role, sql)


@pytest.mark.parametrize("role", ["anon", "authenticated", "service_role"])
def test_the_api_reads_the_same_actions_through_every_step(old_table, role) -> None:
    _store(old_table.database, [
        Copy(OTHER, DAYS[0], "Introduced", hours_in=1),
        Copy(OTHER, DAYS[1], "Referred", hours_in=1),
    ])

    def read() -> str:
        return old_table.database.as_role(
            role,
            "select string_agg(occurred_at || action_text, '|' order by occurred_at) from bills.bill_actions",
        )

    before = read()
    old_table.step("install")
    old_table.step("prepare")
    assert read() == before
    old_table.step("copy")
    old_table.step("build")
    old_table.step("verify")
    assert read() == before
    old_table.step("swap")
    assert read() == before
    old_table.step("swap-back")
    assert read() == before


WRITE_BLOCK = ["bill_actions_frozen", "bill_actions_frozen_truncate"]


# What production's table lacks, but a table could have, and prepare carries over.
CARRIED = """
    grant update (source_url), select (chamber) on bills.bill_actions to authenticated;
    grant insert (action_text) on bills.bill_actions to service_role;
    comment on table bills.bill_actions is 'What happened to a bill, and when: it''s a log';
    comment on column bills.bill_actions.chamber is 'The chamber that acted';
    alter table bills.bill_actions set (fillfactor = 90, autovacuum_vacuum_scale_factor = 0.05);
    create policy "Staff add rows" on bills.bill_actions as restrictive for insert to authenticated
      with check (action_text <> '');
    create policy "Staff fix rows" on bills.bill_actions for update to authenticated
      using (chamber is null) with check (chamber is not null);
"""


@pytest.mark.parametrize("extras", [None, CARRIED], ids=["as-migrated", "with-extras"])
def test_the_swap_leaves_the_table_as_it_was_plus_the_event_key(old_table, extras) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced")])
    if extras:
        old_table.database.run(extras)
    before = _catalog(old_table.database)
    assert (before["column_acl"] is None, before["comments"] is None) == ((False, False) if extras else (True, True))

    old_table.through_verify()
    old_table.step("swap")

    after = _catalog(old_table.database)
    event_key = after["indexes"].pop("bill_actions_event_key")
    assert event_key == ("CREATE UNIQUE INDEX bill_actions_event_key ON bills.bill_actions USING btree"
                         " (bill_id, occurred_at, md5(action_text), chamber) NULLS NOT DISTINCT")
    assert after["triggers"] == WRITE_BLOCK
    after["triggers"] = []
    assert after == before


@pytest.mark.parametrize("built_by", ["the cleanup", "the migration"])
def test_the_event_key_refuses_a_second_copy_of_an_action_and_takes_each_chamber(old_table, built_by) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Passed"), Copy(OTHER, DAYS[0], "Passed", chamber="lower")])
    if built_by == "the cleanup":
        old_table.through_verify()
        old_table.step("swap")
        old_table.step("finish")
    else:
        old_table.database.run_file(MIGRATION)
    insert = f"""
        insert into bills.bill_actions (bill_id, occurred_at, action_text, fingerprint, chamber)
        values ('{OTHER}', '{DAYS[0].isoformat()}', 'Passed', 'another hash', %s)
    """

    for stored in ("null", "'lower'"):
        with pytest.raises(PsqlError, match="bill_actions_event_key"):
            old_table.database.run(insert % stored)
    old_table.database.run(insert % "'upper'")
    assert Counter(row["chamber"] for row in old_table.actions()) == {None: 1, "lower": 1, "upper": 1}


# --- What stops prepare and the swap -------------------------------------------


NEW = "bill_action_cleanup.bill_actions"
# Skips the write block that build adds, to stage damage the block would stop.
PAST_THE_BLOCK = "set session_replication_role = replica;"
# What would stay behind on the old table, and the words for it.
LEFT_BEHIND = {
    "a trigger": (
        "create function bills.stray() returns trigger language plpgsql as 'begin return null; end';"
        " create trigger stray after insert on bills.bill_actions for each row execute function bills.stray()",
        "the new table lacks the old one's trigger stray",
    ),
    "a rule": ("create rule stray as on insert to bills.bill_actions do also nothing",
               "the new table lacks the old one's rule stray"),
    "a publication": ("create publication stray for table bills.bill_actions",
                      "the new table lacks the old one's publication stray"),
    "statistics": ("create statistics bills.stray on bill_id, chamber from bills.bill_actions",
                   "the new table lacks the old one's statistics stray"),
    "a replica identity": ("alter table bills.bill_actions replica identity full",
                           "the new table lacks the old one's replica identity f"),
    "row-level security forced on the owner": ("alter table bills.bill_actions force row level security",
                                               "row-level security or storage options differ"),
}
BREAKS = {
    **LEFT_BEHIND,
    "a column grant on the old table": ("grant update (source_url) on bills.bill_actions to anon", "grants differ"),
    "a column grant on the new table": (f"grant update (source_url) on {NEW} to anon", "grants differ"),
    "a comment on the old table": ("comment on table bills.bill_actions is 'It''s new'",
                                   "the new table lacks the old one's comment on the table 'It''s new'"),
    "a comment on an old column": ("comment on column bills.bill_actions.chamber is 'New'",
                                   "the new table lacks the old one's comment on column chamber 'New'"),
    "a comment on the new table": (f"comment on table {NEW} is 'New'",
                                   "only the new table has comment on the table 'New'"),
    "a missing grant": (f"revoke select on {NEW} from anon", "grants differ"),
    "an extra grant": (f"grant insert on {NEW} to anon", "grants differ"),
    "a missing policy": (f'drop policy "Public read" on {NEW}', "policies differ"),
    "row-level security off": (f"alter table {NEW} disable row level security", "row-level security"),
    "row-level security forced": (f"alter table {NEW} force row level security", "row-level security"),
    "a missing index": ("drop index bill_action_cleanup.idx_actions_bill_occurred", "indexes missing"),
    "an extra index": (f"create index stray on {NEW} (source_url)", "indexes only on the new table"),
    "a missing primary key": (f"alter table {NEW} drop constraint bill_actions_pkey", "constraints missing"),
    "a missing foreign key": (f"alter table {NEW} drop constraint bill_actions_bill_id_fkey", "constraints missing"),
    "a missing fingerprint key": (
        f"alter table {NEW} drop constraint bill_actions_bill_id_fingerprint_key",
        "missing or invalid keys on the new table: bill_actions_bill_id_fingerprint_key",
    ),
    "a missing event key": (
        "drop index bill_action_cleanup.bill_actions_event_key",
        "missing or invalid keys on the new table: bill_actions_event_key",
    ),
    "a deferrable fingerprint key": (
        f"alter table {NEW} drop constraint bill_actions_bill_id_fingerprint_key,"
        " add constraint bill_actions_bill_id_fingerprint_key unique (bill_id, fingerprint) deferrable",
        "missing or invalid keys on the new table: bill_actions_bill_id_fingerprint_key",
    ),
    "an event key with different columns": (
        "drop index bill_action_cleanup.bill_actions_event_key;"
        f"create unique index bill_actions_event_key on {NEW} (bill_id, occurred_at)",
        "missing or invalid keys on the new table: bill_actions_event_key",
    ),
    "an event key that lets rows with no chamber repeat": (
        "drop index bill_action_cleanup.bill_actions_event_key;"
        f"create unique index bill_actions_event_key on {NEW} (bill_id, occurred_at, md5(action_text), chamber)",
        "missing or invalid keys on the new table: bill_actions_event_key",
    ),
    "an extra constraint": (f"alter table {NEW} add constraint stray check (action_text <> '')",
                            "constraints only on the new table"),
    "an extra column": (f"alter table {NEW} add column stray text", "columns differ"),
    "a column the copy doesn't write, on both tables": (
        f"alter table bills.bill_actions add column stray text; alter table {NEW} add column stray text",
        "columns the copy does not write: stray",
    ),
    "a changed default": (f"alter table {NEW} alter column ingested_at drop default", "columns differ"),
    "a lost row": (f"{PAST_THE_BLOCK} delete from {NEW}", "different number of rows"),
    "a stray fingerprint": (f"{PAST_THE_BLOCK} update {NEW} set fingerprint = 'bare'", "outside the current schemes"),
    **{
        f"the {table} table's {trigger} {state}": (
            f"alter table {name} {change} {trigger}", f"the {table} table no longer refuses writes")
        for table, name in (("old", "bills.bill_actions"), ("new", NEW))
        for trigger in ("bill_actions_frozen", "bill_actions_frozen_truncate")
        for state, change in (("off", "disable trigger"), ("only for replicas", "enable replica trigger"))
    },
    "rows written while the old table let writes through": (
        "alter table bills.bill_actions disable trigger bill_actions_frozen;"
        "do $$ declare i int := 0; pages bigint := pg_relation_size('bills.bill_actions'); begin"
        " while pg_relation_size('bills.bill_actions') = pages loop i := i + 1;"
        " insert into bills.bill_actions (bill_id, occurred_at, action_text, fingerprint)"
        f" values ('{OTHER}', now(), 'Late ' || i, 'late ' || i); end loop; end $$;"
        "alter table bills.bill_actions enable trigger bill_actions_frozen",
        "grew since prepare",
    ),
    "a view on the old table": ("create view bills.stray as select id from bills.bill_actions", "views depend"),
    "a foreign key to the old table": (
        "create table bills.stray (action_id uuid references bills.bill_actions (id))",
        "foreign keys reference",
    ),
    "a snapshot time build never collapsed": (
        "insert into bill_action_cleanup.snapshot_times (occurred_at) values (now())",
        "build left Maryland snapshot times uncollapsed",
    ),
    "actions build never settled": (
        "insert into bill_action_cleanup.contested (bill_id, fingerprint)"
        " select bill_id, fingerprint from bill_action_cleanup.bill_actions",
        "build left actions whose copies disagree unsettled",
    ),
    "a missing row found by verify": (
        "update bill_action_cleanup.verified set rows_missing = 1",
        "with no action in the new table",
    ),
    "a verify that read fewer rows": (
        "update bill_action_cleanup.verified set rows_read = 0",
        "read different numbers of rows",
    ),
    # The copy's and verify's batches each start where the last one ended.
    "a gap in the copy's ledger": (
        "update bill_action_cleanup.copied set first_page = 1 where first_page = 0",
        "the copy's batches leave a gap or overlap",
    ),
    "a gap in verify's ledger": (
        "update bill_action_cleanup.verified set first_page = 1 where first_page = 0",
        "verify's batches leave a gap or overlap",
    ),
}


@pytest.mark.parametrize("name", BREAKS)
def test_swap_refuses_a_table_that_does_not_match(old_table, name) -> None:
    statement, message = BREAKS[name]
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced")])
    old_table.through_verify()
    assert old_table.step("problems") == []
    old_table.database.run(statement)

    assert any(message in problem for problem in old_table.step("problems"))
    with pytest.raises(RuntimeError, match="not swapping"):
        old_table.step("swap")

    assert old_table.database.run("select to_regclass('bill_action_cleanup_old.bill_actions')") == ""
    assert old_table.database.run("select to_regclass('bill_action_cleanup.bill_actions')") != ""


# A middle batch that starts a page late or early. The first range, the last
# page and the row counts stay as they were, so only the ledger check sees it.
LEDGER_SHIFTS = {
    "a gap inside the copy's ledger": ("copied", 1, "the copy's batches leave a gap or overlap"),
    "an overlap inside the copy's ledger": ("copied", -1, "the copy's batches leave a gap or overlap"),
    "a gap inside verify's ledger": ("verified", 1, "verify's batches leave a gap or overlap"),
    "an overlap inside verify's ledger": ("verified", -1, "verify's batches leave a gap or overlap"),
}


@pytest.mark.parametrize("name", LEDGER_SHIFTS)
def test_swap_refuses_batches_that_do_not_meet_end_to_end(old_table, name) -> None:
    ledger, shift, message = LEDGER_SHIFTS[name]
    _store(old_table.database, [Copy(OTHER, DAYS[0] + timedelta(minutes=n), f"Action {n}", url="https://example.test/")
                                for n in range(40)])
    old_table.through_verify(pages=2)
    assert old_table.database.run(f"select count(*) >= 3 from bill_action_cleanup.{ledger}") == "t"
    assert old_table.step("problems") == []
    old_table.database.run(
        f"update bill_action_cleanup.{ledger} set first_page = first_page + {shift} where first_page = 2")

    assert any(message in problem for problem in old_table.step("problems"))
    with pytest.raises(RuntimeError, match="not swapping"):
        old_table.step("swap")


def test_swap_compares_columns_by_position_past_a_dropped_one(old_table) -> None:
    """A dropped column keeps its number on the old table, while the new table,
    made from it, numbers its columns afresh."""
    old_table.database.run(
        "alter table bills.bill_actions drop column ingested_at;"
        " alter table bills.bill_actions add column ingested_at timestamptz not null default now()")
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced", hours_in=run) for run in range(2)])
    old_table.through_verify()

    assert old_table.step("problems") == []
    old_table.step("swap")
    assert [row["action_text"] for row in old_table.actions()] == ["Introduced"]


@pytest.mark.parametrize("column", ["imported_at timestamptz not null default now()", "note text"])
def test_prepare_refuses_a_column_the_copy_does_not_write(old_table, column) -> None:
    """The copy writes the nine columns it knows, so another column would reach
    the new table empty or holding its default."""
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced")])
    name = column.split()[0]
    old_table.database.run(f"alter table bills.bill_actions add column {column}")
    if name == "note":
        old_table.database.run("update bills.bill_actions set note = 'kept'")
    old_table.step("install")
    catalog, rows = _catalog(old_table.database), _rows_exactly(old_table.database)

    with pytest.raises(RuntimeError, match=f"columns the copy does not write: {name}"):
        old_table.step("prepare")

    assert old_table.step("status")["prepared"] is False
    assert _catalog(old_table.database) == catalog
    assert _rows_exactly(old_table.database) == rows


UNCOPIED = {
    **LEFT_BEHIND,
    "a grant to everyone": ("grant select on bills.bill_actions to public", "grants differ"),
    "a column grant to everyone": ("grant select (chamber) on bills.bill_actions to public", "grants differ"),
    "a grant that can be passed on": ("grant select on bills.bill_actions to anon with grant option", "grants differ"),
}


@pytest.mark.parametrize("name", UNCOPIED)
def test_prepare_refuses_what_it_does_not_carry_over(old_table, name) -> None:
    """The swap would refuse it too, but only hours later, once the copy is done."""
    statement, message = UNCOPIED[name]
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced")])
    old_table.database.run(statement)
    old_table.step("install")
    catalog, rows = _catalog(old_table.database), _rows_exactly(old_table.database)

    with pytest.raises(RuntimeError, match=re.escape(message)) as refused:
        old_table.step("prepare")

    assert "not preparing: " in str(refused.value)
    assert old_table.step("status")["prepared"] is False
    assert _catalog(old_table.database) == catalog
    assert _rows_exactly(old_table.database) == rows


def test_prepare_refuses_to_run_as_another_role_than_the_owner(old_table) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced")])
    superuser = driver.Psql(old_table.database.url)
    driver.run_step(superuser, "install", say=lambda _: None)

    with pytest.raises(RuntimeError, match=f"the new table lacks the old one's owner {OWNER}"):
        driver.run_step(superuser, "prepare", say=lambda _: None)


@pytest.mark.parametrize("step", ["copy", "build", "verify"])
def test_a_policy_that_hides_rows_stops_the_steps_that_read_them(old_table, step) -> None:
    """Forced after prepare, a policy would hide every row from the owner. The
    copy and verify would read none, agree, and let an empty table go in."""
    _store(old_table.database, [
        Copy(OTHER, DAYS[0], "Introduced", hours_in=run, status=status, url="https://example.test/a")
        for run, status in enumerate(("introduced", "signed")) for _ in range(8)])
    for earlier in ("install", "prepare", "copy", "build")[:{"copy": 2, "build": 3, "verify": 4}[step]]:
        old_table.step(earlier, **({"pages": 1} if earlier == "copy" else {}))
    if step == "build":
        assert old_table.step("status")["contested"] == 1
    old_table.database.run("alter table bills.bill_actions force row level security")

    with pytest.raises(RuntimeError, match="would be affected by row-level security policy"):
        old_table.step(step, **({} if step == "build" else {"retries": 1}))


@pytest.mark.parametrize("columns", ["", " (action_text)"], ids=["table", "column"])
def test_swap_refuses_a_grant_committed_while_it_checks(old_table, columns) -> None:
    """A grant takes no lock on the table, so it can commit after swap's checks
    read the catalog. A reader holds the moves back while one does, so only the
    check after the moves can see it."""
    grant = f"grant references{columns} on bills.bill_actions to anon"
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced")])
    old_table.through_verify()
    before = _catalog(old_table.database)
    # swap gives up after 2 s on a lock, so an attempt that runs out of time,
    # before or after the grant, runs again. The reader holds the moves until
    # the grant has committed.
    for _ in range(3):
        granted = False
        with (_open_psql(old_table.database) as reader, _open_psql(old_table.database) as swap,
              _open_psql(old_table.database) as granter):
            pid = swap.ask("select pg_backend_pid();")
            assert reader.ask("begin; select count(*) from bills.bill_actions;") == "1"
            swap.send(f"set role {OWNER}; select bill_action_cleanup.swap();")
            if _waits_for(granter, swap, pid, "bills.bill_actions", "AccessExclusiveLock"):
                assert granter.ask(f"{grant}; select 'granted';") == "granted"
                granted = True
            assert reader.ask("commit; select 'released';") == "released"
            code, errors = swap.finish()
        if "lock timeout" not in errors:
            break
        if granted:
            old_table.database.run(f"revoke references{columns} on bills.bill_actions from anon")

    assert code != 0 and "not swapping: grants differ: one changed while swap checked" in errors, errors
    assert old_table.database.run("select to_regclass('bill_action_cleanup_old.bill_actions')") == ""
    granted = _catalog(old_table.database)
    assert (granted["acl"], granted["column_acl"]) != (before["acl"], before["column_acl"])
    # Granting the same on the new table lets the swap go ahead, keeping it.
    old_table.database.run(grant.replace("bills.bill_actions", NEW))
    old_table.step("swap")
    after = _catalog(old_table.database)
    assert (after["acl"], after["column_acl"]) == (granted["acl"], granted["column_acl"])


def _leave_dead_pages(database: Database) -> None:
    """Roll back a large insert, and keep autovacuum away until _vacuum."""
    database.run("alter table bills.bill_actions set (autovacuum_enabled = false)")
    database.run(
        "begin; insert into bills.bill_actions (bill_id, occurred_at, action_text, fingerprint)"
        f" select '{OTHER}', now(), 'Undone ' || i, 'undone ' || i from generate_series(1, 2000) as i; rollback")


def _vacuum(database: Database, how: str) -> None:
    database.run(f"vacuum ({how}) bills.bill_actions")
    # The swap compares the two tables' options, and prepare may have copied this one.
    for table in ("bills.bill_actions", NEW):
        database.run(f"alter table if exists {table} reset (autovacuum_enabled)")


@pytest.mark.parametrize("before", ["copy", "build", "verify", "swap"])
def test_the_swap_goes_ahead_after_vacuum_shortens_the_old_table(old_table, before) -> None:
    copies = [Copy(OTHER, DAYS[run], f"Action {run}", hours_in=again) for again in range(2) for run in range(2)]
    ids = _store(old_table.database, copies)
    places = _places(old_table.database, ids)
    _leave_dead_pages(old_table.database)

    for step in ("install", "prepare", "copy", "build", "verify", "swap"):
        if step == before:
            _vacuum(old_table.database, "index_cleanup on, truncate on")
            assert _heap_pages(old_table.database) < old_table.step("status")["heap_pages"]
        old_table.step(step)

    _assert_matches_the_model(old_table, copies, ids, places)


def test_verify_finds_the_rows_a_rewrite_moved_behind_the_copy(old_table) -> None:
    _leave_dead_pages(old_table.database)
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced"), Copy(OTHER, DAYS[1], "Referred")])
    old_table.step("install")
    old_table.step("prepare")
    assert old_table.step("copy", pages=1, max_batches=1)["rows_read"] == 0

    _vacuum(old_table.database, "full")
    old_table.step("copy")
    old_table.step("build")

    assert old_table.step("verify")["rows_missing"] == 2
    with pytest.raises(RuntimeError, match="not swapping: .*verify found 2 rows"):
        old_table.step("swap")


REWRITTEN = "the old table was rewritten since prepare, so the copy or verify may have missed rows"


@pytest.mark.parametrize("rewrite", ["vacuum full bills.bill_actions",
                                     "cluster bills.bill_actions using idx_actions_bill_occurred"])
@pytest.mark.parametrize("before", ["copy", "build", "verify", "swap"])
def test_swap_refuses_an_old_table_rewritten_since_prepare(old_table, before, rewrite) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced"), Copy(OTHER, DAYS[1], "Referred")])

    for step in ("install", "prepare", "copy", "build", "verify"):
        if step == before:
            old_table.database.run(rewrite)
        old_table.step(step)
    if before == "swap":
        old_table.database.run(rewrite)

    assert old_table.step("problems") == [REWRITTEN]
    with pytest.raises(RuntimeError, match="not swapping: the old table was rewritten"):
        old_table.step("swap")


def test_a_rewrite_that_reorders_rows_during_the_copy_cannot_pass(old_table) -> None:
    """The copy skips the earliest copy of an action and reads another row twice,
    so the counts agree and verify misses nothing."""
    late, early = (Copy(OTHER, DAYS[0], "Introduced", hours_in=hours, url="https://example.test/a") for hours in (9, 1))
    others = [Copy(OTHER, DAYS[0] - timedelta(days=day), f"Action {day}", hours_in=9, url="https://example.test/a")
              for day in range(1, 60)]
    _store(old_table.database, [late, *others, early])
    old_table.step("install")
    old_table.step("prepare")
    status = old_table.step("copy", pages=_heap_pages(old_table.database) // 2, max_batches=1)
    assert 0 < status["copied_through"] < status["heap_pages"]

    old_table.database.run("cluster bills.bill_actions using idx_actions_bill_occurred")
    old_table.step("copy")
    # The earliest copy arrived 1 hour in.
    assert old_table.database.run(
        f"select ingested_at = '{(FIRST_REFRESH + timedelta(hours=9)).isoformat()}'"
        " from bill_action_cleanup.bill_actions where action_text = 'Introduced'") == "t"
    old_table.step("build")
    status = old_table.step("verify")

    assert (status["rows_read"], status["rows_verified"], status["rows_missing"]) == (61, 61, 0)
    assert old_table.step("problems") == [REWRITTEN]


def test_swap_refuses_while_the_copy_or_verify_stops_short(old_table) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], f"Action {i}", url="https://example.test/a") for i in range(40)])
    old_table.step("install")
    old_table.step("prepare")
    old_table.step("copy", pages=1, max_batches=1)
    assert any("copy has not reached" in problem for problem in old_table.step("problems"))
    old_table.step("copy")
    assert "build has not run" in old_table.step("problems")
    old_table.step("build")
    assert old_table.step("problems") == ["verify has not reached the last page",
                                          "the copy and verify read different numbers of rows"]


def test_verify_finds_an_action_the_new_table_lost(old_table) -> None:
    _store(old_table.database, [
        Copy(OTHER, DAYS[0], "Introduced"),
        Copy(MARYLAND, STAMPS[0], "Passed"),
        Copy(OTHER, DAYS[1], "Referred"),
    ])
    old_table.through_build()
    old_table.database.run(f"{PAST_THE_BLOCK} delete from {NEW} where action_text in ('Introduced', 'Passed')")

    status = old_table.step("verify")

    assert status["rows_missing"] == 2


def test_verify_finds_a_maryland_row_dated_after_the_old_one(old_table) -> None:
    _store(old_table.database, _feed(STAMPS[0], PASSED))
    old_table.through_build()
    old_table.database.run(f"{PAST_THE_BLOCK} update {NEW} set occurred_at = occurred_at + interval '1 day'")

    assert old_table.step("verify")["rows_missing"] == len(MARYLAND_BILLS)


@pytest.mark.parametrize("change", ["occurred_at = occurred_at - interval '1 hour'", "chamber = 'upper'",
                                    "chamber = null"])
def test_verify_finds_a_dated_row_at_another_time_or_in_another_chamber(old_table, change) -> None:
    """The fingerprint names the action's time and chamber, but the page shows the columns."""
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced", chamber="lower"),
                                Copy(OTHER, DAYS[1], "Referred", chamber="lower")])
    old_table.through_build()
    old_table.database.run(f"{PAST_THE_BLOCK} update {NEW} set {change} where action_text = 'Introduced'")

    assert old_table.step("verify")["rows_missing"] == 1


def test_problems_counts_the_rows_build_removed(old_table) -> None:
    _store(old_table.database, [*_feed(STAMPS[0], PASSED), *_feed(STAMPS[1], PASSED)])
    old_table.through_verify()
    assert old_table.step("problems") == []
    status = old_table.step("status")
    assert status["snapshot_rows_removed"] == len(MARYLAND_BILLS)
    assert status["rows_kept"] == len(MARYLAND_BILLS)

    old_table.database.run(f"{PAST_THE_BLOCK} delete from {NEW} where bill_id = '{MARYLAND}'")

    problems = old_table.step("problems")
    assert any("the copy added and build kept" in problem for problem in problems)


# --- Going back ----------------------------------------------------------------


def _rows_exactly(database: Database) -> str:
    return database.run(
        "select jsonb_agg(to_jsonb(row) order by row.id) from "
        "(select *, ctid::text as place from bills.bill_actions) as row"
    )


def _rebuild_the_unique_index(database: Database) -> None:
    for statement in driver.REBUILD_UNIQUE_INDEX.split(";"):
        statement = "\n".join(
            line for line in statement.splitlines() if not line.startswith("--")
        ).strip()
        if statement:
            database.run(statement)


def test_abort_returns_the_old_table(old_table) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced", hours_in=run) for run in range(5)])
    catalog, rows = _catalog(old_table.database), _rows_exactly(old_table.database)
    old_table.through_verify()

    old_table.step("abort")
    _rebuild_the_unique_index(old_table.database)

    assert _catalog(old_table.database) == catalog
    assert _rows_exactly(old_table.database) == rows
    assert old_table.database.run("select to_regclass('bill_action_cleanup.bill_actions')") == ""
    assert old_table.step("status")["prepared"] is False


WORKING_TABLES = ("state", "copied", "verified", "contested", "maryland_bills", "maryland_events",
                  "snapshot_times")


def _filled_working_tables(database: Database) -> set[str]:
    return {table for table in WORKING_TABLES
            if database.run(f"select exists (select from bill_action_cleanup.{table})") == "t"}


def test_the_cleanup_can_run_again_after_an_abort(old_table) -> None:
    copies = [*(Copy(OTHER, DAYS[0], "Introduced", hours_in=run, url=f"https://example.test/{run}")
                for run in range(8)),
              *_feed(STAMPS[0], PASSED), *_feed(STAMPS[1], PASSED, hours_in=1)]
    ids = _store(old_table.database, copies)
    places = _places(old_table.database, ids)
    old_table.through_verify(pages=1)
    assert _filled_working_tables(old_table.database) == {*WORKING_TABLES}
    old_table.step("abort")
    assert _filled_working_tables(old_table.database) == set()

    old_table.through_verify()
    old_table.step("swap")

    _assert_matches_the_model(old_table, copies, ids, places)


def test_prepare_starts_from_empty_working_tables(old_table) -> None:
    """Rows left in a ledger would say that pages were read that never were: the
    copy would skip them, and a finished verify would let swap go ahead. Rows
    left in the others would fold what isn't a Maryland snapshot."""
    copies = [Copy(OTHER, STAMPS[run], "Introduced", hours_in=run) for run in range(2)]
    ids = _store(old_table.database, copies)
    places = _places(old_table.database, ids)
    old_table.step("install")
    old_table.database.run(f"""
        insert into bill_action_cleanup.copied values (0, 1000, 2, 1, 1, 0, 0, 0);
        insert into bill_action_cleanup.verified values (0, 1000, 2, 0);
        insert into bill_action_cleanup.contested values ('{OTHER}', '{_dated(STAMPS[0], "Introduced")}');
        insert into bill_action_cleanup.maryland_bills values ('{OTHER}');
        insert into bill_action_cleanup.maryland_events values
          ('{STAMPS[0].isoformat()}', '{OTHER}', 'Introduced', false), ('{STAMPS[1].isoformat()}', '{OTHER}', '{PASSED}', false);
        insert into bill_action_cleanup.snapshot_times values ('{STAMPS[0].isoformat()}');
    """)

    old_table.step("prepare")
    assert _filled_working_tables(old_table.database) == {"state", "maryland_bills"}
    assert sorted(old_table.database.run("select bill_id from bill_action_cleanup.maryland_bills").split()) == sorted(
        MARYLAND_BILLS)
    for step in ("copy", "build", "verify", "swap"):
        old_table.step(step)

    _assert_matches_the_model(old_table, copies, ids, places)


def test_an_abort_sent_again_changes_nothing_and_cannot_end_the_next_cleanup(old_table) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced", hours_in=run) for run in range(2)])
    old_table.through_verify()
    first = old_table.step("status")["cleanup"]
    assert old_table.step("abort")["fingerprint_key_needs_rebuild"] is True
    catalog = _catalog(old_table.database)

    # Its reply was lost: it still says what to rebuild.
    assert old_table.step("abort", cleanup=first)["fingerprint_key_needs_rebuild"] is True
    assert _catalog(old_table.database) == catalog
    _rebuild_the_unique_index(old_table.database)
    assert old_table.step("abort", cleanup=first)["fingerprint_key_needs_rebuild"] is False

    # The next cleanup, before its swap and after its swap-back.
    old_table.through_verify()
    second = old_table.step("status")
    assert second["cleanup"] != first
    with pytest.raises(RuntimeError, match=f"not aborting: no cleanup has id {first}"):
        old_table.step("abort", cleanup=first)
    assert old_table.step("status") == second
    old_table.step("swap")
    with pytest.raises(RuntimeError, match=f"not swapping back: no cleanup has id {first}"):
        old_table.step("swap-back", cleanup=first)
    assert old_table.step("status")["swapped"] is True
    assert _catalog(old_table.database)["triggers"] == WRITE_BLOCK


def test_swap_back_and_abort_return_the_old_table(old_table) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced", hours_in=run) for run in range(5)])
    catalog, rows = _catalog(old_table.database), _rows_exactly(old_table.database)
    old_table.through_verify()
    old_table.step("swap")

    old_table.step("swap-back")

    assert _rows_exactly(old_table.database) == rows
    with pytest.raises(PsqlError, match="frozen"):
        old_table.database.run("delete from bills.bill_actions")

    _rebuild_the_unique_index(old_table.database)
    old_table.step("abort")

    assert _catalog(old_table.database) == catalog
    assert _rows_exactly(old_table.database) == rows


def test_abort_after_a_swap_back_waits_for_the_fingerprint_key(old_table) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced", hours_in=run) for run in range(2)])
    old_table.through_verify()
    old_table.step("swap")
    old_table.step("swap-back")

    with pytest.raises(RuntimeError, match="rebuild the original fingerprint key before abort"):
        old_table.step("abort")
    assert old_table.database.run(f"select count(*) from {NEW}") == "1"

    _rebuild_the_unique_index(old_table.database)
    old_table.step("abort")
    assert old_table.database.run(f"select to_regclass('{NEW}')") == ""


@pytest.mark.parametrize("trigger", WRITE_BLOCK)
@pytest.mark.parametrize("table", ["bills.bill_actions", "bill_action_cleanup_old.bill_actions"])
def test_swap_back_refuses_once_a_table_lets_writes_through(old_table, table, trigger) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced")])
    old_table.through_verify()
    old_table.step("swap")
    old_table.database.run(f"alter table {table} disable trigger {trigger}")

    with pytest.raises(RuntimeError, match="not swapping back"):
        old_table.step("swap-back")

    assert old_table.step("status")["swapped"] is True
    old_table.database.run(f"alter table {table} enable trigger {trigger}")
    old_table.step("swap-back")


def test_a_second_swap_back_reports_the_first_and_prints_the_rebuild(old_table) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced", hours_in=run) for run in range(3)])
    rows = _rows_exactly(old_table.database)
    old_table.through_verify()
    old_table.step("swap")
    first = old_table.step("swap-back")

    said: list[str] = []
    again = driver.run_step(old_table.connection, "swap-back", cleanup=first["cleanup"], say=said.append)

    assert again == first and again["rolled_back"] is True and again["swapped"] is False
    assert any(driver.REBUILD_UNIQUE_INDEX.strip() in line for line in said)
    assert _rows_exactly(old_table.database) == rows
    with pytest.raises(RuntimeError, match="not swapping: swap-back already ran; run abort"):
        old_table.step("swap")
    _rebuild_the_unique_index(old_table.database)
    old_table.step("abort")
    assert _rows_exactly(old_table.database) == rows


STRICTER = pytest.mark.parametrize("isolation", ["repeatable read", "serializable"])
# Every function that changes anything.
CHANGES = (
    "prepare()", "copy_batch(0, 1)", "build_next()", "settle_fields(1)", "collapse_snapshot(now())",
    "verify_batch(0, 1)", "swap()",
    *(f"{step}('00000000-0000-4000-8000-000000000000')" for step in ("swap_back", "abort", "finish")),
)


@STRICTER
def test_every_step_refuses_a_stricter_isolation_before_it_reads_or_locks(old_table, isolation) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced", hours_in=run) for run in range(2)])
    old_table.through_verify()
    status, rows = old_table.step("status"), _rows_exactly(old_table.database)
    installed = old_table.database.run(
        "select proname from pg_proc where pronamespace = 'bill_action_cleanup'::regnamespace"
        " and provolatile = 'v' and prorettype <> 'trigger'::regtype"
    ).split()
    assert {call.split("(")[0] for call in CHANGES} == {*installed} - {"require_read_committed"}

    with _open_psql(old_table.database) as holder:
        # A step that read or locked any of these first would wait, then fail on
        # the lock timeout instead of the isolation level.
        assert holder.ask("""
            begin;
            lock table bill_action_cleanup.state, bill_action_cleanup.copied, bill_action_cleanup.verified,
              bill_action_cleanup.snapshot_times, bill_action_cleanup.maryland_events,
              bill_action_cleanup.contested,
              bill_action_cleanup.maryland_bills,
              bill_action_cleanup.bill_actions, bills.bill_actions
              in access exclusive mode;
            select 'locked';
        """) == "locked"
        for sql in (driver.SQL_FILE.read_text(encoding="utf-8"),
                    *(f"select bill_action_cleanup.{call}" for call in CHANGES)):
            with pytest.raises(PsqlError, match=f"run this step at read committed isolation, not {isolation}"):
                old_table.database.run(f"""
                    set role {OWNER};
                    set lock_timeout = '1s';
                    set default_transaction_isolation = '{isolation}';
                    {sql};
                """)

    assert old_table.step("status") == status
    assert _rows_exactly(old_table.database) == rows
    old_table.step("swap")


@STRICTER
def test_a_first_install_at_a_stricter_isolation_leaves_nothing(old_table, isolation) -> None:
    with pytest.raises(PsqlError, match=f"run this step at read committed isolation, not {isolation}"):
        old_table.database.run(f"""
            set role {OWNER};
            set default_transaction_isolation = '{isolation}';
            {driver.SQL_FILE.read_text(encoding="utf-8")}
        """)

    assert old_table.database.run("select count(*) from pg_namespace where nspname like 'bill_action_cleanup%'") == "0"


@STRICTER
def test_install_at_a_stricter_isolation_refuses_on_it_before_reading_the_rules(old_table, isolation) -> None:
    # A stricter snapshot could miss the comment another session's install just
    # wrote, so the isolation check has to come before the comment is read.
    old_table.step("install")
    old_table.database.run("comment on schema bill_action_cleanup is 'other rules'")
    functions = (
        "select string_agg(oid || ' ' || xmin, ', ' order by oid) from pg_proc"
        " where pronamespace = 'bill_action_cleanup'::regnamespace"
    )
    before = old_table.database.run(functions)

    with pytest.raises(PsqlError, match=f"run this step at read committed isolation, not {isolation}"):
        old_table.database.run(f"""
            set role {OWNER};
            set default_transaction_isolation = '{isolation}';
            {driver.SQL_FILE.read_text(encoding="utf-8")}
        """)

    assert old_table.database.run(functions) == before
    assert old_table.database.run(
        "select obj_description('bill_action_cleanup'::regnamespace, 'pg_namespace')") == "other rules"


@pytest.mark.parametrize("pages", ["0, 1000", "5, 1000"], ids=["in order", "out of order"])
@pytest.mark.parametrize("batch", ["copy_batch", "verify_batch"])
def test_a_batch_waits_for_a_step_that_holds_the_state(old_table, batch, pages) -> None:
    """abort and every step that changes the state lock it first, so a batch
    can't check its place under one cleanup and write it under the next. A
    batch out of order waits too: it takes the lock before any check."""
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced", hours_in=run) for run in range(2)])
    if batch == "copy_batch":
        old_table.step("install")
        old_table.step("prepare")
    else:
        old_table.through_build()
    status = old_table.step("status")

    with _open_psql(old_table.database) as holder:
        assert holder.ask(
            "begin; lock table bill_action_cleanup.state in exclusive mode; select 'locked';") == "locked"
        with pytest.raises(RuntimeError, match="lock timeout"):
            old_table.connection.call(f"set lock_timeout = '1s'; select bill_action_cleanup.{batch}({pages})")
        assert old_table.step("status") == status

    after = old_table.connection.call(f"select bill_action_cleanup.{batch}(0, 1000)")
    assert after["copied_through" if batch == "copy_batch" else "verified_through"] == 1000


def test_a_batch_waits_for_a_prepare_that_has_not_committed(old_table) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced")])
    old_table.step("install")

    with _open_psql(old_table.database) as preparing:
        assert preparing.ask(
            f"set role {OWNER}; begin; select bill_action_cleanup.prepare() is not null;") == "t"
        with pytest.raises(RuntimeError, match="lock timeout"):
            old_table.connection.call("set lock_timeout = '1s'; select bill_action_cleanup.copy_batch(0, 1000)")
        assert preparing.ask("commit; select 'committed';") == "committed"

    after = old_table.connection.call("select bill_action_cleanup.copy_batch(0, 1000)")
    assert after["copied_through"] == 1000


@pytest.mark.parametrize(("opens", "waits_for"), [
    ("select 'open' from bills.bill_actions limit 1", "AccessExclusiveLock"),
    (f"{AN_INSERT} returning 'open'", "ShareRowExclusiveLock"),
], ids=["read", "write"])
def test_prepare_holds_the_state_before_it_waits_for_the_table(old_table, opens, waits_for) -> None:
    """An open write holds prepare at its first change to bills.bill_actions,
    the triggers, and an open read at its second, the fingerprint key. By then
    prepare holds the state, so no batch can check its place meanwhile."""
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced")])
    old_table.step("install")
    state_held = ("select count(*) from pg_locks where pid = {pid}"
                  " and relation = 'bill_action_cleanup.state'::regclass"
                  " and mode = 'ExclusiveLock' and granted;")
    # prepare gives up after 5 s on a lock, so an attempt that runs out of time
    # runs again.
    for _ in range(3):
        held = None
        with (_open_psql(old_table.database) as other, _open_psql(old_table.database) as preparing,
              _open_psql(old_table.database) as watcher):
            pid = preparing.ask("select pg_backend_pid();")
            assert other.ask(f"begin; {opens};") == "open"
            preparing.send(f"set role {OWNER}; select bill_action_cleanup.prepare() is not null;")
            if _waits_for(watcher, preparing, pid, "bills.bill_actions", waits_for):
                held = watcher.ask(state_held.format(pid=pid))
            assert other.ask("rollback; select 'released';") == "released"
            code, errors = preparing.finish()
        if "lock timeout" not in errors:
            break

    assert code == 0, errors
    assert held == "1"
    assert old_table.step("status")["prepared"] is True


@pytest.mark.parametrize("step", ["build", "swap", "swap-back", "abort", "finish"])
def test_a_step_that_changes_the_state_waits_for_a_running_batch_first(old_table, step) -> None:
    """A batch holds the state from before it checks its place until it commits.
    A step that locks the state before it reads it or touches a table can't end
    the cleanup under a batch, or act on what another step is changing."""
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced", hours_in=run) for run in range(2)])
    before = ["install", "prepare", "copy", "build", "verify", "swap"]
    for earlier in before[:{"build": 3, "swap": 5, "abort": 5}.get(step, 6)]:
        old_table.step(earlier)
    status, call = old_table.step("status"), old_table.call(step)

    # A step gives up after 2 s on a lock, so an attempt that runs out of time
    # runs again.
    for _ in range(3):
        tables_held = None
        with (_open_psql(old_table.database) as batch, _open_psql(old_table.database) as stepping,
              _open_psql(old_table.database) as watcher):
            pid = stepping.ask("select pg_backend_pid();")
            assert batch.ask(
                "begin; lock table bill_action_cleanup.state in row share mode; select 'locked';") == "locked"
            stepping.send(f"set role {OWNER}; select {call} is not null;")
            if _waits_for(watcher, stepping, pid, "bill_action_cleanup.state", "ExclusiveLock"):
                tables_held = watcher.ask(
                    f"select count(*) from pg_locks join pg_class c on c.oid = relation"
                    f" where pid = {pid} and c.relname = 'bill_actions';")
                assert old_table.step("status") == status
            assert batch.ask("commit; select 'committed';") == "committed"
            code, errors = stepping.finish()
        if "lock timeout" not in errors:
            break

    assert code == 0, errors
    assert tables_held == "0"


def test_swap_holds_both_tables_from_its_checks_until_it_moves_them(old_table) -> None:
    """A reader holds swap at its first move, after the checks. By then swap has
    kept writes, indexes and constraints off both tables since before them."""
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced")])
    old_table.through_verify()
    # swap gives up after 2 s on a lock, so an attempt that runs out of time
    # runs again.
    for _ in range(3):
        held = None
        with (_open_psql(old_table.database) as reader, _open_psql(old_table.database) as swap,
              _open_psql(old_table.database) as watcher):
            pid = swap.ask("select pg_backend_pid();")
            assert reader.ask("begin; select 'open' from bills.bill_actions limit 1;") == "open"
            swap.send(f"set role {OWNER}; select bill_action_cleanup.swap() is not null;")
            if _waits_for(watcher, swap, pid, "bills.bill_actions", "AccessExclusiveLock"):
                held = watcher.ask(
                    f"select count(*) from pg_locks where pid = {pid} and mode = 'ShareRowExclusiveLock' and granted"
                    f" and relation in ('bills.bill_actions'::regclass, '{NEW}'::regclass);")
            assert reader.ask("commit; select 'released';") == "released"
            code, errors = swap.finish()
        if "lock timeout" not in errors:
            break

    assert code == 0, errors
    assert held == "2"
    assert old_table.step("status")["swapped"] is True


def test_prepare_prints_the_id_the_last_steps_take(old_table) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced")])
    old_table.step("install")
    said: list[str] = []
    driver.run_step(old_table.connection, "prepare", say=said.append)
    printed = [m.group(1) for line in said if (m := re.search(r"cleanup id ([0-9a-f-]{36})", line))]
    assert printed == [old_table.step("status")["cleanup"]]
    before = old_table.step("status"), _catalog(old_table.database)
    for step in ("swap-back", "abort", "finish"):
        with pytest.raises(ValueError, match=f"{step} needs --cleanup"):
            driver.run_step(old_table.connection, step, say=lambda _: None)
        for wrong in ["null", "'00000000-0000-4000-8000-000000000000'"]:
            with pytest.raises(RuntimeError, match="no cleanup has id"):
                old_table.connection.call(f"select bill_action_cleanup.{step.replace('-', '_')}({wrong})")
    assert (old_table.step("status"), _catalog(old_table.database)) == before
    for step in ("finish", "swap-back"):
        with pytest.raises(RuntimeError, match="swap has not run"):
            old_table.step(step, cleanup=printed[0])
    old_table.step("abort", cleanup=printed[0])
    assert old_table.step("status")["prepared"] is False


@pytest.mark.parametrize("held", ["bills.bills", "bills.bill_actions"])
@pytest.mark.parametrize("step", ["abort", "finish"])
def test_the_last_step_gives_up_behind_a_long_read_and_a_later_try_goes_through(
    old_table, monkeypatch, step, held,
) -> None:
    """Dropping a table that references bills.bills locks both, so a read of
    either stops the step. It must then leave everything as it was, the write
    block included, and lift that block once the read is over."""
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced", hours_in=run) for run in range(2)])
    old_table.through_verify()
    if step == "finish":
        old_table.step("swap")

    def as_it_stands() -> tuple:
        return (old_table.step("status"), _catalog(old_table.database), _rows_exactly(old_table.database),
                old_table.database.run("select oid::regclass from pg_class where relname = 'bill_actions' order by 1"))

    before = as_it_stands()
    with _open_psql(old_table.database) as reader:
        assert reader.ask(f"begin; select 'reading' from {held} limit 1;") == "reading"
        # Without a lock timeout of its own the step would wait for the reader,
        # which waits for the test: this ends it in a minute.
        monkeypatch.setenv("PGOPTIONS", "-c statement_timeout=60s")
        with pytest.raises(RuntimeError, match="lock timeout"):
            old_table.step(step)
        monkeypatch.delenv("PGOPTIONS")
        assert as_it_stands() == before
        with pytest.raises(PsqlError, match="frozen"):
            old_table.database.run(AN_INSERT)

    old_table.step(step)

    old_table.database.as_role("service_role", AN_INSERT)


@pytest.mark.parametrize("step", ["abort", "finish"])
def test_a_bill_page_can_read_its_actions_while_the_last_step_waits(old_table, step) -> None:
    """A page reads bills first, then its actions. The step that waits for that
    page's read of bills must not hold the actions from it: the page could then
    never end, and the step would give up every time."""
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced", hours_in=run) for run in range(2)])
    old_table.through_verify()
    if step == "finish":
        old_table.step("swap")
    call = old_table.call(step)
    # The step gives up after 2 s on a lock, so an attempt that runs out of time
    # runs again.
    for _ in range(3):
        waited = False
        with (_open_psql(old_table.database) as page, _open_psql(old_table.database) as stepping,
              _open_psql(old_table.database) as watcher):
            pid = stepping.ask("select pg_backend_pid();")
            assert page.ask("begin; select 'bills' from bills.bills limit 1;") == "bills"
            stepping.send(f"set role {OWNER}; select {call} is not null;")
            waited = _waits_for(watcher, stepping, pid, "bills.bills", "AccessExclusiveLock")
            assert page.ask("select 'actions' from bills.bill_actions limit 1;") == "actions"
            assert page.ask("commit; select 'read';") == "read"
            code, errors = stepping.finish()
        if "lock timeout" not in errors:
            break

    assert waited and code == 0, errors


@pytest.mark.parametrize("step", ["swap", "swap-back", "abort", "finish"])
def test_a_step_that_moves_or_drops_a_table_waits_two_seconds_at_most(old_table, step) -> None:
    """Every new read of a table queues behind an exclusive lock that waits for
    it, and the site reads these tables all along."""
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced")])
    old_table.through_verify()
    if step in ("swap-back", "finish"):
        old_table.step("swap")
    waits = old_table.connection.run(f"""
        set lock_timeout = '1min';
        begin;
        do $$ begin perform {old_table.call(step)}; end $$;
        show lock_timeout;
        rollback;
    """)

    assert waits == "2s"


def test_abort_and_a_second_swap_refuse_after_the_swap(old_table) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced")])
    old_table.through_verify()
    old_table.step("swap")

    with pytest.raises(RuntimeError, match="use swap-back"):
        old_table.step("abort")
    with pytest.raises(RuntimeError, match="swap already ran"):
        old_table.step("swap")


def test_finish_leaves_only_the_new_table(old_table) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced", hours_in=run) for run in range(3)])
    old_table.through_verify()
    old_table.step("swap")
    catalog = _catalog(old_table.database)

    assert old_table.step("finish") == {"rows_now": 1}

    assert catalog["triggers"] == WRITE_BLOCK
    catalog["triggers"] = []
    assert _catalog(old_table.database) == catalog
    assert old_table.database.run(
        "select count(*) from pg_namespace where nspname in ('bill_action_cleanup', 'bill_action_cleanup_old')"
    ) == "0"
    # Bills delete again, with their actions.
    old_table.database.run(f"delete from bills.bills where id = '{OTHER}'")
    assert old_table.actions() == []


def test_finish_drops_the_cleanup_itself_and_a_retry_cannot_end_the_next_one(old_table) -> None:
    """finish drops the cleanup's schema in its own transaction, so no separate
    request to drop it can arrive after the next install. It takes the id
    prepare returned, so a finish retried after a lost reply can't end a later
    cleanup, even one that has swapped."""
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced", hours_in=run) for run in range(3)])
    old_table.through_verify()
    old_table.step("swap")
    first = old_table.step("status")["cleanup"]
    assert old_table.connection.call(f"select bill_action_cleanup.finish('{first}')") == {"rows_now": 1}

    assert old_table.database.run(
        "select count(*) from pg_namespace where nspname in ('bill_action_cleanup', 'bill_action_cleanup_old')"
    ) == "0"
    assert _catalog(old_table.database)["triggers"] == []
    old_table.database.as_role("service_role", AN_INSERT)
    # A rerun after a lost reply fails, which says finish ran.
    with pytest.raises(RuntimeError, match="bill_action_cleanup.* does not exist"):
        old_table.step("finish", cleanup=first)
    # The next cleanup, as far as its swap.
    old_table.through_verify()
    old_table.step("swap")
    second = old_table.step("status")
    assert second["swapped"] is True and second["cleanup"] != first
    with pytest.raises(RuntimeError, match=f"no cleanup has id {first}"):
        old_table.step("finish", cleanup=first)
    assert old_table.step("status") == second
    assert _catalog(old_table.database)["triggers"] == WRITE_BLOCK
    assert old_table.step("swap-back")["rolled_back"] is True


# --- The Management API --------------------------------------------------------

BREAKS_OFF = "[{"


class _RecordedApi(BaseHTTPRequestHandler):
    """Replies in the shapes the real Management API gave on 6 November 2026."""

    replies: ClassVar[dict[str, list[tuple[int, str]]]] = {}
    tokens: ClassVar[list[str]] = []

    def do_POST(self) -> None:
        sql = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["query"]
        self.tokens.append(self.headers["Authorization"])
        status, reply = self.replies[sql].pop(0)
        body = reply.encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body) + (10 if reply == BREAKS_OFF else 0)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_: object) -> None:
        pass


@pytest.fixture
def api() -> Iterator[Callable[[dict], driver.ManagementApi]]:
    recorded = ThreadingHTTPServer(("127.0.0.1", 0), _RecordedApi)
    Thread(target=recorded.serve_forever, daemon=True).start()

    def answering(replies: dict) -> driver.ManagementApi:
        _RecordedApi.replies = {sql: list(answers) for sql, answers in replies.items()}
        connection = driver.ManagementApi("a-project", "a-token")
        connection.url = f"http://127.0.0.1:{recorded.server_port}/"
        return connection

    yield answering
    recorded.shutdown()
    recorded.server_close()


def test_the_driver_reads_each_kind_of_reply_the_api_gives(api) -> None:
    connection = api({
        "an object": [(201, '[{"status": {"prepared": true}}]')],
        "a list": [(201, '[{"to_jsonb": []}]')],
        "a string": [(201, '[{"build_next": "bill_actions_pkey"}]')],
        "a null": [(201, '[{"build_next": null}]')],
        "no rows": [(201, "[]")],
    })

    assert connection.call("an object") == {"prepared": True}
    assert connection.call("a list") == []
    assert connection.run("a string") == "bill_actions_pkey"
    assert connection.run("a null") == ""
    assert connection.run("no rows") == ""
    assert set(_RecordedApi.tokens) == {"Bearer a-token"}


def test_build_through_the_api_stops_when_nothing_is_left(api) -> None:
    connection = api({
        "select bill_action_cleanup.build_next()": [
            (201, '[{"build_next": "bill_actions_pkey"}]'),
            (201, '[{"build_next": "statistics"}]'),
            (201, '[{"build_next": null}]'),
        ],
        "select bill_action_cleanup.status()": [(201, '[{"status": {"built": true}}]')],
    })
    said: list[str] = []

    assert driver.run_step(connection, "build", say=said.append) == {"built": True}
    assert said == ["built bill_actions_pkey", "built statistics"]


def test_build_reports_every_hundredth_of_the_pieces_that_take_many_calls(api) -> None:
    pieces = ["bill_actions_pkey", *(f"fields of 100 actions, {left} left" for left in range(249, -1, -1)),
              "snapshot_times", *(f"snapshot 2026-06-02, {left} left" for left in range(99, -1, -1)), None]
    connection = api({
        "select bill_action_cleanup.build_next()": [(201, json.dumps([{"build_next": piece}])) for piece in pieces],
        "select bill_action_cleanup.status()": [(201, '[{"status": {"built": true}}]')],
    })
    said: list[str] = []

    driver.run_step(connection, "build", say=said.append)

    assert said == ["built bill_actions_pkey", "built fields of 100 actions, 150 left",
                    "built fields of 100 actions, 50 left", "built snapshot_times",
                    "built snapshot 2026-06-02, 0 left"]


def test_an_api_failure_raises_what_the_walk_retries(api) -> None:
    connection = api({
        "refused": [(400, '{"message": "Failed to run sql query: ERROR: 3F000: schema does not exist"}')],
        "broken": [(201, BREAKS_OFF)],
    })

    with pytest.raises(RuntimeError, match="400.*schema does not exist"):
        connection.run("refused")
    with pytest.raises(RuntimeError, match="broke off"):
        connection.run("broken")


# --- The migration -------------------------------------------------------------


def test_the_migration_leaves_a_cleaned_table_alone(old_table) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced")])
    old_table.through_verify()
    old_table.step("swap")
    catalog = _catalog(old_table.database)

    old_table.database.run_file(MIGRATION)

    assert _catalog(old_table.database) == catalog


def test_the_migration_refuses_a_table_still_holding_its_copies(old_table) -> None:
    # Synthetic estimate just above the migration's size guard.
    old_table.database.run(
        "update pg_class set reltuples = 6000000 where oid = 'bills.bill_actions'::regclass"
    )

    with pytest.raises(PsqlError, match="exceeds the size guard of 5000000 rows"):
        old_table.database.run_file(MIGRATION)


def test_the_migration_adds_the_key_to_an_empty_table(old_table) -> None:
    old_table.database.run_file(MIGRATION)

    assert "bill_actions_event_key" in _catalog(old_table.database)["indexes"]


def test_the_migration_counts_a_table_with_no_estimate(old_table) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced"), Copy(OTHER, DAYS[1], "Introduced")])
    old_table.database.run("update pg_class set reltuples = -1 where oid = 'bills.bill_actions'::regclass")

    old_table.database.run_file(MIGRATION)

    assert "bill_actions_event_key" in _catalog(old_table.database)["indexes"]


@pytest.mark.parametrize(("guard", "builds"), [(2, False), (3, True)])
def test_the_migration_counts_up_to_the_guard_when_there_is_no_estimate(old_table, guard, builds) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0] + timedelta(days=day), "Introduced") for day in range(3)])
    old_table.database.run("update pg_class set reltuples = -1 where oid = 'bills.bill_actions'::regclass")
    with_guard = f"set axiom_bills.event_key_row_guard = {guard};\n{MIGRATION.read_text(encoding='utf-8')}"

    if builds:
        old_table.database.run(with_guard)
        assert "bill_actions_event_key" in _catalog(old_table.database)["indexes"]
    else:
        with pytest.raises(PsqlError, match=f"exceeds the size guard of {guard} rows"):
            old_table.database.run(with_guard)


@pytest.mark.parametrize(("guard", "refusal"), [
    ("-1", "event_key_row_guard must be between 0 and"),
    ("9223372036854775807", "event_key_row_guard must be between 0 and"),
    # Never a quiet fall back to the default.
    ("five million", 'invalid input syntax for type bigint: "five million"'),
])
def test_the_migration_refuses_a_guard_it_cannot_count_past(old_table, guard, refusal) -> None:
    with_guard = f"set axiom_bills.event_key_row_guard = '{guard}';\n{MIGRATION.read_text(encoding='utf-8')}"

    with pytest.raises(PsqlError, match=refusal):
        old_table.database.run(with_guard)
    assert "bill_actions_event_key" not in _catalog(old_table.database)["indexes"]


KEY = ("create unique index bill_actions_event_key on bills.bill_actions"
       " (bill_id, occurred_at, md5(action_text), chamber) nulls not distinct")


@pytest.mark.parametrize("setting", [None, "-1", "five million"], ids=["default", "out-of-range", "malformed"])
def test_a_valid_key_ends_the_migration_before_the_guard_and_size_checks(old_table, setting) -> None:
    old_table.database.run(KEY)
    # Synthetic estimate above the guard: a cleaned table can still be large.
    old_table.database.run("update pg_class set reltuples = 6000000 where oid = 'bills.bill_actions'::regclass")
    catalog = _catalog(old_table.database)
    script = MIGRATION.read_text(encoding="utf-8")
    if setting is not None:
        script = f"set axiom_bills.event_key_row_guard = '{setting}';\n{script}"

    old_table.database.run(script)

    assert _catalog(old_table.database) == catalog


@pytest.mark.parametrize(("extra", "refused"), [(0, False), (1, True)], ids=["at-the-guard", "one-past"])
def test_the_count_stays_exact_past_two_to_the_24th(old_table, extra, refused) -> None:
    """A real holds whole numbers exactly only up to 2^24, so put the guard there.

    A view stands in for the table, with the key's columns and no estimate,
    inside a transaction that never commits. At the guard the migration
    reaches the index build, which refuses a view; one row past it, the guard
    refuses.
    """
    guard = 2 ** 24
    script = f"""
        begin;
        alter table bills.bill_actions rename to bill_actions_aside;
        create view bills.bill_actions as
          select null::uuid as bill_id, null::timestamptz as occurred_at, null::text as action_text,
                 null::bills.chamber as chamber
            from generate_series(1, 4096) as a, generate_series(1, 4096) as b
          union all select null, null, null, null from generate_series(1, {extra});
        do $$ begin
          if (select reltuples from pg_class where oid = 'bills.bill_actions'::regclass) >= 0 then
            raise exception 'the stand-in has an estimate';
          end if;
        end $$;
        set local axiom_bills.event_key_row_guard = {guard};
        {MIGRATION.read_text(encoding='utf-8')}
        rollback;
    """

    with pytest.raises(PsqlError) as failure:
        old_table.database.run(script)

    if refused:
        assert f"exceeds the size guard of {guard} rows" in str(failure.value)
    else:
        assert "size guard" not in str(failure.value)
        assert 'cannot create index on relation "bill_actions"' in str(failure.value)
    assert old_table.database.run("select to_regclass('bills.bill_actions_aside')") == ""


@pytest.mark.parametrize(("estimate", "guard", "refused"), [
    (2 ** 54, 2 ** 54 - 1, True),
    (2 ** 54, 2 ** 54, False),
    (2.5, 2, True),
    (2.5, 3, False),
    (2 ** 63, 2 ** 63 - 2, True),
], ids=["one-past-2^54", "at-2^54", "fraction-past", "fraction-under", "2^63"])
def test_the_estimate_compares_exactly_with_any_guard(old_table, estimate, guard, refused) -> None:
    """A double holds whole numbers exactly only up to 2^53, so a guard of
    2^54 - 1 would round up to an estimate of 2^54 and let it through."""
    old_table.database.run(f"update pg_class set reltuples = {estimate} where oid = 'bills.bill_actions'::regclass")
    script = f"set axiom_bills.event_key_row_guard = '{guard}';\n{MIGRATION.read_text(encoding='utf-8')}"

    if refused:
        with pytest.raises(PsqlError, match=f"exceeds the size guard of {guard} rows"):
            old_table.database.run(script)
        assert "bill_actions_event_key" not in _catalog(old_table.database)["indexes"]
    else:
        old_table.database.run(script)
        assert "bill_actions_event_key" in _catalog(old_table.database)["indexes"]


@pytest.mark.parametrize("index", [
    KEY.replace("unique ", ""),
    KEY.replace(", md5(action_text)", ""),
    KEY.replace(", chamber", ""),
    KEY.replace(" nulls not distinct", ""),
    KEY + " where chamber is not null",
], ids=["not-unique", "no-text", "no-chamber", "nulls-distinct", "partial"])
def test_the_migration_refuses_a_same_named_index_that_is_not_the_key(old_table, index) -> None:
    old_table.database.run(index)

    with pytest.raises(PsqlError, match="exists but is not a valid unique key"):
        old_table.database.run_file(MIGRATION)


def test_the_migration_refuses_the_invalid_key_a_failed_concurrent_build_leaves(old_table) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced"), Copy(OTHER, DAYS[0], "Introduced")])
    with pytest.raises(PsqlError, match="could not create unique index"):
        old_table.database.run(KEY.replace("index", "index concurrently", 1))
    assert old_table.database.run(
        "select indisvalid from pg_index where indexrelid = 'bills.bill_actions_event_key'::regclass") == "f"

    with pytest.raises(PsqlError, match="exists but is not a valid unique key"):
        old_table.database.run_file(MIGRATION)


def test_the_migration_fails_on_exact_copies_and_leaves_no_key(old_table) -> None:
    _store(old_table.database, [Copy(OTHER, DAYS[0], "Introduced"), Copy(OTHER, DAYS[0], "Introduced")])
    catalog = _catalog(old_table.database)

    with pytest.raises(PsqlError) as refused:
        old_table.database.run_file(MIGRATION)

    message = str(refused.value)
    assert "holds more than one row for an event: run supabase/manual/bill_action_cleanup.py first" in message
    # Which event, as Postgres says it.
    assert re.search(rf"DETAIL: .*\({OTHER}, .*\) is duplicated", message)
    assert _catalog(old_table.database) == catalog


# --- A real sync after the swap -------------------------------------------------


def test_a_sync_after_the_swap_adds_nothing(
    tmp_path, live_rest, monkeypatch, owner_role,  # noqa: F811 - fixtures
) -> None:
    with monkeypatch.context() as old_code:
        old_code.setattr(supabase_sync, "_sync_actions", _old_sync_actions)
        _ci_run(tmp_path, [_bill(ACTIONS)], "old-first")
        _ci_run(tmp_path, [_bill(ACTIONS)], "old-second")
    assert len(live_rest.actions()) == 2 * len(ACTIONS)
    cleanup = _owned_by_a_plain_role(live_rest.database)
    cleanup.through_verify()
    cleanup.step("swap")
    kept = live_rest.actions()
    assert len(kept) == len(ACTIONS)

    counts = _ci_run(tmp_path, [_bill(ACTIONS)], "after")

    assert counts["bill_actions"] == 0
    assert live_rest.actions() == kept

    fresh = ACTIONS[0].model_copy(update={
        "action_text": "A new action", "occurred_at": datetime(2026, 7, 1, tzinfo=UTC),
    })
    # Until finish, a sync that brings a new action fails and stores no action.
    with pytest.raises(RuntimeError, match="frozen"):
        _ci_run(tmp_path, [_bill([*ACTIONS, fresh])], "too-early")
    assert live_rest.actions() == kept
    cleanup.step("finish")
    counts = _ci_run(tmp_path, [_bill([*ACTIONS, fresh])], "new-action")

    assert counts["bill_actions"] == 1
    assert len(live_rest.actions()) == len(ACTIONS) + 1


def test_a_sync_after_an_abort_stores_new_actions_once_the_key_is_back(
    tmp_path, live_rest, owner_role,  # noqa: F811 - fixtures
) -> None:
    _ci_run(tmp_path, [_bill(ACTIONS)], "before")
    cleanup = _owned_by_a_plain_role(live_rest.database)
    cleanup.through_verify()
    cleanup.step("abort")
    stored = live_rest.actions()
    fresh = ACTIONS[0].model_copy(update={"action_text": "A new action"})

    with pytest.raises(RuntimeError, match="no unique or exclusion constraint"):
        _ci_run(tmp_path, [_bill([*ACTIONS, fresh])], "without-the-key")
    assert live_rest.actions() == stored

    _rebuild_the_unique_index(live_rest.database)
    counts = _ci_run(tmp_path, [_bill([*ACTIONS, fresh])], "with-the-key")

    assert counts["bill_actions"] == 1
    assert len(live_rest.actions()) == len(stored) + 1


@pytest.mark.parametrize("scheme", ["bare", "a2"])
def test_a_sync_after_finish_writes_a_dated_overlap_and_an_unrelated_action(
    tmp_path, live_rest, owner_role, scheme,  # noqa: F811 - fixtures
) -> None:
    def maryland_bill(actions, number="HB1"):
        return _bill(actions, number).model_copy(update={"jurisdiction": "us-md"})

    numbers = ["HB1", "HB2", "HB3"]
    _ci_run(tmp_path, [maryland_bill([], number) for number in numbers], "before", jurisdiction="us-md")
    bill_ids = {
        number: live_rest.database.run(f"select id from bills.bills where number = '{number}'")
        for number in numbers
    }
    bill_id = bill_ids["HB1"]
    action = "Favorable"
    # Bare hashes at a feed's time fold into one undated row per bill; rows under
    # their valid a2 fingerprint keep their times. HB3's passage shows the feed's times.
    copies = [Copy(bill, stamp, action, chamber="lower",
                   fingerprint=None if scheme == "bare" else _dated(stamp, action, "lower"))
              for stamp in STAMPS[:2] for bill in bill_ids.values()]
    passages = [Copy(bill_ids["HB3"], stamp, PASSED, chamber="lower") for stamp in STAMPS[:2]]
    ids = _store(live_rest.database, [*copies, *passages])
    retired_id = ids[len(numbers)]
    live_rest.database.run_file(MIGRATION)
    cleanup = _owned_by_a_plain_role(live_rest.database)
    cleanup.through_verify()
    cleanup.step("swap")
    cleanup.step("finish")

    dated = ACTIONS[0].model_copy(update={
        "action_text": action,
        "occurred_at": STAMPS[1],
        "source_url": "https://example.test/datestamp",
    })
    unrelated = ACTIONS[1]
    bill = maryland_bill([dated, unrelated])
    counts = _ci_run(tmp_path, [bill], "overlap", jurisdiction="us-md")

    [passage] = [row for row in cleanup.actions() if row["action_text"] == PASSED]
    after_sync = [row for row in cleanup.actions() if row != passage]
    if scheme == "bare":
        assert counts["bill_actions"] == 2
        assert len(after_sync) == len(numbers) + 2
    else:
        assert len(after_sync) == 2 * len(numbers) + 1
    overlap = next(row for row in after_sync
                   if row["bill_id"] == bill_id and row["fingerprint"] == _dated(STAMPS[1], action, "lower"))
    # A bare hash's fold leaves the later event to a new row; an a2 row takes the update.
    assert (overlap["id"] == retired_id) is (scheme == "a2")
    assert unrelated.action_text in {row["action_text"] for row in after_sync}
    assert overlap["source_url"] == dated.source_url
    assert _ci_run(tmp_path, [bill], "repeat", jurisdiction="us-md")["bill_actions"] == 0


def test_a_maryland_sync_after_the_swap_adds_nothing(
    tmp_path, live_rest, monkeypatch, owner_role,  # noqa: F811 - fixtures
) -> None:
    def scrape(stamp: str) -> list[Bill]:
        feed = [parse_maryland({**MARYLAND_ROW, "BillNumber": number, "StatusCurrentAsOf": stamp,
                                "PassedByMGA": number != "HB0002"}, "2026", 2026)
                for number in ("HB0001", "HB0002", "SB0001")]
        assert all(bill is not None for bill in feed)
        return feed

    # Simulate three runs of the old sync, each over the whole feed.
    stamps = ["2026-02-04T17:45:08.947", "2026-02-05T09:12:44.103", "2026-02-06T08:01:02.500"]
    feeds = [scrape(stamp) for stamp in stamps]
    with monkeypatch.context() as old_code:
        old_code.setattr(supabase_sync, "_sync_actions", _old_sync_actions)
        for run, feed in enumerate(feeds):
            _ci_run(tmp_path, feed, f"old-{run}", jurisdiction="us-md")
    actions = sum(len(bill.actions) for bill in feeds[0])
    assert len(live_rest.actions()) == len(feeds) * actions
    cleanup = _owned_by_a_plain_role(live_rest.database)
    cleanup.through_verify()
    assert cleanup.step("problems") == []
    cleanup.step("swap")
    kept = live_rest.actions()
    assert len(kept) == actions

    counts = _ci_run(tmp_path, scrape("2026-08-14T09:12:44.103"), "after", jurisdiction="us-md")

    assert counts["bill_actions"] == 0
    assert live_rest.actions() == kept
    snapshots = [r for r in kept if r["action_text"] in (PASSED, MARYLAND_ROW["Status"])]
    assert len(snapshots) == 5
    for snapshot in snapshots:
        assert datetime.fromisoformat(snapshot["occurred_at"]) == datetime(
            2026, 2, 4, 17, 45, 8, 947000, tzinfo=UTC)
        assert snapshot["fingerprint"] == _undated(snapshot["action_text"])

    # A SQLite file kept from before #109 holds bare hashes. Sync refuses it.
    path = tmp_path / "old-2.sqlite"
    with closing(sqlite3.connect(path)) as local, local:
        local.execute("update bill_actions set fingerprint = substr(fingerprint, 4) || 'aaa'")
    with pytest.raises(RuntimeError, match="Nothing was written"):
        supabase_sync.sync(str(path))
    cleanup.step("finish")
    assert live_rest.actions() == kept
