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
from pathlib import Path

from typing import Iterator
from datetime import datetime, timezone

from .models import Bill, BillAction, NormalizedStatus, ScrapeResult, Session, STATUS_ORDER

# Fingerprint prefixes. Rows from before these schemes hold a bare hash of a
# random local bill id, the time and the text, which no later run reproduces.
ACTION_SCHEME = "a1:"
UNDATED_ACTION_SCHEME = "u1:"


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


def action_instant(occurred_at: datetime) -> datetime:
    """An action's moment in UTC.

    The action identity convention treats a time with no zone as UTC.
    """
    if occurred_at.tzinfo is None:
        return occurred_at.replace(tzinfo=timezone.utc)
    return occurred_at.astimezone(timezone.utc)


def action_fingerprint(occurred_at: datetime, action_text: str, *,
                       undated: bool = False) -> str:
    """What identifies an action on its bill, in every scrape of that bill.

    The unique key is (bill_id, fingerprint), so the hash leaves the bill out.
    It has to: every CI run starts from an empty SQLite that gives each bill a
    new random id, and a hash of that id never matches a later run's.

    An action counts as the same when it has the same moment and text. Chamber,
    status and source URL stay out, because a scraper fix can change those on an
    action that already happened. An undated action goes by its text alone (see
    BillAction.undated).

    supabase/manual/bill_action_cleanup.sql computes the same hash in SQL, and
    tests/test_bill_action_cleanup.py holds the two together.
    """
    if undated:
        return UNDATED_ACTION_SCHEME + hashlib.sha256(action_text.encode()).hexdigest()
    moment = action_instant(occurred_at).replace(tzinfo=None).isoformat(timespec="microseconds")
    return ACTION_SCHEME + hashlib.sha256(f"{moment}\n{action_text}".encode()).hexdigest()


def is_undated_fingerprint(fingerprint: str) -> bool:
    return fingerprint.startswith(UNDATED_ACTION_SCHEME)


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

    for bill in bills_iter:
        with connect(db_path) as conn:
            bill_id, is_new = _upsert_bill(conn, bill, session_id)
            if is_new:
                counts["bills_new"] += 1
            counts["actions_new"] += _insert_actions(conn, bill_id, bill.actions)
            _upsert_versions(conn, bill_id, bill.versions)
            _refresh_current_status(conn, bill_id)
            counts["bills_seen"] += 1
            # Periodically flush running totals onto scrape_runs so an
            # observer (or interrupted shell) can see progress mid-run.
            if counts["bills_seen"] % 25 == 0:
                conn.execute(
                    """
                    UPDATE scrape_runs
                       SET bills_seen=?, bills_new=?, actions_new=?
                     WHERE id=?
                    """,
                    (counts["bills_seen"], counts["bills_new"],
                     counts["actions_new"], run_id),
                )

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


def last_successful_scrape(jurisdiction: str,
                           db_path: str = DEFAULT_DB) -> datetime | None:
    """Return the started_at of the most-recent finished scrape, if any.

    Used as the since-cursor by the federal scraper so we stop paginating
    once Congress.gov returns bills older than our last touch.
    """
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            """
            SELECT started_at FROM scrape_runs
             WHERE jurisdiction=? AND finished_at IS NOT NULL AND error IS NULL
             ORDER BY started_at DESC LIMIT 1
            """,
            (jurisdiction,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    return datetime.fromisoformat(row["started_at"])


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
            _upsert_versions(conn, bill_id, bill.versions)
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
    legacy_write = None
    if any(action.legacy_occurred_at is not None for action in actions):
        if conn.execute("PRAGMA table_info(bill_action_legacy_times)").fetchone():
            legacy_write = """
                INSERT INTO bill_action_legacy_times (bill_id, fingerprint, legacy_occurred_at)
                VALUES (:bill_id, :fingerprint, :legacy_occurred_at)
                ON CONFLICT (bill_id, fingerprint) DO NOTHING
            """
        elif any(column[1] == "legacy_occurred_at"
                 for column in conn.execute("PRAGMA table_info(bill_actions)")):
            # An earlier version of migration 063 stored the candidate on the action.
            legacy_write = """
                UPDATE bill_actions SET legacy_occurred_at = :legacy_occurred_at
                WHERE bill_id = :bill_id AND fingerprint = :fingerprint AND legacy_occurred_at IS NULL
            """
    inserted = 0
    for action in actions:
        fp = action_fingerprint(action.occurred_at, action.action_text,
                                undated=action.undated)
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
                action.chamber.value if action.chamber else None,
                action.action_text,
                action.normalized_status.value if action.normalized_status else None,
                action.source_url,
                fp,
            ),
        )
        if cur.rowcount > 0:
            inserted += 1
        if legacy_write and action.legacy_occurred_at is not None:
            conn.execute(legacy_write, {
                "bill_id": bill_id,
                "fingerprint": fp,
                "legacy_occurred_at": action.legacy_occurred_at.isoformat(),
            })
    return inserted


def _upsert_versions(conn: sqlite3.Connection, bill_id: str, versions) -> None:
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
