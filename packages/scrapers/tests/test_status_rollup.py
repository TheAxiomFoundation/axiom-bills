import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory

import pytest
from click.testing import CliRunner
from hypothesis import given, settings, strategies as st

from axiom_bills import cli
from axiom_bills._common.db import write, write_streaming
from axiom_bills._common.models import (
    STATUS_ORDER,
    Bill,
    BillAction,
    Chamber,
    NormalizedStatus,
    ScrapeResult,
    Session,
)
from axiom_bills._common.status import compile_patterns

SCHEMA = Path(__file__).resolve().parents[3] / "db" / "migrations" / "001_init.sql"
SESSION = Session(name="test session")
UNKNOWN = NormalizedStatus.UNKNOWN
ACTION_LISTS = st.lists(
    st.tuples(
        st.none() | st.sampled_from(NormalizedStatus),
        st.integers(1, 28),
        st.none() | st.sampled_from(Chamber),
    ),
    max_size=12,
)


@pytest.fixture(scope="module")
def migrated_db(tmp_path_factory):
    path = tmp_path_factory.mktemp("status_rollup") / "schema.sqlite"
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(SCHEMA.read_text())
    return path


@contextmanager
def fresh_db(migrated_db):
    with TemporaryDirectory() as directory:
        yield copyfile(migrated_db, Path(directory) / "bills.sqlite")


def make_actions(rows):
    # Distinct action text lets equal statuses and dates coexist in storage.
    return [
        BillAction(
            action_text=f"Action {index}",
            occurred_at=datetime(2026, 1, day),
            normalized_status=status,
            chamber=chamber,
        )
        for index, (status, day, chamber) in enumerate(rows)
    ]


def make_bill(number, actions):
    return Bill(
        jurisdiction="us",
        session_name=SESSION.name,
        chamber=Chamber.LOWER,
        source_url="https://example.test/bills",
        number=number,
        actions=actions,
    )


def persist(path, streaming, *bills):
    if streaming:
        write_streaming("us", SESSION, iter(bills), db_path=path)
    else:
        write(
            ScrapeResult(jurisdiction="us", session=SESSION, bills=bills), db_path=path
        )


def stored_status(path, bill):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(
            "SELECT current_status, current_status_at FROM bills WHERE number = ?",
            (bill.number,),
        ).fetchone()


@pytest.mark.parametrize("streaming", [False, True], ids=["write", "streaming"])
@settings(deadline=None)
@given(rows=ACTION_LISTS, data=st.data())
def test_status_matches_model_for_any_action_order(migrated_db, streaming, rows, data):
    actions = make_actions(rows)
    original = make_bill("1", actions)
    shuffled = make_bill("2", data.draw(st.permutations(actions)))
    with fresh_db(migrated_db) as path:
        persist(path, streaming, original, shuffled)
        expected_status = original.derived_status()[0]
        for bill in (original, shuffled):
            status, when = bill.derived_status()
            assert status == expected_status
            assert stored_status(path, bill) == (
                status.value,
                when.isoformat() if when is not None else None,
            )


@pytest.mark.parametrize("streaming", [False, True], ids=["write", "streaming"])
@settings(deadline=None)
@given(initial=ACTION_LISTS, added=ACTION_LISTS)
def test_appending_actions_never_lowers_status(migrated_db, streaming, initial, added):
    actions = make_actions(initial + added)
    bill = make_bill("1", actions[: len(initial)])
    with fresh_db(migrated_db) as path:
        persist(path, streaming, bill)
        before = NormalizedStatus(stored_status(path, bill)[0])
        persist(path, streaming, make_bill(bill.number, actions[len(initial) :]))
        after = NormalizedStatus(stored_status(path, bill)[0])
        assert STATUS_ORDER[after] >= STATUS_ORDER[before]
        assert after == make_bill(bill.number, actions).derived_status()[0]


@pytest.mark.parametrize("streaming", [False, True], ids=["write", "streaming"])
@settings(deadline=None)
@given(days=st.lists(st.integers(1, 28), min_size=2, max_size=2, unique=True))
def test_timestamp_comes_from_first_stored_winner(migrated_db, streaming, days):
    early, late = sorted(days)
    status = NormalizedStatus.PASSED_CHAMBER
    lower, upper = make_actions(
        [(status, early, Chamber.LOWER), (status, late, Chamber.UPPER)]
    )
    lower_first = make_bill("1", [lower, upper])
    upper_first = make_bill("2", [upper, lower])
    with fresh_db(migrated_db) as path:
        persist(path, streaming, lower_first, make_bill("2", [upper]))
        persist(path, streaming, make_bill("2", [lower]))
        for bill in (lower_first, upper_first):
            winner, when = bill.derived_status()
            expected = (winner.value, when.isoformat())
            assert stored_status(path, bill) == expected
            persist(path, streaming, make_bill(bill.number, bill.actions[::-1]))
            assert stored_status(path, bill) == expected


