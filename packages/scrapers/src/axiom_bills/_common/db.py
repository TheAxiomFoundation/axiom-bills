"""Writer: ScrapeResult → SQLite.

Upserts bills by (jurisdiction, session, chamber, number). Keeps one action
row per fingerprint, so a re-scrape adds no row for a stored action; it can
update that row's metadata, and an undated action's date to an earlier one
seen, as _insert_actions settles the copies. In one file that metadata only
moves up action_rank, so a scraper fix that lowers a status lands through
`reclassify` or a fresh file, as each CI refresh starts with. A fix that changes
a dated action's chamber needs the fresh file: the chamber is part of what names
the action, so in a kept file it adds a row. After actions land, refresh
bill.current_status from the highest-ranked action.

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
from typing import Iterable, Iterator, Mapping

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

# Fingerprint prefixes: a dated action goes by its moment, chamber and text, an
# undated one by its text. Two kinds of row are older. EVENT_SCHEME (#109) hashes
# a moment and a text, with no chamber, and was written for undated actions too.
# Before it came a bare hash of a random local bill id, the time and the text,
# which only a run on the SQLite file that made the id can reproduce.
ACTION_SCHEME = "a2:"
UNDATED_ACTION_SCHEME = "u1:"
EVENT_SCHEME = "a1:"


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
        return occurred_at.replace(tzinfo=UTC)
    return occurred_at.astimezone(UTC)


def _moment(occurred_at: datetime) -> str:
    return action_instant(occurred_at).replace(tzinfo=None).isoformat(timespec="microseconds")


def action_fingerprint(occurred_at: datetime, action_text: str, chamber: Chamber | str | None, *,
                       undated: bool = False) -> str:
    """What identifies an action on its bill, in every scrape of that bill.

    The unique key is (bill_id, fingerprint), so the hash leaves the bill out.
    It has to: every CI run starts from an empty SQLite that gives each bill a
    new random id, and a hash of that id never matches a later run's.

    An action counts as the same when it has the same moment, chamber and text:
    both chambers can pass a bill on one day, in the same words. Status and
    source URL stay out, because a scraper fix can change those on an action
    that already happened. A fix can change a chamber too, so before the sync
    adds an action it looks for a stored one to correct (_counterparts in
    supabase_sync.py). An undated action goes by its text alone (see
    BillAction.undated).

    supabase/manual/bill_action_cleanup.sql computes the same hash in SQL, and
    tests/test_bill_action_cleanup.py holds the two together.
    """
    if undated:
        return UNDATED_ACTION_SCHEME + hashlib.sha256(action_text.encode()).hexdigest()
    named = f"{_moment(occurred_at)}\n{getattr(chamber, 'value', chamber) or ''}\n{action_text}"
    return ACTION_SCHEME + hashlib.sha256(named.encode()).hexdigest()


def event_fingerprint(occurred_at: datetime, action_text: str) -> str:
    """The moment and text of an action, as #109 named it: a row under this name
    can stand for an action in any chamber."""
    return EVENT_SCHEME + hashlib.sha256(f"{_moment(occurred_at)}\n{action_text}".encode()).hexdigest()


def is_undated_fingerprint(fingerprint: str) -> bool:
    return fingerprint.startswith(UNDATED_ACTION_SCHEME)


ACTION_METADATA = ("chamber", "normalized_status", "source_url")


_STATUS_RANK = {status.value: rank for status, rank in STATUS_ORDER.items()}


def _value_rank(value: object) -> tuple[bool, str]:
    """A missing value sorts below every text, the text "None" included."""
    return (value is not None, "" if value is None else str(value))


def _status_rank(value: object) -> tuple[bool, int, str]:
    """Legislative progress, as the bill's status roll-up ranks it, then the text."""
    value = getattr(value, "value", value)
    return (value is not None, -1 if value is None else _STATUS_RANK.get(str(value), -1),
            "" if value is None else str(value))


def action_rank(row: Mapping[str, object]) -> tuple:
    """Sort key among copies of one action, so their order never decides.

    The status comes first, by STATUS_ORDER, so a copy never moves an action,
    and with it the bill, back to an earlier stage. The chamber and URL follow,
    then the moment and its spelling. An undated action takes the first date
    seen apart from this, so a stored row that already merged earlier copies
    ranks by the metadata it kept, and merging in any order or in any number of
    steps gives one result.
    """
    occurred = row["occurred_at"]
    moment = occurred if isinstance(occurred, datetime) else datetime.fromisoformat(str(occurred))
    return (_status_rank(row["normalized_status"]), _value_rank(row["chamber"]),
            _value_rank(row["source_url"]), action_instant(moment),
            _value_rank(occurred if isinstance(occurred, str) else moment.isoformat()))


def first_seen(values: Iterable[str]) -> str:
    """The earliest of an undated action's dates, ties going to the lower spelling."""
    return min(values, key=lambda value: (action_instant(datetime.fromisoformat(value)), value))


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
    """Store one row per action, whatever order its copies arrive in.

    The copies of an action share its fingerprint. The stored row and this
    scrape's copies settle together: the metadata action_rank ranks highest
    (the furthest status first), and for an undated action the first date
    seen. Returns the number of new rows.

    A SQLite file can hold rows from before these schemes. Such a row stands
    for the dated action at its moment, chamber and text, so a replay adds no
    copy beside it.
    """
    copies: dict[str, list[dict]] = {}
    for action in actions:
        fp = action_fingerprint(action.occurred_at, action.action_text, action.chamber,
                                undated=action.undated)
        copies.setdefault(fp, []).append({
            "occurred_at": action.occurred_at.isoformat(),
            "chamber": action.chamber.value if action.chamber else None,
            "action_text": action.action_text,
            "normalized_status": action.normalized_status.value if action.normalized_status else None,
            "source_url": action.source_url,
        })
    columns = ("id", "occurred_at", *ACTION_METADATA)
    older: dict[str, tuple] = {}
    for *row, text in conn.execute(
        f"SELECT {', '.join(columns)}, action_text FROM bill_actions"
        " WHERE bill_id = ? AND substr(fingerprint, 1, 3) NOT IN (?, ?) ORDER BY rowid",
        (bill_id, ACTION_SCHEME, UNDATED_ACTION_SCHEME),
    ):
        _, occurred_at, chamber, *_ = row
        older.setdefault(action_fingerprint(datetime.fromisoformat(occurred_at), text, chamber), tuple(row))
    inserted = 0
    for fp, rows in copies.items():
        found = conn.execute(
            f"SELECT {', '.join(columns)} FROM bill_actions WHERE bill_id = ? AND fingerprint = ?",
            (bill_id, fp),
        ).fetchone() or older.get(fp)
        stored = dict(zip(columns, found)) if found else None
        candidates = [*rows, stored] if stored else rows
        chosen = max(candidates, key=action_rank)
        occurred_at = (first_seen(row["occurred_at"] for row in candidates)
                       if is_undated_fingerprint(fp) else chosen["occurred_at"])
        values = (occurred_at, *(chosen[c] for c in ACTION_METADATA))
        if stored is None:
            conn.execute(
                """
                INSERT INTO bill_actions
                    (id, bill_id, occurred_at, chamber, normalized_status,
                     source_url, action_text, fingerprint)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (_new_id(), bill_id, *values, rows[0]["action_text"], fp),
            )
            inserted += 1
        elif values != tuple(stored[c] for c in columns[1:]):
            conn.execute(
                """
                UPDATE bill_actions
                   SET occurred_at = ?, chamber = ?, normalized_status = ?, source_url = ?
                 WHERE id = ?
                """,
                (*values, stored["id"]),
            )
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
