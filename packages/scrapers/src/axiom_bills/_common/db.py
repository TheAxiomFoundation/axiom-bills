"""Writer: ScrapeResult → SQLite.

Upserts bills by (jurisdiction, session, chamber, number). Inserts actions
keyed by fingerprint so a re-scrape is idempotent and append-only. After
actions land, refresh bill.current_status from the highest-ranked action.

The DB path defaults to ~/axiom-bills/db/axiom_bills.sqlite. Override with
AXIOM_BILLS_DB env var.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Iterator
from zoneinfo import ZoneInfo

from axiom_bills.jurisdictions.us_dc.bill import documents as dc_documents

from .models import (
    Bill,
    BillAction,
    Chamber,
    NormalizedStatus,
    RefreshState,
    ScrapeResult,
    Session,
    STATUS_ORDER,
)


# Fingerprint prefixes. Rows with EVENT, or with a bare hash from before it, are
# no longer written, but a stored one still stands for its action.
DATED_ACTION = "a2:"
UNDATED_ACTION = "u1:"
EVENT = "a1:"


def _default_db_path() -> str:
    here = Path(__file__).resolve()
    # packages/scrapers/src/axiom_bills/_common/db.py → repo root is five up
    # (_common, axiom_bills, src, scrapers, packages, <root>).
    repo_root = here.parents[5]
    return str(repo_root / "db" / "axiom_bills.sqlite")


DEFAULT_DB = os.environ.get("AXIOM_BILLS_DB") or _default_db_path()


@contextmanager
def connect(path: str = DEFAULT_DB):
    conn = sqlite3.connect(path, isolation_level=None)  # autocommit; we BEGIN explicitly
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("BEGIN")
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _new_id() -> str:
    return uuid.uuid4().hex


def action_instant(occurred_at: datetime | str) -> datetime:
    """An action's moment in UTC. A time with no zone counts as UTC."""
    if isinstance(occurred_at, str):
        occurred_at = datetime.fromisoformat(occurred_at)
    if occurred_at.tzinfo is None:
        return occurred_at.replace(tzinfo=UTC)
    return occurred_at.astimezone(UTC)


def _moment(occurred_at: datetime | str) -> str:
    return action_instant(occurred_at).replace(tzinfo=None).isoformat(timespec="microseconds")


def action_fingerprint(
    occurred_at: datetime | str | None, action_text: str, chamber: Chamber | str | None
) -> str:
    """Name an action within a bill, the same in every run and database.

    A dated action goes by its moment, chamber and text: both chambers can pass
    a bill at one moment in the same words. Pass None as the moment of an
    undated one, which goes by its chamber and text, since the time that stands
    in for its date changes between scrapes.
    """
    scheme = UNDATED_ACTION if occurred_at is None else DATED_ACTION
    moment = "" if occurred_at is None else _moment(occurred_at)
    branch = Chamber(chamber).value if chamber else ""
    return scheme + hashlib.sha256(f"{moment}\n{branch}\n{action_text}".encode()).hexdigest()


def event_fingerprint(occurred_at: datetime | str, action_text: str) -> str:
    """The name #109 gave an action, dated or not. It leaves out the chamber."""
    return EVENT + hashlib.sha256(f"{_moment(occurred_at)}\n{action_text}".encode()).hexdigest()


