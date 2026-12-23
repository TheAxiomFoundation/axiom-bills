"""A repeat scrape must add no row to bills.bill_actions.

Each CI refresh starts from an empty SQLite that gives every bill a new random
id. The old fingerprint hashed that id, allowing later refreshes to insert
copies of the same action. Maryland uses a snapshot time for synthesized actions.

These properties hold for every input:

- A repeat scrape or sync adds no row and writes no row.
- The local rows don't depend on the order an action's copies arrive in, in
  one write or across several.
- Every distinct action survives. Two chambers' actions are distinct, even at
  one moment and in the same words.
- An action the remote table already holds, in any number of old copies, gains
  no row. A stored row with an a1 or a2 fingerprint holds the action that names,
  even if a database session outside UTC stored its time at another instant (#135).
- An existing row keeps its id, date, text and ingested_at. Its chamber changes
  only when the scrape lists its moment and text, but not in that chamber, and
  only an a2 fingerprint changes with it.
- An undated observation changes no dated row.
- A dated fingerprint depends only on the moment, chamber and text, however the
  time is written, and an undated one only on the text.
- Sync refuses a local database holding fingerprints of an older scheme.
- A sync that stops partway moves no bill's last_scraped_at.
"""

from __future__ import annotations

import itertools
import json
import re
import sqlite3
import time
import uuid
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from axiom_bills._common import db as bills_db
from axiom_bills._common import supabase_sync
from axiom_bills._common.db import action_fingerprint, event_fingerprint, is_undated_fingerprint
from axiom_bills._common.models import (
    Bill,
    BillAction,
    BillKind,
    Chamber,
    NormalizedStatus,
    ScrapeResult,
    Session,
    STATUS_ORDER,
)
from axiom_bills.jurisdictions.us_de.bill.scrape import parse_feed_item
from axiom_bills.jurisdictions.us_ma.bill.scrape import parse_bill as parse_massachusetts
from axiom_bills.jurisdictions.us_md.bill.scrape import parse_bill as parse_maryland
from axiom_bills.jurisdictions.us_or.bill.scrape import parse_measure

from .test_maryland_scraper import ROW as MARYLAND_ROW

SQLITE_MIGRATIONS = Path(__file__).resolve().parents[3] / "db" / "migrations"
EASTERN = ZoneInfo("America/New_York")
PACIFIC = ZoneInfo("America/Los_Angeles")
UTC = timezone.utc


# --- Strategies ------------------------------------------------------------

zones = st.sampled_from([None, UTC, EASTERN, PACIFIC, timezone(timedelta(hours=5, minutes=30))])
moments = st.datetimes(
    min_value=datetime(1990, 1, 1), max_value=datetime(2035, 1, 1), timezones=zones
)
# Postgres text can't hold NUL, and UTF-8 can't hold a lone surrogate.
free_text = st.text(
    st.characters(blacklist_categories=("Cs",), blacklist_characters="\x00"),
    min_size=1,
    max_size=40,
)
# A small pool, so generated actions often share text and need telling apart.
texts = st.sampled_from(["Introduced", "Referred", "Passed", "Signed"]) | free_text
bills = st.sampled_from(
    [
        "11111111-1111-4111-8111-111111111111",
        "22222222-2222-4222-8222-222222222222",
    ]
)
chambers = st.sampled_from([None, "lower", "upper"])
statuses = st.sampled_from([None, "introduced", "signed"])
urls = st.sampled_from([None, "https://example.test/a", "https://example.test/b"])


def _local_row(bill, moment, text, is_undated, chamber, status, url) -> dict:
    return {
        "bill_id": bill.replace("-", "") if bill.startswith("1") else bill,
        "occurred_at": moment.isoformat(),
        "chamber": chamber,
        "action_text": text,
        "normalized_status": status,
        "source_url": url,
        "fingerprint": action_fingerprint(moment, text, chamber, undated=is_undated),
    }


def _respelled(moment: datetime) -> st.SearchStrategy[datetime]:
    """The same instant, written in another zone or with none (read as UTC)."""
    instant = bills_db.action_instant(moment)
    return zones.map(lambda zone: instant.astimezone(zone) if zone else instant.replace(tzinfo=None))


# A few actions that one example's local and stored rows share, so copies of
# one action meet in most examples.
shared_action = st.shared(
    st.lists(st.tuples(bills, moments, texts), min_size=1, max_size=3), key="actions"
).flatmap(st.sampled_from)

local_rows = st.lists(
    st.builds(_local_row, bills, moments, texts, st.booleans(), chambers, statuses, urls)
    # A dated copy names the shared instant, or the one where a shifted row of
    # it sits; an undated one can carry any date.
    | shared_action.flatmap(lambda action: st.booleans().flatmap(lambda is_undated: st.builds(
        _local_row, st.just(action[0]),
        moments if is_undated else st.sampled_from([0, 0, 5]).flatmap(
            lambda hours: _respelled(bills_db.action_instant(action[1]) + timedelta(hours=hours))),
        st.just(action[2]), st.just(is_undated), chambers, statuses, urls))),
    max_size=12,
)


def _stored_row(bill, moment, text, chamber, status, url, scheme, bare_hash, ingested_hours) -> dict:
    """A remote row: any bare hash and any number of copies from before #109, an
    a1 fingerprint from then until this scheme, and a dated or undated one
    since. A shifted one was sent without a zone to a session five hours behind
    UTC, so its time sits five hours later than the one its fingerprint names."""
    fingerprint = (bare_hash if scheme == "bare"
                   else event_fingerprint(moment, text) if scheme in ("event", "shifted")
                   else action_fingerprint(moment, text, chamber, undated=scheme == "undated"))
    stored_at = bills_db.action_instant(moment) + timedelta(hours=5 if scheme == "shifted" else 0)
    return {
        "id": str(uuid.uuid4()),
        "bill_id": bill,
        "occurred_at": stored_at.isoformat(),
        "chamber": chamber,
        "action_text": text,
        "normalized_status": status,
        "source_url": url,
        "fingerprint": fingerprint,
        "ingested_at": (datetime(2026, 6, 1, tzinfo=UTC) + timedelta(hours=ingested_hours)).isoformat(),
    }


schemes = st.sampled_from(["bare", "bare", "event", "dated", "undated", "shifted"])
bare_hashes = st.text("0123456789abcdef", min_size=64, max_size=64)
stored_rows = st.lists(
    st.builds(_stored_row, bills, moments, texts, chambers, statuses, urls, schemes, bare_hashes,
              st.integers(0, 2000))
    | shared_action.flatmap(lambda action: st.builds(
        _stored_row, st.just(action[0]), _respelled(action[1]), st.just(action[2]), chambers, statuses,
        urls, schemes, bare_hashes, st.integers(0, 2000))),
    max_size=20,
    unique_by=lambda row: (row["bill_id"], row["fingerprint"]),
)


def _apply(remote: list[dict], writes: list[dict]) -> list[dict]:
    """The sync's inserts and updates, in plain Python."""
    rows = [dict(row) for row in remote]
    for write in writes:
        write = dict(write)
        bill, stored = supabase_sync._bill_key(write["bill_id"]), write.pop("stored_fingerprint", None)
        if stored is None:
            rows.append({"id": str(uuid.uuid4()), "ingested_at": "2026-11-06T00:00:00+00:00", **write})
        else:
            [row] = [row for row in rows
                     if (supabase_sync._bill_key(row["bill_id"]), row["fingerprint"]) == (bill, stored)]
            row.update(write)
    keys = [(supabase_sync._bill_key(row["bill_id"]), row["fingerprint"]) for row in rows]
    assert len(keys) == len(set(keys))
    return rows


def _dated_key(row: dict) -> tuple[str, str]:
    """The bill, moment and text a row stands for: those an a1 fingerprint names,
    or else the row's own. Shifted rows of these tests all hold an a1 one."""
    fingerprint = row["fingerprint"] if row["fingerprint"].startswith("a1:") else event_fingerprint(
        supabase_sync._instant(row["occurred_at"]), row["action_text"])
    return supabase_sync._bill_key(row["bill_id"]), fingerprint


def _chambers_by_event(rows: Iterable[dict]) -> dict[tuple[str, str], set[str | None]]:
    found: dict[tuple[str, str], set[str | None]] = {}
    for row in rows:
        found.setdefault(_dated_key(row), set()).add(row["chamber"])
    return found


def _text_key(row: dict) -> tuple[str, str]:
    """The undated action a row counts as."""
    return supabase_sync._bill_key(row["bill_id"]), row["action_text"]


# --- The fingerprint -------------------------------------------------------


@given(moment=moments, text=texts, chamber=chambers)
def test_a_fingerprint_ignores_how_the_time_is_written(moment, text, chamber) -> None:
    fingerprint = action_fingerprint(moment, text, chamber)
    in_utc = bills_db.action_instant(moment)
    assert action_fingerprint(in_utc, text, chamber) == fingerprint
    assert action_fingerprint(in_utc.astimezone(EASTERN), text, chamber) == fingerprint
    assert action_fingerprint(in_utc.replace(tzinfo=None), text, chamber) == fingerprint