@pytest.mark.parametrize("streaming", [False, True], ids=["write", "streaming"])
@settings(deadline=None)
@given(statuses=st.lists(st.none() | st.just(UNKNOWN), max_size=12))
def test_unknown_status_has_no_timestamp(migrated_db, streaming, statuses):
    bill = make_bill("1", make_actions((status, 1, None) for status in statuses))
    assert bill.derived_status() == (UNKNOWN, None)
    with fresh_db(migrated_db) as path:
        persist(path, streaming, bill)
        assert stored_status(path, bill) == (UNKNOWN.value, None)


@pytest.mark.parametrize("streaming", [False, True], ids=["write", "streaming"])
@pytest.mark.parametrize("rows", [[], [(None, 1, None)]], ids=["empty", "all-null"])
def test_refresh_clears_stale_rollup_without_classified_actions(
    migrated_db, streaming, rows
):
    bill = make_bill("1", make_actions(rows))
    with fresh_db(migrated_db) as path:
        persist(path, streaming, make_bill(bill.number, []))
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute(
                "UPDATE bills SET current_status = ?, current_status_at = ? WHERE number = ?",
                ("signed", "2026-01-01T00:00:00", bill.number),
            )

        persist(path, streaming, bill)

        assert stored_status(path, bill) == (UNKNOWN.value, None)


@pytest.mark.parametrize("initial_winner", [0, 1], ids=["later-joins", "earlier-joins"])
def test_reclassify_uses_first_stored_winning_timestamp(
    migrated_db, monkeypatch, initial_winner
):
    status = NormalizedStatus.PASSED_CHAMBER
    actions = make_actions([(None, 1, Chamber.LOWER), (None, 2, Chamber.UPPER)])
    house, senate = actions
    house.action_text = "Passed/agreed to in House"
    senate.action_text = "Passed/agreed to in Senate"
    actions[initial_winner].normalized_status = status
    bill = make_bill("1", actions)

    with fresh_db(migrated_db) as path:
        persist(path, False, bill)
        assert stored_status(path, bill) == (
            status.value,
            actions[initial_winner].occurred_at.isoformat(),
        )
        monkeypatch.setattr(cli, "DEFAULT_DB", path)

        result = CliRunner().invoke(cli.main, ["reclassify", "--jurisdiction", "us"])

        assert result.exit_code == 0, result.output
        assert result.output == "Reclassified 1 actions across 1 bills in us.\n"
        assert stored_status(path, bill) == (
            status.value,
            house.occurred_at.isoformat(),
        )


def test_reclassify_clears_rollup_when_no_classifications_remain(
    migrated_db, monkeypatch
):
    status = NormalizedStatus.SIGNED
    actions = make_actions(
        [(status, 1, None), (NormalizedStatus.PASSED_CHAMBER, 2, None)]
    )
    bill = make_bill("1", actions)

    with fresh_db(migrated_db) as path:
        persist(path, False, bill)
        assert stored_status(path, bill) == (
            status.value,
            actions[0].occurred_at.isoformat(),
        )
        monkeypatch.setattr(cli, "DEFAULT_DB", path)

        result = CliRunner().invoke(cli.main, ["reclassify", "--jurisdiction", "us"])

        assert result.exit_code == 0, result.output
        assert result.output == "Reclassified 2 actions across 1 bills in us.\n"
        assert stored_status(path, bill) == (UNKNOWN.value, None)


def test_reclassify_clears_timestamp_for_all_unknown_actions(migrated_db, monkeypatch):
    status = NormalizedStatus.INTRODUCED
    actions = make_actions([(status, 1, Chamber.LOWER), (status, 2, Chamber.LOWER)])
    bill = make_bill("1", actions)

    with fresh_db(migrated_db) as path:
        persist(path, False, bill)
        assert stored_status(path, bill) == (
            status.value,
            actions[0].occurred_at.isoformat(),
        )
        monkeypatch.setattr(cli, "DEFAULT_DB", path)
        monkeypatch.setitem(
            cli.PATTERNS_BY_JURISDICTION,
            "us",
            compile_patterns([(r"^Action \d+$", UNKNOWN)]),
        )

        result = CliRunner().invoke(cli.main, ["reclassify", "--jurisdiction", "us"])

        assert result.exit_code == 0, result.output
        assert result.output == "Reclassified 2 actions across 1 bills in us.\n"
        assert stored_status(path, bill) == (UNKNOWN.value, None)