def write_streaming(jurisdiction: str, session: Session, bills_iter: Iterator[Bill],
                    db_path: str = DEFAULT_DB) -> dict[str, int]:
    """Commit each bill in its own transaction as it arrives.

    Crash-safe: a network failure on bill 412 doesn't lose bills 1..411.
    Used by the federal scraper so routine refresh runs make incremental
    progress instead of waiting for a single all-or-nothing batch.
    """
    counts = {"bills_seen": 0, "bills_new": 0, "actions_new": 0}
    run_id = _new_id()

    # Session upsert + scrape_run open in their own transaction.
    with connect(db_path) as conn:
        session_id = _upsert_session(
            conn,
            ScrapeResult(jurisdiction=jurisdiction, session=session, bills=[]),
        )
        conn.execute(
            "INSERT INTO scrape_runs (id, jurisdiction) VALUES (?, ?)",
            (run_id, jurisdiction),
        )

    try:
        for bill in bills_iter:
            with connect(db_path) as conn:
                bill_id, is_new = _upsert_bill(conn, bill, session_id)
                actions_new = _insert_actions(conn, bill_id, bill.actions)
                _upsert_versions(conn, bill_id, bill)
                _refresh_current_status(conn, bill_id)
                # The periodic update commits with this bill. Keep the failure
                # handler's totals at the previous commit until COMMIT succeeds.
                next_counts = {
                    "bills_seen": counts["bills_seen"] + 1,
                    "bills_new": counts["bills_new"] + is_new,
                    "actions_new": counts["actions_new"] + actions_new,
                }
                # Periodically flush running totals onto scrape_runs so an
                # observer (or interrupted shell) can see progress mid-run.
                if next_counts["bills_seen"] % 25 == 0:
                    conn.execute(
                        """
                        UPDATE scrape_runs
                           SET bills_seen=?, bills_new=?, actions_new=?
                         WHERE id=?
                        """,
                        (next_counts["bills_seen"], next_counts["bills_new"],
                         next_counts["actions_new"], run_id),
                    )
            counts = next_counts
    except Exception as error:
        # Record the failure, so that last_successful_scrape never counts this
        # run, then let the caller decide what to do about it.
        with connect(db_path) as conn:
            conn.execute(
                """
                UPDATE scrape_runs
                   SET finished_at=datetime('now'), error=?,
                       bills_seen=?, bills_new=?, actions_new=?
                 WHERE id=?
                """,
                (f"{type(error).__name__}: {error}"[:1000], counts["bills_seen"],
                 counts["bills_new"], counts["actions_new"], run_id),
            )
        raise

    # Final flush + finished_at stamp.
    with connect(db_path) as conn:
        conn.execute(
            """
            UPDATE scrape_runs
               SET finished_at=datetime('now'),
                   bills_seen=?, bills_new=?, actions_new=?
             WHERE id=?
            """,
            (counts["bills_seen"], counts["bills_new"], counts["actions_new"], run_id),
        )
    return counts


def last_successful_scrape(jurisdiction: str, session_name: str,
                           db_path: str = DEFAULT_DB) -> datetime | None:
    """Return the started_at of the most-recent finished scrape that stored a
    bill of this session, if any. Ignore overlapping runs because the bill's
    timestamp alone cannot identify which run wrote it. One that never finished
    counts as running for a day, so that an interrupted run doesn't hide every
    later one.

    Used as the since-cursor by the federal scraper so we stop paginating
    once Congress.gov returns bills from more than a day before our last touch.
    """
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            """
            SELECT started_at FROM scrape_runs r
             WHERE jurisdiction=? AND finished_at IS NOT NULL AND error IS NULL
               AND EXISTS (
                   SELECT 1 FROM bills b JOIN sessions s ON s.id = b.session_id
                    WHERE s.jurisdiction = r.jurisdiction AND s.name=?
                      AND b.last_scraped_at BETWEEN r.started_at AND r.finished_at)
               AND NOT EXISTS (
                   SELECT 1 FROM scrape_runs other
                    WHERE other.jurisdiction = r.jurisdiction AND other.id <> r.id
                      AND other.started_at <= r.finished_at
                      AND coalesce(other.finished_at, datetime(other.started_at, '+1 day'))
                          >= r.started_at)
             ORDER BY started_at DESC LIMIT 1
            """,
            (jurisdiction, session_name),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    # SQLite datetime('now') is UTC. The scraper takes a cursor as Washington time.
    started = datetime.fromisoformat(row["started_at"]).replace(tzinfo=UTC)
    return started.astimezone(ZoneInfo("America/New_York")).replace(tzinfo=None)