@given(moment=moments, text=texts, chamber=st.sampled_from([None, *Chamber]))
def test_a_fingerprint_survives_the_sqlite_round_trip(moment, text, chamber) -> None:
    stored = datetime.fromisoformat(moment.isoformat())
    in_sqlite = chamber.value if chamber else None
    assert action_fingerprint(stored, text, in_sqlite) == action_fingerprint(moment, text, chamber)


dated_actions = st.tuples(moments, texts, chambers)


@given(a=dated_actions, b=dated_actions, shared=st.sets(st.sampled_from([0, 1, 2])))
def test_a_fingerprint_tells_distinct_actions_apart(a, b, shared) -> None:
    # Random draws rarely agree on a moment, so copy some of a's fields over.
    b = tuple((a if index in shared else b)[index] for index in range(3))
    same_moment = bills_db.action_instant(a[0]) == bills_db.action_instant(b[0])
    assert (action_fingerprint(*a) == action_fingerprint(*b)) == (same_moment and a[1:] == b[1:])


@pytest.mark.parametrize("text", ["lower\nPassed", "\nPassed"])
def test_a_text_that_starts_like_a_chamber_is_not_one(text) -> None:
    moment = datetime(2026, 6, 1, tzinfo=UTC)
    names = {action_fingerprint(moment, spelled, chamber)
             for spelled, chamber in ((text, None), ("Passed", "lower"), ("Passed", None))}
    assert len(names) == 3


@given(a=dated_actions, b=dated_actions)
def test_an_undated_fingerprint_goes_by_the_text_alone(a, b) -> None:
    (moment, text, chamber), (other_moment, _, other_chamber) = a, b
    undated = action_fingerprint(moment, text, chamber, undated=True)
    assert undated == action_fingerprint(other_moment, text, other_chamber, undated=True)
    assert is_undated_fingerprint(undated)
    assert not is_undated_fingerprint(action_fingerprint(moment, text, chamber))


@given(moment=moments, text=texts, chamber=chambers)
def test_a_fingerprint_never_matches_one_of_another_scheme(moment, text, chamber) -> None:
    assert len({action_fingerprint(moment, text, chamber), event_fingerprint(moment, text),
                action_fingerprint(moment, text, chamber, undated=True)}) == 3


# --- Writing to SQLite -----------------------------------------------------


def _local_actions_table() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript((SQLITE_MIGRATIONS / "001_init.sql").read_text())
    # These tests hold actions without a parent bill.
    conn.execute("PRAGMA foreign_keys = OFF")
    return conn


actions = st.lists(
    st.builds(
        BillAction,
        occurred_at=moments,
        action_text=texts,
        undated=st.booleans(),
        chamber=st.sampled_from([None, Chamber.LOWER, Chamber.UPPER]),
        source_url=urls,
    ),
    max_size=12,
)


# A busy machine can take longer than Hypothesis's default limits to draw these
# inputs or write them to SQLite, and these properties say nothing about speed.
unhurried = settings(deadline=None, suppress_health_check=[HealthCheck.too_slow])


@unhurried
@given(scraped=actions)
def test_writing_a_bill_twice_adds_nothing_and_loses_nothing(scraped) -> None:
    conn = _local_actions_table()
    first = bills_db._insert_actions(conn, "bill", scraped)
    changes = conn.total_changes
    second = bills_db._insert_actions(conn, "bill", scraped)
    stored = conn.execute("SELECT fingerprint FROM bill_actions").fetchall()
    distinct = {
        action_fingerprint(a.occurred_at, a.action_text, a.chamber, undated=a.undated) for a in scraped
    }

    assert second == 0
    # The same scrape again updates no row either.
    assert conn.total_changes == changes
    assert first == len(stored) == len(distinct)
    assert {row["fingerprint"] for row in stored} == distinct


def _respelled_copy(action: tuple, data: st.DataObject) -> BillAction:
    bill_moment, text, undated = action
    return BillAction(
        occurred_at=data.draw(moments if undated else _respelled(bill_moment)),
        action_text=text,
        undated=undated,
        chamber=data.draw(st.sampled_from([None, Chamber.LOWER, Chamber.UPPER])),
        # Spelling and STATUS_ORDER rank these differently.
        normalized_status=data.draw(st.sampled_from([None, NormalizedStatus.INTRODUCED,
                                                     NormalizedStatus.IN_COMMITTEE,
                                                     NormalizedStatus.ENACTED])),
        # The text "None" must not tie with a missing URL.
        source_url=data.draw(st.sampled_from([None, "None", "https://example.test/a"])),
    )


def _local_actions(*writes: list[BillAction]) -> list[tuple]:
    conn = _local_actions_table()
    for scraped in writes:
        bills_db._insert_actions(conn, "bill", scraped)
    # A bill's fingerprints are unique, so they order its rows without comparing
    # a missing chamber or status with a present one.
    return [tuple(row) for row in conn.execute(
        "SELECT occurred_at, chamber, action_text, normalized_status, source_url, fingerprint"
        " FROM bill_actions ORDER BY fingerprint"
    )]


@unhurried
@given(
    actions_seen=st.lists(st.tuples(moments, st.sampled_from(["Referred", "Passed"]), st.booleans()),
                          min_size=1, max_size=3),
    data=st.data(),
)
def test_the_order_copies_arrive_in_changes_no_local_row(actions_seen, data) -> None:
    scraped = [_respelled_copy(data.draw(st.sampled_from(actions_seen)), data)
               for _ in range(data.draw(st.integers(1, 8)))]
    shuffled = data.draw(st.permutations(scraped))
    cut = data.draw(st.integers(0, len(shuffled)))

    once = _local_actions(scraped)

    assert _local_actions(shuffled) == once
    assert _local_actions(shuffled[:cut], shuffled[cut:]) == once


@pytest.mark.parametrize("chambers", itertools.combinations([None, *Chamber], 2),
                         ids=lambda pair: "-and-".join(c.value if c else "none" for c in pair))
def test_each_chamber_keeps_its_own_row_for_the_same_words_at_one_instant(chambers) -> None:
    copies = [BillAction(occurred_at=datetime(2026, 6, 1, tzinfo=UTC), action_text="Passed", chamber=chamber)
              for chamber in chambers]

    once = _local_actions(copies)

    assert {chamber for _, chamber, *_ in once} == {c.value if c else None for c in chambers}
    assert _local_actions(copies[::-1]) == _local_actions([copies[0]], [copies[1]]) == once


@pytest.mark.parametrize("fingerprint", ["f" * 64, "a1:" + "f" * 64], ids=["bare", "a1"])
def test_a_replay_over_an_older_fingerprint_keeps_that_row(fingerprint) -> None:
    """In a file kept from before the schemes, a row under an older hash stands for
    the dated action at its moment, chamber and text, however a scrape writes the time."""
    moment = datetime(2026, 3, 1, 17, tzinfo=UTC)
    conn = _local_actions_table()
    bills_db._insert_actions(conn, "bill", [
        BillAction(occurred_at=moment, action_text="Referred", chamber=Chamber.LOWER)])
    conn.execute("UPDATE bill_actions SET fingerprint = ?", (fingerprint,))
    (kept,) = conn.execute("SELECT id FROM bill_actions").fetchone()
    others = [(moment + timedelta(days=1), Chamber.LOWER), (moment, Chamber.UPPER)]

    added = bills_db._insert_actions(conn, "bill", [
        BillAction(occurred_at=moment.astimezone(EASTERN), action_text="Referred", chamber=Chamber.LOWER,
                   source_url="https://example.test/a"),
        *(BillAction(occurred_at=when, action_text="Referred", chamber=chamber) for when, chamber in others),
    ])

    older, *newer = conn.execute("SELECT id, source_url, fingerprint FROM bill_actions ORDER BY rowid")
    assert added == 2
    assert tuple(older) == (kept, "https://example.test/a", fingerprint)
    assert [row["fingerprint"] for row in newer] == [
        action_fingerprint(when, "Referred", chamber) for when, chamber in others]


def test_two_spellings_of_one_instant_keep_one_row_in_either_order() -> None:
    copies = [
        BillAction(occurred_at=datetime(2026, 3, 1, 17, tzinfo=UTC), action_text="Referred",
                   chamber=Chamber.LOWER, source_url="https://example.test/a"),
        BillAction(occurred_at=datetime(2026, 3, 1, 12, tzinfo=timezone(timedelta(hours=-5))),
                   action_text="Referred", chamber=Chamber.LOWER, source_url="https://example.test/b"),
    ]
    forward, reverse = _local_actions(copies), _local_actions(copies[::-1])

    assert forward == reverse
    [(_, _, _, _, source_url, _)] = forward
    assert source_url == "https://example.test/b"


def test_an_undated_local_row_keeps_the_first_date_seen() -> None:
    seen = [BillAction(occurred_at=datetime(2026, 6, day, tzinfo=UTC), action_text="Passed", undated=True,
                       source_url=url)
            for day, url in ((2, "https://example.test/b"), (1, None), (3, "https://example.test/a"))]

    [(occurred_at, _, _, _, source_url, _)] = _local_actions(*([action] for action in seen))

    assert occurred_at == "2026-06-01T00:00:00+00:00"
    assert source_url == "https://example.test/b"


