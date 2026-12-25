"""Where a local federal refresh starts, read from a real SQLite file."""
from __future__ import annotations

import sqlite3
from datetime import datetime

import pytest

from axiom_bills._common.base import ScrapeFailed
from axiom_bills._common.db import last_successful_scrape, write_streaming
from axiom_bills._common.models import Bill, Chamber, Session

from .new_york_fakes import make_db
from .test_federal_failures import collect, congress  # noqa: F401

OLD, NEW = "119th Congress", "120th Congress"


@pytest.fixture
def run(tmp_path):
    """Record a run in UTC times on January 5, 2027, or on another day given in full.
    It stores its bill at its start, and ends by finishing, failing or being stopped."""
    db = make_db(tmp_path)

    def run(session: str, started: str, finished: str | None, *, error: Exception | None = None,
            jurisdiction: str = "us", number: str = "H.R.1") -> None:
        def bills():
            yield Bill(jurisdiction=jurisdiction, session_name=session, chamber=Chamber.LOWER,
                       number=number, title="A bill", source_url="https://example.invalid/1")
            if error or not finished:
                raise error or KeyboardInterrupt

        try:
            write_streaming(jurisdiction, Session(name=session), bills(), db)
        except (ScrapeFailed, KeyboardInterrupt):
            pass
        with sqlite3.connect(db) as conn:
            started, finished = (time and (time if len(time) > 5 else f"2027-01-05 {time}:00")
                                 for time in (started, finished))
            [(stored_end,)] = conn.execute(
                "SELECT finished_at FROM scrape_runs ORDER BY rowid DESC LIMIT 1").fetchall()
            assert (stored_end is None) == (finished is None)
            conn.execute("UPDATE scrape_runs SET started_at = ?, finished_at = ?"
                         " WHERE rowid = (SELECT max(rowid) FROM scrape_runs)", (started, finished))
            conn.execute("UPDATE bills SET last_scraped_at = ? WHERE jurisdiction = ? AND number = ?"
                         " AND session_id IN (SELECT id FROM sessions WHERE name = ?)",
                         (started, jurisdiction, number, session))

    run.start = lambda session: last_successful_scrape("us", session, db)
    return run


def test_two_overlapping_runs_give_no_date(run) -> None:
    """Each stored its bill while the other ran, so either could have stored both."""
    run(OLD, "15:00", "15:30")
    run(NEW, "15:10", "15:20")
    assert (run.start(OLD), run.start(NEW)) == (None, None)

    run(NEW, "15:31", "15:40")  # by itself
    assert (run.start(OLD), run.start(NEW)) == (None, datetime(2027, 1, 5, 10, 31))


@pytest.mark.parametrize(("other", "counts"), [
    (("14:00", "14:59"), True), (("14:00", "15:00"), False), (("15:30", "15:40"), False),
    (("15:31", "15:40"), True), (("14:00", "15:40"), False), (("15:10", "15:20"), False),
])
def test_where_two_runs_begin_to_overlap(run, other, counts) -> None:
    run(NEW, "15:00", "15:30")
    run(OLD, *other)
    assert run.start(NEW) == (datetime(2027, 1, 5, 10) if counts else None)


def test_the_date_is_of_the_last_finished_run_of_this_congress(run) -> None:
    run(NEW, "10:00", "10:10")
    run(OLD, "14:00", "14:10")
    # A run elsewhere hides nothing, even with a session of the same name.
    run("118th Congress", "10:00", "16:00", jurisdiction="us-md")
    run("118th Congress", "14:05", "16:00", jurisdiction="us-md")
    assert run.start("118th Congress") is None
    assert (run.start(OLD), run.start(NEW)) == (datetime(2027, 1, 5, 9), datetime(2027, 1, 5, 5))

    run(NEW, "11:00", "11:10", number="H.R.2")
    assert run.start(NEW) == datetime(2027, 1, 5, 6)
    run(NEW, "12:00", "12:10", number="H.R.3", error=ScrapeFailed("HTTP 503"))
    assert run.start(NEW) == datetime(2027, 1, 5, 6)


@pytest.mark.parametrize(("started", "expected"), [
    ("2027-01-05 09:00:00", None),  # inside the day
    ("2027-01-05 10:00:00", None),  # the day's last second
    ("2027-01-05 10:00:01", datetime(2027, 1, 5, 5, 0, 1)),
    ("2027-03-01 10:00:00", datetime(2027, 3, 1, 5)),
])
def test_an_interrupted_run_counts_for_one_day(run, started, expected) -> None:
    run(NEW, "2027-01-04 10:00:00", None)
    run(NEW, started, started[:14] + "30:00")
    assert run.start(NEW) == expected


def test_an_interrupted_run_does_not_undo_an_earlier_date(run) -> None:
    run(OLD, "2027-01-03 10:00:00", "2027-01-03 10:30:00")
    run(NEW, "2027-01-04 10:00:00", None)
    assert (run.start(OLD), run.start(NEW)) == (datetime(2027, 1, 3, 5), None)


def test_an_update_in_the_repeated_hour_is_read(run, congress) -> None:  # noqa: F811
    """On November 7, 2027 the clocks go back. The run began at 1:45 before that, and
    the update came half an hour later, at 1:15."""
    run(NEW, "2027-11-07 05:45:00", "2027-11-07 05:50:00")
    congress.listed, congress.updated = ["hr/1"], {"hr/1": "2027-11-07T06:15:00Z"}
    assert collect(since=run.start(NEW)) == (["H.R.1"], "")