def write(result: ScrapeResult, db_path: str = DEFAULT_DB) -> dict[str, int]:
    """Persist a ScrapeResult. Returns counts for the audit log."""
    counts = {"bills_seen": len(result.bills), "bills_new": 0, "actions_new": 0}

    with connect(db_path) as conn:
        session_id = _upsert_session(conn, result)

        for bill in result.bills:
            bill_id, is_new = _upsert_bill(conn, bill, session_id)
            if is_new:
                counts["bills_new"] += 1
            counts["actions_new"] += _insert_actions(conn, bill_id, bill.actions)
            _upsert_versions(conn, bill_id, bill)
            _refresh_current_status(conn, bill_id)

        conn.execute(
            """
            INSERT INTO scrape_runs (id, jurisdiction, finished_at,
                                     bills_seen, bills_new, actions_new)
            VALUES (?, ?, datetime('now'), ?, ?, ?)
            """,
            (
                _new_id(),
                result.jurisdiction,
                counts["bills_seen"],
                counts["bills_new"],
                counts["actions_new"],
            ),
        )

    return counts


def _upsert_session(conn: sqlite3.Connection, result: ScrapeResult) -> str:
    row = conn.execute(
        "SELECT id FROM sessions WHERE jurisdiction = ? AND name = ?",
        (result.jurisdiction, result.session.name),
    ).fetchone()
    if row:
        conn.execute(
            """
            UPDATE sessions
               SET start_date = COALESCE(?, start_date),
                   end_date   = COALESCE(?, end_date),
                   is_current = ?
             WHERE id = ?
            """,
            (
                result.session.start_date.isoformat() if result.session.start_date else None,
                result.session.end_date.isoformat() if result.session.end_date else None,
                1 if result.session.is_current else 0,
                row["id"],
            ),
        )
        return row["id"]
    new_id = _new_id()
    conn.execute(
        """
        INSERT INTO sessions (id, jurisdiction, name, start_date, end_date, is_current)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            new_id,
            result.jurisdiction,
            result.session.name,
            result.session.start_date.isoformat() if result.session.start_date else None,
            result.session.end_date.isoformat() if result.session.end_date else None,
            1 if result.session.is_current else 0,
        ),
    )
    return new_id


def _upsert_bill(
    conn: sqlite3.Connection, bill: Bill, session_id: str
) -> tuple[str, bool]:
    existing = conn.execute(
        """
        SELECT id FROM bills
         WHERE jurisdiction = ? AND session_id = ?
           AND chamber = ?      AND number = ?
        """,
        (bill.jurisdiction, session_id, bill.chamber.value, bill.number),
    ).fetchone()

    sponsors_json = json.dumps([s.model_dump() for s in bill.sponsors])
    subjects_json = json.dumps(bill.subjects)

    if existing:
        conn.execute(
            """
            UPDATE bills
               SET title           = COALESCE(?, title),
                   summary         = COALESCE(?, summary),
                   subjects        = ?,
                   sponsors        = ?,
                   source_url      = ?,
                   kind            = ?,
                   last_scraped_at = datetime('now')
             WHERE id = ?
            """,
            (
                bill.title, bill.summary, subjects_json, sponsors_json,
                bill.source_url, bill.kind.value, existing["id"],
            ),
        )
        return existing["id"], False

    new_id = _new_id()
    conn.execute(
        """
        INSERT INTO bills (id, jurisdiction, session_id, chamber, number,
                           title, summary, subjects, sponsors, source_url, kind)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            new_id, bill.jurisdiction, session_id, bill.chamber.value, bill.number,
            bill.title, bill.summary, subjects_json, sponsors_json, bill.source_url,
            bill.kind.value,
        ),
    )
    return new_id, True