def test_a_null_and_the_text_none_pick_the_same_local_row_in_either_order() -> None:
    moment = "2026-06-01T00:00:00+00:00"
    empty = _scraped(moment, source_url=None)
    text = _scraped(moment, source_url="None")

    plans = [supabase_sync._action_changes(rows, []) for rows in ([empty, text], [text, empty])]

    assert plans[0] == plans[1]
    assert [write["source_url"] for write in plans[0]] == ["None"]


def test_a_null_and_the_text_none_keep_one_local_row_in_either_order() -> None:
    """SQLite ranks a missing URL below the text "None", so neither arrival
    order nor the split into writes decides which copy's URL stays."""
    copies = [BillAction(occurred_at=datetime(2026, 6, 1, tzinfo=UTC), action_text="Referred", source_url=url)
              for url in (None, "None")]

    kept = {tuple(_local_actions(order)) for order in (copies, copies[::-1])} | {
        tuple(_local_actions(*([copy] for copy in order))) for order in (copies, copies[::-1])}

    [[(_, _, _, _, source_url, _)]] = kept
    assert source_url == "None"


# Each pair's first status ranks further by STATUS_ORDER, while its spelling,
# or its place in the enum, would put the second first.
FURTHER_THEN_EARLIER = [
    (NormalizedStatus.ENACTED, NormalizedStatus.IN_COMMITTEE),
    (NormalizedStatus.ENACTED, NormalizedStatus.FAILED),
    (NormalizedStatus.SIGNED, NormalizedStatus.VETOED),
    (NormalizedStatus.INTRODUCED, NormalizedStatus.UNKNOWN),
]


@pytest.mark.parametrize("statuses", FURTHER_THEN_EARLIER, ids=lambda pair: "-over-".join(s.value for s in pair))
@pytest.mark.parametrize("chambers", [(Chamber.LOWER, Chamber.LOWER), (Chamber.LOWER, Chamber.UPPER),
                                      (Chamber.UPPER, Chamber.LOWER)])
@pytest.mark.parametrize("further_first", [True, False])
@pytest.mark.parametrize("writes", [1, 2])
def test_a_copy_at_an_earlier_stage_never_moves_the_bill_back(tmp_path, statuses, chambers, further_first,
                                                             writes) -> None:
    """Nor does the other chamber's action in the same words, which keeps its own status."""
    moment = datetime(2026, 4, 1, 12, tzinfo=UTC)
    further, earlier = (
        BillAction(occurred_at=moment, action_text="Chapter 12", chamber=chamber, normalized_status=status)
        for chamber, status in zip(chambers, statuses)
    )
    copies = [further, earlier] if further_first else [earlier, further]
    path = _scrape_db(tmp_path, [_bill(copies if writes == 1 else copies[:1])], "local", "us-zz")
    if writes == 2:
        bills_db.write(ScrapeResult(jurisdiction="us-zz", session=Session(name="2026"),
                                    bills=[_bill(copies[1:])]), db_path=str(path))

    with closing(sqlite3.connect(path)) as conn:
        stored = conn.execute("SELECT normalized_status, chamber FROM bill_actions").fetchall()
        [(bill_status,)] = conn.execute("SELECT current_status FROM bills").fetchall()

    kept = zip(statuses, chambers) if len(set(chambers)) == 2 else [(statuses[0], chambers[0])]
    assert sorted(stored) == sorted((status.value, chamber.value) for status, chamber in kept)
    assert bill_status == statuses[0].value


def _furthest(statuses: list[NormalizedStatus | None]) -> str | None:
    known = [status for status in statuses if status is not None]
    return max(known, key=STATUS_ORDER.__getitem__).value if known else None


def test_copies_keep_the_furthest_status_by_status_order_for_every_pair() -> None:
    moment = datetime(2026, 4, 1, 12, tzinfo=UTC)
    for pair in itertools.product([None, *NormalizedStatus], repeat=2):
        copies = [BillAction(occurred_at=moment, action_text="Chapter 12", normalized_status=status)
                  for status in pair]
        rows = [_scraped(moment.isoformat(), "Chapter 12", normalized_status=status and status.value)
                for status in pair]
        for writes in ([copies], [copies[:1], copies[1:]]):
            [(_, _, _, stored, _, _)] = _local_actions(*writes)
            assert stored == _furthest(list(pair)), pair
        [write] = supabase_sync._action_changes(rows, [])
        assert write["normalized_status"] == _furthest(list(pair)), pair


def test_a_status_ranks_the_same_as_its_enum_member() -> None:
    for status in NormalizedStatus:
        assert bills_db._status_rank(status) == bills_db._status_rank(status.value)


def test_the_sync_plan_keeps_the_furthest_status_among_copies() -> None:
    moment = "2026-04-01T12:00:00+00:00"
    copies = [_scraped(moment, "Chapter 12", source_url=url, normalized_status=status)
              for url, status in (("https://example.test/a", "enacted"),
                                  ("https://example.test/b", "in_committee"))]

    plans = [supabase_sync._action_changes(rows, []) for rows in (copies, copies[::-1])]

    assert plans[0] == plans[1]
    assert [(write["normalized_status"], write["source_url"]) for write in plans[0]] == [
        ("enacted", "https://example.test/a")]


# --- The sync's plan -------------------------------------------------------


@unhurried
@given(local=local_rows, remote=stored_rows)
def test_a_repeat_sync_writes_nothing(local, remote) -> None:
    after_first = _apply(remote, supabase_sync._action_changes(local, remote))
    assert supabase_sync._action_changes(local, after_first) == []


@unhurried
@given(local=local_rows, remote=stored_rows)
def test_every_distinct_action_survives(local, remote) -> None:
    after = _apply(remote, supabase_sync._action_changes(local, remote))
    stored_chambers = _chambers_by_event(after)
    stored_texts = {_text_key(row) for row in after}
    for row in local:
        if is_undated_fingerprint(row["fingerprint"]):
            assert _text_key(row) in stored_texts
        else:
            assert row["chamber"] in stored_chambers[_dated_key(row)]


@unhurried
@given(local=local_rows, remote=stored_rows)
def test_an_action_already_stored_gains_no_row(local, remote) -> None:
    dated = [row for row in local if not is_undated_fingerprint(row["fingerprint"])]
    undated = [row for row in local if is_undated_fingerprint(row["fingerprint"])]
    stored = _chambers_by_event(remote)
    # A chamber no row has is new, unless a row has one the scrape doesn't name.
    new = sum(max(0, len(listed - held) - len(held - listed))
              for event, listed in _chambers_by_event(dated).items()
              for held in [stored.get(event, set())])
    new += len({_text_key(row) for row in undated} - {_text_key(row) for row in [*remote, *dated]})

    after = _apply(remote, supabase_sync._action_changes(local, remote))

    assert len(after) == len(remote) + new


@unhurried
@given(local=local_rows, remote=stored_rows)
def test_a_stored_row_keeps_its_identity(local, remote) -> None:
    after = _apply(remote, supabase_sync._action_changes(local, remote))
    for before, now in zip(remote, after):
        for column in ("id", "occurred_at", "action_text", "ingested_at"):
            assert now[column] == before[column]
        if before["fingerprint"].startswith("a2:"):
            assert now["fingerprint"] == action_fingerprint(
                datetime.fromisoformat(now["occurred_at"]), now["action_text"], now["chamber"])
        else:
            assert now["fingerprint"] == before["fingerprint"]


@unhurried
@given(local=local_rows, remote=stored_rows)
def test_a_stored_action_leaves_its_chamber_only_for_one_the_scrape_gives_it(local, remote) -> None:
    listed = _chambers_by_event(row for row in local if not is_undated_fingerprint(row["fingerprint"]))
    held = _chambers_by_event(remote)
    after = _apply(remote, supabase_sync._action_changes(local, remote))
    for before, now in zip(remote, after):
        if now["chamber"] == before["chamber"] or is_undated_fingerprint(before["fingerprint"]):
            continue
        event = _dated_key(before)
        assert before["chamber"] not in listed[event]
        assert now["chamber"] in listed[event] - held[event]


@unhurried
@given(local=local_rows, remote=stored_rows)
def test_an_undated_observation_changes_no_dated_row(local, remote) -> None:
    dated = {_dated_key(row) for row in local if not is_undated_fingerprint(row["fingerprint"])}
    after = _apply(remote, supabase_sync._action_changes(local, remote))
    for before, now in zip(remote, after):
        if now != before and not is_undated_fingerprint(before["fingerprint"]):
            assert _dated_key(before) in dated


@unhurried
@given(local=local_rows, remote=stored_rows)
def test_a_dated_action_changes_the_surest_copy_of_it(local, remote) -> None:
    """A row on a current scheme, before one named by its moment and text, before
    one under a hash that names nothing."""
    def sureness(row: dict) -> int:
        return next((rank for rank, schemes in enumerate((("a2:", "u1:"), ("a1:",)))
                     if row["fingerprint"].startswith(schemes)), 2)

    undated = {_text_key(row) for row in local if is_undated_fingerprint(row["fingerprint"])}
    after = _apply(remote, supabase_sync._action_changes(local, remote))
    for before, now in zip(remote, after):
        # An undated action's own change goes to the first date seen.
        if now == before or (is_undated_fingerprint(before["fingerprint"]) and _text_key(before) in undated):
            continue
        copies = [row for row in remote
                  if (_dated_key(row), row["chamber"]) == (_dated_key(before), before["chamber"])]
        assert sureness(before) == min(map(sureness, copies))


@unhurried
@given(local=local_rows, remote=stored_rows, data=st.data())
def test_row_order_changes_nothing(local, remote, data) -> None:
    shuffled_local = data.draw(st.permutations(local))
    shuffled_remote = data.draw(st.permutations(remote))

    def key(write: dict) -> tuple:
        return write["bill_id"], write["fingerprint"]

    assert sorted(supabase_sync._action_changes(shuffled_local, shuffled_remote), key=key) == sorted(
        supabase_sync._action_changes(local, remote), key=key
    )


@unhurried
@given(local=local_rows, data=st.data())
def test_local_order_changes_nothing_before_anything_is_stored(local, data) -> None:
    # With nothing stored, an undated action's first date and metadata reach
    # the plan, so the order its copies arrive in would show.
    shuffled = data.draw(st.permutations(local))

    def key(write: dict) -> tuple:
        return write["bill_id"], write["fingerprint"]

    assert sorted(supabase_sync._action_changes(shuffled, []), key=key) == sorted(
        supabase_sync._action_changes(local, []), key=key
    )


@unhurried
@given(local=local_rows, remote=stored_rows)
def test_no_upsert_hits_one_row_twice(local, remote) -> None:
    """Postgres refuses ON CONFLICT DO UPDATE on one row twice in a statement."""
    writes = supabase_sync._action_changes(local, remote)
    for fingerprint in ("fingerprint", "stored_fingerprint"):
        keys = [(supabase_sync._bill_key(w["bill_id"]), w[fingerprint]) for w in writes if w[fingerprint]]
        assert len(keys) == len(set(keys))


BILL = "11111111-1111-4111-8111-111111111111"


def _stored(moment: str, text: str = "Passed", fingerprint: str = "f" * 64,
            ingested_at: str = "2026-06-02T00:00:00+00:00", **columns) -> dict:
    return {
        "bill_id": BILL,
        "occurred_at": moment,
        "chamber": None,
        "action_text": text,
        "normalized_status": None,
        "source_url": None,
        "fingerprint": fingerprint,
        "ingested_at": ingested_at,
        **columns,
    }


def _scraped(moment: str, text: str = "Passed", *, undated: bool = False, chamber: str | None = None,
             **columns) -> dict:
    return {
        "bill_id": BILL,
        "occurred_at": moment,
        "chamber": chamber,
        "action_text": text,
        "normalized_status": None,
        "source_url": None,
        "fingerprint": action_fingerprint(datetime.fromisoformat(moment), text, chamber, undated=undated),
        **columns,
    }


def _event_name(moment: str, text: str = "Passed") -> str:
    """The a1 fingerprint main's sync stored from #109 on, which leaves the chamber out."""
    return event_fingerprint(datetime.fromisoformat(moment), text)


def test_competing_copies_pick_the_same_fingerprint_in_either_order() -> None:
    moment = "2026-06-01T00:00:00+00:00"
    first = _stored(moment, fingerprint="a" * 64)
    second = _stored(moment, fingerprint="b" * 64)

    local = _scraped(moment, chamber="lower")
    for copies in ([first, second], [second, first]):
        [write] = supabase_sync._action_changes([local], copies)
        assert write["fingerprint"] == first["fingerprint"]


def test_two_local_copies_of_an_action_pick_the_same_row_in_either_order() -> None:
    moment = "2026-06-01T00:00:00+00:00"
    for undated in (False, True):
        older = _scraped(moment, undated=undated, source_url="https://example.test/a")
        newer = _scraped("2026-06-02T00:00:00+00:00" if undated else moment, undated=undated,
                         source_url="https://example.test/b", bill_id=BILL.replace("-", ""))
        plans = [supabase_sync._action_changes(rows, []) for rows in ([older, newer], [newer, older])]
        assert plans[0] == plans[1]
        [write] = plans[0]
        assert write["occurred_at"] == datetime.fromisoformat(moment).isoformat()
        assert write["source_url"] == "https://example.test/b"


@pytest.mark.parametrize("undated", [False, True], ids=["dated", "undated"])
@pytest.mark.parametrize("stored", [False, True], ids=["new", "stored"])
def test_three_local_copies_of_an_action_pick_the_same_row_in_any_order(undated, stored) -> None:
    first = "2026-06-01T00:00:00+00:00"
    copies = [
        _scraped(f"2026-06-0{day}T00:00:00+00:00" if undated else first, undated=undated, source_url=url,
                 bill_id=BILL if day % 2 else BILL.replace("-", ""))
        for day, url in ((1, "https://example.test/a"), (3, "https://example.test/c"),
                         (2, "https://example.test/b"))
    ]
    # A stored undated row keeps the date it was first seen; a dated one, its own.
    stored_at = "2026-05-01T00:00:00+00:00" if undated else first
    remote = [_stored(stored_at, fingerprint=copies[0]["fingerprint"])] if stored else []

    plans = [supabase_sync._action_changes(list(order), remote) for order in itertools.permutations(copies)]

    assert all(plan == plans[0] for plan in plans)
    [write] = plans[0]
    assert write["source_url"] == "https://example.test/c"
    assert write["fingerprint"] == copies[0]["fingerprint"]
    assert write["occurred_at"] == (stored_at if stored else datetime.fromisoformat(first).isoformat())


def test_a_change_goes_to_the_latest_copy_of_an_old_action() -> None:
    remote = [
        _stored("2026-03-01T00:00:00+00:00", fingerprint="a" * 64,
                ingested_at="2026-06-02T00:00:00+00:00"),
        _stored("2026-03-01T00:00:00+00:00", fingerprint="b" * 64,
                ingested_at="2026-08-13T00:00:00+00:00"),
    ]
    writes = supabase_sync._action_changes(
        [_scraped("2026-03-01T00:00:00", source_url="https://example.test/new")], remote)
    assert [w["fingerprint"] for w in writes] == ["b" * 64]
    assert writes[0]["source_url"] == "https://example.test/new"
    assert "id" not in writes[0] and "ingested_at" not in writes[0]


def test_a_change_goes_to_the_surest_copy_over_later_ones() -> None:
    moment = "2026-03-01T00:00:00+00:00"
    scraped = _scraped(moment, source_url="https://example.test/new")
    surest_first = [
        _stored(moment, fingerprint=fingerprint, ingested_at=f"2026-0{month}-01T00:00:00+00:00")
        for month, fingerprint in ((6, scraped["fingerprint"]), (7, _event_name(moment)),
                                   (8, "b" * 64))
    ]
    for start in range(3):
        for order in itertools.permutations(surest_first[start:]):
            [write] = supabase_sync._action_changes([scraped], list(order))
            assert write["stored_fingerprint"] == surest_first[start]["fingerprint"]
            assert write["fingerprint"] == write["stored_fingerprint"]


@pytest.mark.parametrize("name", [_event_name, lambda moment: _scraped(moment)["fingerprint"]],
                         ids=["a1", "a2"])
@pytest.mark.parametrize("hours", [-5, 5.5], ids=["west-of-utc", "east-of-utc"])
def test_a_row_stored_at_a_shifted_time_stands_only_for_its_own_action(hours, name) -> None:
    """A database session outside UTC stored a zone-less time at another moment
    (#135). A different action with the same text may belong at that moment."""
    named = "2026-03-01T00:00:00+00:00"
    landed = (datetime.fromisoformat(named) - timedelta(hours=hours)).isoformat()
    shifted = _stored(landed, fingerprint=name(named))

    assert supabase_sync._action_changes([_scraped(named)], [shifted]) == []
    [write] = supabase_sync._action_changes([_scraped(named), _scraped(landed)], [shifted])

    assert (write["fingerprint"], write["occurred_at"]) == (_scraped(landed)["fingerprint"], landed)


# The chambers a scrape lists at one moment, those stored there, the chamber each
# stored row ends with, and how many rows the sync adds.
CHAMBERS_AT_ONE_MOMENT = [
    ("both-over-both", {"lower", "upper"}, ["lower", "upper"], ["lower", "upper"], 0),
    ("a-second-chamber", {"lower", "upper"}, ["lower"], ["lower"], 1),
    ("a-second-chamber-of-its-own", {None, "lower"}, ["lower"], ["lower"], 1),
    ("one-of-two", {"lower"}, ["lower", "upper"], ["lower", "upper"], 0),
    ("corrected", {"upper"}, ["lower"], ["upper"], 0),
    ("gained", {"upper"}, [None], ["upper"], 0),
    ("lost", {None}, ["lower"], [None], 0),
    ("gained-by-the-first-of-two", {"lower", "upper"}, [None], ["lower"], 1),
    ("gained-before-corrected", {"upper"}, ["joint", None], ["joint", "upper"], 0),
    ("corrected-beside-its-own", {"lower", "upper"}, ["lower", "joint"], ["lower", "upper"], 0),
]