def _insert_actions(
    conn: sqlite3.Connection, bill_id: str, actions: list[BillAction]
) -> int:
    if not actions:
        return 0
    # An existing SQLite database can still hold rows with older fingerprints.
    older, dated_texts = set(), set()
    for occurred_at, text, chamber, stored_fp in conn.execute(
        "SELECT occurred_at, action_text, chamber, fingerprint FROM bill_actions WHERE bill_id = ?",
        (bill_id,),
    ):
        if not stored_fp.startswith(UNDATED_ACTION):
            dated_texts.add((chamber, text))
            if not stored_fp.startswith(DATED_ACTION):
                older.add(action_fingerprint(occurred_at, text, chamber))
    inserted = 0
    for action in actions:
        fp = action_fingerprint(
            None if action.undated else action.occurred_at, action.action_text, action.chamber)
        # As in a sync, a stored dated row stands for an undated action with its text.
        chamber = action.chamber.value if action.chamber else None
        if fp in older or (action.undated and (chamber, action.action_text) in dated_texts):
            continue
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO bill_actions
                (id, bill_id, occurred_at, chamber, action_text,
                 normalized_status, source_url, fingerprint)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _new_id(),
                bill_id,
                action.occurred_at.isoformat(),
                chamber,
                action.action_text,
                action.normalized_status.value if action.normalized_status else None,
                action.source_url,
                fp,
            ),
        )
        if cur.rowcount > 0:
            inserted += 1
    return inserted


def _upsert_versions(conn: sqlite3.Connection, bill_id: str, bill: Bill) -> None:
    versions = bill.versions
    if bill.jurisdiction == "us-dc":
        versions = dc_documents.record_versions(conn, bill_id, versions)
    for v in versions:
        existing = conn.execute(
            "SELECT id FROM bill_versions WHERE bill_id = ? AND label = ?",
            (bill_id, v.label),
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE bill_versions SET source_url = ?, format = ? WHERE id = ?",
                (v.source_url, v.format, existing["id"]),
            )
        else:
            conn.execute(
                """
                INSERT INTO bill_versions (id, bill_id, label, source_url, format)
                VALUES (?, ?, ?, ?, ?)
                """,
                (_new_id(), bill_id, v.label, v.source_url, v.format),
            )


def _refresh_current_status(conn: sqlite3.Connection, bill_id: str) -> None:
    """Use the highest-ranked action, keeping the first inserted on ties."""
    rows = conn.execute(
        """
        SELECT normalized_status, occurred_at
          FROM bill_actions
         WHERE bill_id = ? AND normalized_status IS NOT NULL
         ORDER BY rowid
        """,
        (bill_id,),
    ).fetchall()
    best_rank = STATUS_ORDER[NormalizedStatus.UNKNOWN]
    best: tuple[str, str | None] = (NormalizedStatus.UNKNOWN.value, None)
    for row in rows:
        status = NormalizedStatus(row["normalized_status"])
        rank = STATUS_ORDER[status]
        if rank > best_rank:
            best_rank = rank
            best = (status.value, row["occurred_at"])
    conn.execute(
        "UPDATE bills SET current_status = ?, current_status_at = ? WHERE id = ?",
        (*best, bill_id),
    )


def refresh_states(jurisdiction: str, db_path: str = DEFAULT_DB) -> dict[str, RefreshState]:
    """One jurisdiction's saved refresh state, by session name."""
    with connect(db_path) as conn:
        rows = conn.execute(
            "SELECT session_name, feed_cursor, pending FROM refresh_state WHERE jurisdiction = ?",
            (jurisdiction,),
        ).fetchall()
    return {
        row["session_name"]: RefreshState(
            feed_cursor=row["feed_cursor"], pending=json.loads(row["pending"])
        )
        for row in rows
    }


def read_refresh_state(
    jurisdiction: str, session_name: str, db_path: str = DEFAULT_DB
) -> RefreshState | None:
    return refresh_states(jurisdiction, db_path).get(session_name)


def write_refresh_state(
    jurisdiction: str, session_name: str, state: RefreshState, db_path: str = DEFAULT_DB
) -> None:
    with connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO refresh_state (jurisdiction, session_name, feed_cursor, pending)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (jurisdiction, session_name) DO UPDATE
               SET feed_cursor = excluded.feed_cursor,
                   pending     = excluded.pending,
                   updated_at  = datetime('now')
            """,
            (jurisdiction, session_name, state.feed_cursor, json.dumps(state.pending)),
        )