@pytest.mark.parametrize(("listed", "stored", "ends", "added", "scheme"), [
    pytest.param(*case, scheme, id=f"{name}-{scheme}")
    for name, *case in CHAMBERS_AT_ONE_MOMENT for scheme in ("bare", "a1", "a2")
    # An a1 fingerprint leaves the chamber out, so a bill holds one of them at most.
    if scheme != "a1" or len(case[1]) == 1
])
def test_each_chamber_a_scrape_lists_has_its_own_row(listed, stored, ends, added, scheme) -> None:
    moment = "2026-03-01T00:00:00+00:00"
    remote = [_stored(moment, chamber=chamber, fingerprint={
        "bare": str(index) * 64, "a1": _event_name(moment),
        "a2": _scraped(moment, chamber=chamber)["fingerprint"]}[scheme]) for index, chamber in enumerate(stored)]
    local = [_scraped(moment, chamber=chamber) for chamber in listed]

    after = _apply(remote, supabase_sync._action_changes(local, remote))

    assert [row["chamber"] for row in after[:len(remote)]] == ends
    assert len(after) == len(remote) + added
    assert listed <= {row["chamber"] for row in after}
    for before, now in zip(remote, after):
        assert now["fingerprint"] == (_scraped(moment, chamber=now["chamber"])["fingerprint"]
                                      if scheme == "a2" else before["fingerprint"])
    assert supabase_sync._action_changes(local, after) == []


def test_a_time_in_another_zone_finds_the_stored_row() -> None:
    remote = [_stored("2026-03-01T18:00:00.1+00:00")]
    scraped = _scraped("2026-03-01T13:00:00.100000-05:00")
    assert supabase_sync._action_changes([scraped], remote) == []


def test_an_undated_action_keeps_the_first_date_seen() -> None:
    stored = _apply([], [_scraped("2026-06-02T11:25:06.1+00:00", undated=True)])[0]
    scraped = _scraped("2026-11-06T09:00:00.5+00:00", undated=True, chamber="lower")
    [write] = supabase_sync._action_changes([scraped], [stored])
    assert write["fingerprint"] == stored["fingerprint"]
    assert write["occurred_at"] == "2026-06-02T11:25:06.1+00:00"
    assert write["chamber"] == "lower"


def test_old_copies_of_an_undated_action_count_as_stored_and_keep_their_metadata() -> None:
    remote = [
        _stored("2026-06-02T11:25:06.1+00:00", fingerprint="a" * 64),
        _stored("2026-08-13T10:15:09.03+00:00", fingerprint="b" * 64),
    ]
    scraped = _scraped("2026-11-06T09:00:00.5+00:00", undated=True, chamber="lower")
    assert supabase_sync._action_changes([scraped], remote) == []


def test_an_undated_location_leaves_a_dated_history_entry_alone() -> None:
    # Oregon: a dated history entry, then a partial feed with the same location
    # and no ModifiedDate.
    text = "In Senate Committee"
    dated = _apply([], [_scraped("2026-03-05T16:54:28+00:00", text, chamber="upper")])
    later = _scraped("2026-03-09T12:00:00+00:00", text, undated=True, chamber="lower")
    assert supabase_sync._action_changes([later], dated) == []


def test_a_new_undated_action_gets_one_row_under_any_later_date() -> None:
    first = [_scraped("2026-06-02T11:25:06.1+00:00", undated=True)]
    remote = _apply([], supabase_sync._action_changes(first, []))
    assert len(remote) == 1
    later = [_scraped("2026-08-13T10:15:09.03+00:00", undated=True)]
    assert supabase_sync._action_changes(later, remote) == []


def test_a_real_date_speaks_for_an_undated_action_with_the_same_text() -> None:
    both = [
        _scraped("2026-03-01T00:00:00+00:00", chamber="lower"),
        _scraped("2026-08-13T10:15:09.03+00:00", undated=True, chamber="upper"),
    ]
    remote = _apply([], supabase_sync._action_changes(both, []))
    assert [row["occurred_at"] for row in remote] == ["2026-03-01T00:00:00+00:00"]
    assert remote[0]["chamber"] == "lower"
    assert supabase_sync._action_changes(both, remote) == []


def test_a_local_database_with_old_fingerprints_collapses() -> None:
    old = _scraped("2026-03-01T00:00:00+00:00", fingerprint="c" * 64)
    new = _scraped("2026-03-01T00:00:00+00:00")
    writes = supabase_sync._action_changes([old, new], [])
    assert [w["fingerprint"] for w in writes] == [new["fingerprint"]]


# --- The reads -------------------------------------------------------------


def test_the_sync_reads_a_few_bills_at_a_time_through_the_unique_index(tmp_path) -> None:
    seen: list[dict] = []

    class _Resp:
        status_code = 200

        @staticmethod
        def json() -> list:
            return []

    class _Client:
        def get(self, path, params, headers):
            seen.append(params)
            return _Resp()

        def post(self, *args, **kwargs):  # pragma: no cover - nothing to write here
            raise AssertionError("the local database holds no action to write")

    conn = sqlite3.connect(tmp_path / "local.sqlite")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE bill_actions (bill_id TEXT, occurred_at TEXT, chamber TEXT,"
        " action_text TEXT, normalized_status TEXT, source_url TEXT, fingerprint TEXT)"
    )
    bill_ids = [f"{i:032x}" for i in range(45)]
    # An empty plan needs stored rows, so give the reads something that matches.
    stored = {}
    for bill_id in bill_ids:
        moment = "2026-03-01T00:00:00+00:00"
        fingerprint = action_fingerprint(datetime.fromisoformat(moment), "Passed", None)
        conn.execute(
            "INSERT INTO bill_actions VALUES (?, ?, NULL, 'Passed', NULL, NULL, ?)",
            (bill_id, moment, fingerprint),
        )
        stored[bill_id] = _stored(moment, bill_id=bill_id, fingerprint=fingerprint)

    class _FilledResp(_Resp):
        def __init__(self, rows):
            self._rows = rows

        def json(self):
            return self._rows

    class _FilledClient(_Client):
        def get(self, path, params, headers):
            seen.append(params)
            wanted = params["bill_id"].removeprefix("in.(").removesuffix(")").split(",")
            start, end = (int(part) for part in headers["Range"].split("-"))
            return _FilledResp([stored[bill_id] for bill_id in wanted][start:end + 1])

    assert supabase_sync._sync_actions(_FilledClient(), conn, {}) == 0
    # Three groups of bills, each read through to an empty page.
    assert len(seen) == 6
    assert len({p["bill_id"] for p in seen}) == 3
    assert all(len(p["bill_id"].split(",")) <= 20 for p in seen)
    assert {p["order"] for p in seen} == {"bill_id.asc,fingerprint.asc"}
    assert "ingested_at" in seen[0]["select"]


# --- The scrapers ----------------------------------------------------------


def _fingerprints(bill: Bill) -> dict[str, str]:
    return {
        a.action_text: action_fingerprint(a.occurred_at, a.action_text, a.chamber, undated=a.undated)
        for a in bill.actions
    }


def test_maryland_actions_keep_their_identity_when_the_feed_moves() -> None:
    row = {**MARYLAND_ROW, "PassedByMGA": True}
    first = parse_maryland({**row, "StatusCurrentAsOf": "2026-02-04T17:45:08.947"},
                           "2026 Regular Session", 2026)
    later = parse_maryland({**row, "StatusCurrentAsOf": "2026-02-05T09:12:44.103"},
                           "2026 Regular Session", 2026)

    assert first is not None and later is not None
    assert first.actions[-1].occurred_at != later.actions[-1].occurred_at
    assert _fingerprints(first) == _fingerprints(later)


def test_maryland_dates_its_milestones_and_not_its_status() -> None:
    bill = parse_maryland({**MARYLAND_ROW, "PassedByMGA": True}, "2026 Regular Session", 2026)
    assert bill is not None
    undated = {a.action_text for a in bill.actions if a.undated}
    assert undated == {"Passed by the General Assembly", "In the House - Hearing 1/20 at 1:00 p.m."}
    assert {"First reading", "Hearing"} <= {a.action_text for a in bill.actions if not a.undated}


def test_delaware_flags_only_an_action_with_no_date() -> None:
    item = {
        "Title": "HB 1",
        "Link": "https://legis.delaware.gov/BillDetail?LegislationId=1",
        "Actions": [
            (NormalizedStatus.INTRODUCED, "Introduced", datetime(2026, 1, 5, tzinfo=EASTERN)),
            (NormalizedStatus.SIGNED, "Signed", None),
        ],
    }
    bill = parse_feed_item(item, "2025-2026")
    assert bill is not None
    assert [(a.action_text, a.undated) for a in bill.actions] == [("Introduced", False), ("Signed", True)]


OREGON_ROW = {"MeasurePrefix": "HB", "MeasureNumber": 4001, "SessionKey": "2026R1",
              "CurrentLocation": "In House Committee"}


def test_oregon_names_its_current_location_by_its_text() -> None:
    # ModifiedDate stamps the whole record: in 2026R1, HB 4001 stayed in House
    # committee from 2 February while its ModifiedDate moved on 12 February.
    for modified in ("2026-02-02T09:51:51", "2026-02-12T22:04:58", None):
        row = {**OREGON_ROW, "ModifiedDate": modified} if modified else OREGON_ROW
        bill = parse_measure(row, "2026", [], [], [])
        assert bill is not None
        assert bill.actions[-1].undated


@pytest.mark.parametrize("start", [date(2025, 1, 1), None], ids=["known-start", "no-start"])
@pytest.mark.parametrize("sponsor", [{"ResponseDate": "2025-01-16T10:11:12"}, {"ResponseDate": None}, None],
                         ids=["dated", "no-date", "no-sponsor"])
def test_massachusetts_dates_a_filing_only_by_its_source(sponsor, start) -> None:
    """With no date there, the session's start stands in: the filing is undated."""
    bill = parse_massachusetts({"BillNumber": "H1", "Title": "An Act", "PrimarySponsor": sponsor}, [],
                               summary={}, session=Session(name="194th General Court", start_date=start))
    assert bill is not None
    [filed] = bill.actions
    source_date = sponsor and sponsor["ResponseDate"]
    assert (filed.action_text, filed.undated) == ("Filed", source_date is None)
    if source_date or start:
        assert filed.occurred_at == datetime.fromisoformat(source_date or f"{start}T00:00:00")


# --- Whole syncs, against a stand-in for PostgREST -------------------------


def _dashed(value):
    """Postgres spells a uuid with dashes, however it arrived."""
    if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value):
        return str(uuid.UUID(value))
    return value


@dataclass
class FakeRest:
    """Enough of PostgREST for sync(): filters, Range pages, writes.

    An upsert sets only the columns in its payload, and a new row takes the
    column defaults for the rest. test_bill_action_postgrest.py checks that
    against PostgREST itself.
    """

    tables: dict[str, list[dict]] = field(default_factory=dict)
    clock: datetime = datetime(2026, 11, 6, tzinfo=UTC)
    posts: dict[str, int] = field(default_factory=dict)
    patches: list[tuple[str, dict]] = field(default_factory=list)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        table = request.url.path.rsplit("/", 1)[-1]
        rows = self.tables.setdefault(table, [])
        if request.method == "GET":
            return self._read(request, rows)
        if request.method == "POST":
            self.posts[table] = self.posts.get(table, 0) + 1
            self._upsert(request, table, rows)
            return httpx.Response(201)
        if request.method == "PATCH":
            update = json.loads(request.content)
            self.patches.append((table, update))
            for row in rows:
                if all(row[c] == _dashed(v.removeprefix("eq."))
                       for c, v in request.url.params.multi_items()):
                    row.update(update)
            return httpx.Response(204)
        if request.method == "DELETE":
            return httpx.Response(204)
        raise AssertionError(f"unexpected {request.method}")

    def _read(self, request: httpx.Request, rows: list[dict]) -> httpx.Response:
        found = rows
        for column, value in request.url.params.multi_items():
            if value.startswith("in.("):
                wanted = {_dashed(v) for v in value[4:-1].split(",")}
                found = [row for row in found if row.get(column) in wanted]
        columns = request.url.params["order"].split(",")
        found = sorted(found, key=lambda row: [str(row.get(c.split(".")[0])) for c in columns])
        start, end = (int(part) for part in request.headers["range"].split("-"))
        page = found[start:end + 1]
        if select := request.url.params.get("select"):
            page = [{c: row.get(c) for c in select.split(",")} for row in page]
        return httpx.Response(200, json=page)

    def _upsert(self, request: httpx.Request, table: str, rows: list[dict]) -> None:
        conflict = request.url.params["on_conflict"].split(",")
        for raw in json.loads(request.content):
            incoming = {column: _dashed(value) for column, value in raw.items()}
            if table == "bill_actions":
                incoming["occurred_at"] = supabase_sync._instant(incoming["occurred_at"]).isoformat()
            match = next(
                (row for row in rows if all(row.get(c) == incoming.get(c) for c in conflict)),
                None,
            )
            if match is not None:
                if "resolution=ignore-duplicates" not in request.headers.get("Prefer", ""):
                    match.update(incoming)
                continue
            self.clock += timedelta(seconds=1)
            rows.append({"id": str(uuid.uuid4()), "ingested_at": self.clock.isoformat(), **incoming})


@pytest.fixture
def rest(monkeypatch) -> FakeRest:
    return _mock_rest(monkeypatch)


def _mock_rest(monkeypatch) -> FakeRest:
    fake = FakeRest()
    monkeypatch.setattr(
        supabase_sync,
        "_client",
        lambda: httpx.Client(transport=httpx.MockTransport(fake), base_url="http://rest.test/rest/v1"),
    )
    return fake


def _bill(actions: list[BillAction], number: str = "HB1") -> Bill:
    return Bill(
        jurisdiction="us-zz",
        session_name="2026",
        chamber=Chamber.LOWER,
        number=number,
        title=f"Title of {number}",
        source_url=f"https://example.test/{number}",
        actions=actions,
        versions=[],
        kind=BillKind.SUBSTANTIVE,
    )


def _scrape_db(tmp_path: Path, bills_scraped: list[Bill], name: str, jurisdiction: str) -> Path:
    path = tmp_path / f"{name}.sqlite"
    conn = sqlite3.connect(path)
    for migration in ("001_init.sql", "004_encodings_and_citations.sql"):
        conn.executescript((SQLITE_MIGRATIONS / migration).read_text())
    conn.execute(
        "INSERT OR IGNORE INTO jurisdictions (code, name, level, source_url)"
        " VALUES (?, 'Test state', 'state', 'https://example.test')",
        (jurisdiction,),
    )
    conn.commit()
    conn.close()
    bills_db.write(
        ScrapeResult(jurisdiction=jurisdiction, session=Session(name="2026"), bills=bills_scraped),
        db_path=str(path),
    )
    return path


def _ci_run(tmp_path: Path, bills_scraped: list[Bill], name: str,
            jurisdiction: str = "us-zz") -> dict[str, int]:
    """One refresh as CI runs it: an empty SQLite, one scrape, one sync."""
    return supabase_sync.sync(str(_scrape_db(tmp_path, bills_scraped, name, jurisdiction)))


ACTIONS = [
    BillAction(occurred_at=datetime(2026, 1, 5), chamber=Chamber.LOWER, action_text="Introduced"),
    BillAction(occurred_at=datetime(2026, 1, 20, 13, tzinfo=EASTERN), chamber=Chamber.LOWER,
               action_text="Hearing"),
    BillAction(occurred_at=datetime(2026, 2, 1), action_text="Referred"),
    BillAction(occurred_at=datetime(2026, 2, 8), action_text="Referred"),
]


def _snapshot(rest: FakeRest) -> list[dict]:
    return sorted((dict(row) for row in rest.tables["bill_actions"]), key=lambda r: r["fingerprint"])


def test_a_repeat_ci_run_adds_and_writes_no_action(tmp_path, rest) -> None:
    assert _ci_run(tmp_path, [_bill(ACTIONS)], "first")["bill_actions"] == 4
    before = _snapshot(rest)
    posts_before = rest.posts["bill_actions"]

    counts = _ci_run(tmp_path, [_bill(ACTIONS)], "second")

    assert counts["bill_actions"] == 0
    assert rest.posts["bill_actions"] == posts_before
    assert _snapshot(rest) == before


def test_a_new_action_adds_only_itself(tmp_path, rest) -> None:
    _ci_run(tmp_path, [_bill(ACTIONS)], "first")
    before = _snapshot(rest)
    new = BillAction(occurred_at=datetime(2026, 3, 1), action_text="Passed")

    counts = _ci_run(tmp_path, [_bill([*ACTIONS, new])], "second")

    after = _snapshot(rest)
    assert counts["bill_actions"] == 1
    assert len(after) == len(before) + 1
    assert [row for row in after if row["action_text"] == "Passed"]
    assert [row for row in after if row["action_text"] != "Passed"] == before


def test_a_metadata_fix_updates_the_row_in_place(tmp_path, rest) -> None:
    _ci_run(tmp_path, [_bill(ACTIONS)], "first")
    before = {row["fingerprint"]: row for row in _snapshot(rest)}
    fixed = [ACTIONS[0].model_copy(update={"source_url": "https://example.test/fixed"}), *ACTIONS[1:]]

    counts = _ci_run(tmp_path, [_bill(fixed)], "second")

    after = _snapshot(rest)
    assert counts["bill_actions"] == 1
    assert len(after) == 4
    changed = [row for row in after if row["source_url"] == "https://example.test/fixed"]
    assert len(changed) == 1
    original = before[changed[0]["fingerprint"]]
    assert changed[0]["id"] == original["id"]
    assert changed[0]["ingested_at"] == original["ingested_at"]
    assert rest.patches == [("bill_actions", {
        "chamber": "lower", "normalized_status": None, "source_url": "https://example.test/fixed",
    })]


def _passed_by(*branches: str) -> Bill:
    """A Massachusetts bill whose history says "Passed" on one day, once per branch."""
    bill = parse_massachusetts(
        {"BillNumber": "H58", "Title": "An Act", "GeneralCourtNumber": 194},
        [{"Date": "2026-06-12T00:00:00", "Branch": branch, "Action": "Passed"} for branch in branches],
        summary={}, session=Session(name="2026"))
    assert bill is not None
    return bill.model_copy(update={"jurisdiction": "us-zz"})


def test_both_chambers_passing_a_bill_on_one_day_are_two_actions(tmp_path, rest) -> None:
    assert _ci_run(tmp_path, [_passed_by("House", "Senate")], "first")["bill_actions"] == 2
    stored = _snapshot(rest)
    assert {row["chamber"] for row in stored} == {"lower", "upper"}

    assert _ci_run(tmp_path, [_passed_by("Senate", "House")], "second")["bill_actions"] == 0
    assert _snapshot(rest) == stored


def test_the_second_chamber_to_pass_a_bill_that_day_adds_its_own_action(tmp_path, rest) -> None:
    _ci_run(tmp_path, [_passed_by("House")], "first")
    [house] = _snapshot(rest)

    assert _ci_run(tmp_path, [_passed_by("House", "Senate")], "second")["bill_actions"] == 1

    stored = _snapshot(rest)
    assert house in stored
    assert {row["chamber"] for row in stored} == {"lower", "upper"}


def test_a_corrected_chamber_changes_its_row_and_that_rows_fingerprint(tmp_path, rest) -> None:
    _ci_run(tmp_path, [_passed_by("House")], "first")
    [house] = _snapshot(rest)

    assert _ci_run(tmp_path, [_passed_by("Senate")], "second")["bill_actions"] == 1

    moment = datetime.fromisoformat(house["occurred_at"])
    corrected = {**house, "chamber": "upper", "fingerprint": action_fingerprint(moment, "Passed", "upper")}
    assert _snapshot(rest) == [corrected]
    assert _ci_run(tmp_path, [_passed_by("Senate")], "third")["bill_actions"] == 0
    assert _snapshot(rest) == [corrected]


def test_a_ci_run_adds_nothing_to_actions_held_in_old_copies(tmp_path, rest) -> None:
    _ci_run(tmp_path, [_bill(ACTIONS)], "first")
    # What 95 runs of the old sync left behind: every action under bare hashes.
    originals = _snapshot(rest)
    for run in range(95):
        for row in originals:
            rest.tables["bill_actions"].append({
                **row,
                "id": str(uuid.uuid4()),
                "fingerprint": uuid.uuid5(uuid.NAMESPACE_OID, f"{run}{row['fingerprint']}").hex * 2,
            })
    before = _snapshot(rest)

    counts = _ci_run(tmp_path, [_bill(ACTIONS)], "after-the-copies")

    assert counts["bill_actions"] == 0
    assert _snapshot(rest) == before


def test_oregon_adds_nothing_when_only_the_modified_date_moves(tmp_path, rest) -> None:
    def scrape(modified: str) -> Bill:
        bill = parse_measure({**OREGON_ROW, "ModifiedDate": modified}, "2026", [], [], [])
        assert bill is not None
        return bill.model_copy(update={"jurisdiction": "us-zz"})

    _ci_run(tmp_path, [scrape("2026-02-02T09:51:51")], "first")
    before = _snapshot(rest)

    counts = _ci_run(tmp_path, [scrape("2026-02-12T22:04:58")], "second")

    assert counts["bill_actions"] == 0
    assert _snapshot(rest) == before
    assert [r["action_text"] for r in before] == ["In House Committee"]


def test_maryland_adds_nothing_when_only_the_feed_time_moves(tmp_path, rest) -> None:
    row = {**MARYLAND_ROW, "PassedByMGA": True}

    def scrape(stamp: str) -> Bill:
        bill = parse_maryland({**row, "StatusCurrentAsOf": stamp}, "2026", 2026)
        assert bill is not None
        return bill.model_copy(update={"jurisdiction": "us-zz"})

    _ci_run(tmp_path, [scrape("2026-02-04T17:45:08.947")], "first")
    before = _snapshot(rest)

    counts = _ci_run(tmp_path, [scrape("2026-02-05T09:12:44.103")], "second")

    assert counts["bill_actions"] == 0
    assert _snapshot(rest) == before
    passed = [r for r in before if r["action_text"] == "Passed by the General Assembly"]
    assert len(passed) == 1
    assert datetime.fromisoformat(passed[0]["occurred_at"]) == datetime(
        2026, 2, 4, 17, 45, 8, 947000, tzinfo=timezone.utc
    )
    # The bill's status date still follows the latest feed time (#131).
    (bill,) = rest.tables["bills"]
    assert datetime.fromisoformat(bill["current_status_at"]) == datetime(
        2026, 2, 5, 9, 12, 44, 103000, tzinfo=timezone.utc
    )


@pytest.mark.parametrize("fingerprint", ["c" * 64, "a1:" + "c" * 64, "a3:" + "c" * 64, ""])
def test_sync_refuses_a_local_database_with_old_fingerprints(tmp_path, rest, fingerprint) -> None:
    path = _scrape_db(tmp_path, [_bill(ACTIONS)], "kept", "us-zz")
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE bill_actions SET fingerprint = ? WHERE action_text = 'Introduced'",
                     (fingerprint,))

    with pytest.raises(RuntimeError, match="Nothing was written") as refused:
        supabase_sync.sync(str(path))

    assert "1 local bill action has" in str(refused.value)
    assert rest.tables == {} and rest.posts == {} and rest.patches == []


def _scraped_at(path: Path, moment: str) -> Path:
    """The local file, its bills scraped at that time and holding a row in each table."""
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript(f"""
            UPDATE bills SET last_scraped_at = '{moment}';
            INSERT INTO bill_versions (id, bill_id, label, source_url, format)
              SELECT 'version ' || id, id, 'introduced', source_url, 'html' FROM bills;
            INSERT INTO bill_texts (id, bill_id, version_label, source_url, format, text, text_sha256)
              SELECT 'text ' || id, id, 'introduced', source_url, 'html', 'An act', 'hash' FROM bills;
            INSERT INTO bill_citations (id, bill_id, raw, citation, source)
              SELECT 'citation ' || id, id, '26 USC 1', '26 USC 1', 'title' FROM bills;
        """)
    return path


@pytest.mark.parametrize("table", ["bill_actions", "bill_versions", "bill_texts", "bill_citations"])
def test_a_sync_that_stops_partway_moves_no_last_scraped_at(tmp_path, monkeypatch, table) -> None:
    """The next federal refresh starts from the newest last_scraped_at, so one
    moved by a sync that then stopped would make it skip bills left half stored."""
    fake, refusing, written = FakeRest(), False, []

    def handler(request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[-1]
        if request.method in ("POST", "PATCH"):
            if refusing and name == table:
                return httpx.Response(400, text="refused")
            written.append(name)
        return fake(request)

    monkeypatch.setattr(supabase_sync, "_client", lambda: httpx.Client(
        transport=httpx.MockTransport(handler), base_url="http://rest.test/rest/v1"))

    def stored() -> dict[str, str]:
        return {row["number"]: row["last_scraped_at"] for row in fake.tables["bills"]}

    june, july = "2026-06-01 09:00:00", "2026-07-01 09:00:00"
    supabase_sync.sync(str(_scraped_at(_scrape_db(tmp_path, [_bill(ACTIONS)], "june", "us-zz"), june)))
    assert stored() == {"HB1": june}
    later = _scraped_at(_scrape_db(tmp_path, [
        _bill([*ACTIONS, BillAction(occurred_at=datetime(2026, 6, 20), action_text="Passed")]),
        _bill(ACTIONS, number="HB2")], "july", "us-zz"), july)

    refusing = True
    with pytest.raises(RuntimeError, match="refused"):
        supabase_sync.sync(str(later))
    assert stored() == {"HB1": june, "HB2": "1970-01-01T00:00:00+00:00"}

    refusing = False
    written.clear()
    supabase_sync.sync(str(later))
    assert stored() == {"HB1": july, "HB2": july}
    # Whatever sync stores next has to come before the times.
    assert written[-1] == "bills" and table in written


def test_two_stale_insert_plans_keep_the_first_maryland_snapshot(rest) -> None:
    first = _local_actions_table()
    later = _local_actions_table()
    for db, day in ((first, 1), (later, 2)):
        bills_db._insert_actions(db, BILL, [BillAction(
            occurred_at=datetime(2026, 6, day, tzinfo=UTC), action_text="Passed", undated=True,
        )])

    def read_before_first_insert(request: httpx.Request) -> httpx.Response:
        stale_response = rest(request)
        assert request.method == "GET" or request.method == "POST"
        if request.method == "GET":
            assert stale_response.json() == []
            with supabase_sync._client() as client:
                assert supabase_sync._sync_actions(client, first, {}) == 1
        return stale_response

    with httpx.Client(transport=httpx.MockTransport(read_before_first_insert),
                      base_url="http://rest.test/rest/v1") as client:
        supabase_sync._sync_actions(client, later, {})

    assert rest.posts["bill_actions"] == 2
    assert len(rest.tables["bill_actions"]) == 1
    assert rest.tables["bill_actions"][0]["occurred_at"] == "2026-06-01T00:00:00+00:00"


def test_an_event_key_conflict_replans_the_whole_insert_batch(rest) -> None:
    moment = datetime(2026, 6, 1, tzinfo=UTC)
    snapshot = _apply([], [_scraped(moment.isoformat(), undated=True)])[0]
    local = _local_actions_table()
    bills_db._insert_actions(local, BILL, [
        BillAction(occurred_at=moment, action_text="Passed"),
        BillAction(occurred_at=moment, action_text="Signed"),
    ])

    def race(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and not rest.tables["bill_actions"]:
            assert {row["action_text"] for row in json.loads(request.content)} == {"Passed", "Signed"}
            rest.tables["bill_actions"].append(snapshot.copy())
            return httpx.Response(409, json={
                "code": "23505",
                "message": 'duplicate key value violates unique constraint "bill_actions_event_key"',
            })
        return rest(request)

    with httpx.Client(transport=httpx.MockTransport(race), base_url="http://rest.test") as client:
        assert supabase_sync._sync_actions(client, local, {}) == 1
        assert supabase_sync._sync_actions(client, local, {}) == 0

    kept, unrelated = rest.tables["bill_actions"]
    assert kept == snapshot
    assert unrelated["action_text"] == "Signed"


@settings(deadline=None)
@given(winners=st.integers(min_value=4, max_value=8))
def test_successive_event_key_winners_leave_unrelated_inserts_intact(winners) -> None:
    moment = datetime(2026, 6, 1, tzinfo=UTC)
    texts = [f"Action {index}" for index in range(winners)]
    local = _local_actions_table()
    bills_db._insert_actions(local, BILL, [
        BillAction(occurred_at=moment, action_text=text) for text in [*texts, "Signed"]
    ])
    fake = FakeRest(tables={"bill_actions": []})
    stored = fake.tables["bill_actions"]
    competing = iter(texts)

    def race(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and (text := next(competing, None)) is not None:
            assert text in {row["action_text"] for row in json.loads(request.content)}
            stored.extend(_apply([], [_scraped(moment.isoformat(), text, undated=True)]))
            return httpx.Response(409, json={
                "code": "23505",
                "message": 'duplicate key value violates unique constraint "bill_actions_event_key"',
            })
        return fake(request)

    with httpx.Client(transport=httpx.MockTransport(race), base_url="http://rest.test") as client:
        assert supabase_sync._sync_actions(client, local, {}) == 1
        assert supabase_sync._sync_actions(client, local, {}) == 0

    assert [row["action_text"] for row in stored] == [*texts, "Signed"]


# The event key, or once the winner holds the same fingerprint, that key first.
BROKEN_KEYS = pytest.mark.parametrize("key", ["bill_actions_event_key", "bill_actions_bill_id_fingerprint_key"])


def _refused_by(key: str) -> httpx.Response:
    return httpx.Response(409, json={
        "code": "23505", "message": f'duplicate key value violates unique constraint "{key}"'})


@BROKEN_KEYS
def test_a_chamber_correction_that_loses_a_race_leaves_both_rows(rest, key) -> None:
    """Another sync stores the corrected action between this one's read and its
    update. The row this sync meant to correct then stays as it was."""
    moment = "2026-06-01T00:00:00+00:00"
    [held], [winner] = (_apply([], [_scraped(moment, chamber=chamber)]) for chamber in ("lower", "upper"))
    stored = rest.tables["bill_actions"] = [held.copy()]
    local = _local_actions_table()
    bills_db._insert_actions(local, BILL, [
        BillAction(occurred_at=datetime.fromisoformat(moment), action_text="Passed", chamber=Chamber.UPPER)])

    def race(request: httpx.Request) -> httpx.Response:
        if request.method == "PATCH":
            assert len(stored) == 1
            stored.append(winner.copy())
            return _refused_by(key)
        return rest(request)

    with httpx.Client(transport=httpx.MockTransport(race), base_url="http://rest.test") as client:
        assert supabase_sync._sync_actions(client, local, {}) == 0
        assert supabase_sync._sync_actions(client, local, {}) == 0
    assert stored == [held, winner]


@pytest.mark.parametrize("stored_chamber", [None, "upper"], ids=["insert", "correction"])
def test_event_key_conflicts_stop_when_no_winner_is_visible(rest, stored_chamber) -> None:
    moment = datetime(2026, 6, 1, tzinfo=UTC)
    if stored_chamber:
        rest.tables["bill_actions"] = _apply([], [_scraped(moment.isoformat(), chamber=stored_chamber)])
    local = _local_actions_table()
    bills_db._insert_actions(local, BILL, [
        BillAction(occurred_at=moment, action_text="Passed", chamber=Chamber.LOWER),
    ])
    rejected = 0

    def race(request: httpx.Request) -> httpx.Response:
        nonlocal rejected
        if request.method == ("PATCH" if stored_chamber else "POST"):
            rejected += 1
            assert rejected < 10
            return _refused_by("bill_actions_event_key")
        return rest(request)

    with httpx.Client(transport=httpx.MockTransport(race), base_url="http://rest.test") as client:
        with pytest.raises(RuntimeError, match="Concurrent bill action write"):
            supabase_sync._sync_actions(client, local, {})
    assert rejected == 1


def test_an_event_key_held_by_a_shifted_row_stops_the_sync(rest) -> None:
    """An a1 row stored at a shifted time (#135) can hold the key of the action
    that belongs there. Reading it again changes nothing, so the sync reports
    the refusal, and leaves that row to whoever repairs its time."""
    moment = datetime(2026, 6, 1, tzinfo=UTC)
    shifted = _stored((moment + timedelta(hours=5)).isoformat(), id="stored",
                      fingerprint=event_fingerprint(moment, "Passed"))
    rest.tables["bill_actions"] = [shifted.copy()]
    local = _local_actions_table()
    bills_db._insert_actions(local, BILL, [
        BillAction(occurred_at=moment + timedelta(hours=5), action_text="Passed"),
    ])
    refused = 0

    def event_key(request: httpx.Request) -> httpx.Response:
        nonlocal refused
        if request.method == "POST":
            refused += 1
            assert refused < 10
            return httpx.Response(409, json={
                "code": "23505",
                "message": 'duplicate key value violates unique constraint "bill_actions_event_key"',
            })
        return rest(request)

    with httpx.Client(transport=httpx.MockTransport(event_key), base_url="http://rest.test") as client:
        with pytest.raises(RuntimeError, match="bill_actions_event_key"):
            supabase_sync._sync_actions(client, local, {})
    assert refused == 2
    assert rest.tables["bill_actions"] == [shifted]


@pytest.mark.parametrize("zone", ["UTC", "America/New_York", "Asia/Tokyo"])
def test_a_maryland_action_keeps_its_identity_on_any_machine(zone, monkeypatch) -> None:
    def fingerprints() -> set[str]:
        bill = parse_maryland(MARYLAND_ROW, "2026", 2026)
        assert bill is not None
        return {
            action_fingerprint(a.occurred_at, a.action_text, a.chamber, undated=a.undated)
            for a in bill.actions
        }

    # The reading every stored Maryland action has: the feed's zone-less times as UTC.
    expected = {
        action_fingerprint(datetime(2026, 1, 14, tzinfo=UTC), "First reading", "lower"),
        action_fingerprint(datetime(2026, 1, 20, 13, tzinfo=UTC), "Hearing", "lower"),
    }
    try:
        with monkeypatch.context() as machine:
            machine.setenv("TZ", zone)
            time.tzset()
            found = fingerprints()
    finally:
        time.tzset()

    assert expected <= found


@settings(max_examples=25, deadline=None)
@given(texts_seen=st.lists(dated_actions, max_size=8, unique=True))
def test_two_runs_of_any_scrape_match_one_run(tmp_path_factory, texts_seen) -> None:
    tmp_path = tmp_path_factory.mktemp("runs")
    scraped = [BillAction(occurred_at=moment, action_text=text, chamber=chamber)
               for moment, text, chamber in texts_seen]
    fake = FakeRest()
    original = supabase_sync._client
    supabase_sync._client = lambda: httpx.Client(
        transport=httpx.MockTransport(fake), base_url="http://rest.test/rest/v1"
    )
    try:
        _ci_run(tmp_path, [_bill(scraped)], "first")
        before = _snapshot(fake) if scraped else []
        _ci_run(tmp_path, [_bill(scraped)], "second")
        after = _snapshot(fake) if scraped else []
    finally:
        supabase_sync._client = original

    distinct = {
        action_fingerprint(a.occurred_at, a.action_text, a.chamber) for a in scraped
    }
    assert after == before
    assert {row["fingerprint"] for row in after} == distinct
