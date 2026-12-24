"""Sync local SQLite → Supabase Postgres for the bills schema.

Reads the local axiom_bills.sqlite database, transforms each table to
the Postgres shape, and upserts into the matching ``bills.*`` table on
the Supabase project pointed at by:

    SUPABASE_URL          — https://<project>.supabase.co
    SUPABASE_SERVICE_KEY  — secret or legacy service-role key (never anon)

The script is idempotent: runs as many times as you like, mutates only
the rows whose primary key matches. It also precomputes per-bill diffs
into the ``bills.bills.diffs`` JSONB column so the frontend can fetch
finished diff data without any API service.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
import uuid
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from typing import Any

import httpx

from .db import (
    DATED_ACTION,
    EVENT,
    UNDATED_ACTION,
    action_fingerprint,
    action_instant,
    event_fingerprint,
    refresh_states,
    write_refresh_state,
)
from .models import RefreshState
from .section_preservation import (
    has_corpus_miss,
    preserve_stored_sections,
    touch_flags,
)
from .supabase_headers import project_headers, redact_key
from .version_rank import stage_rank

# Supabase/PostgREST occasionally times out or returns a transient 5xx on a
# big write (large bills batches carry the diffs JSONB). Retry those with
# backoff so a single blip doesn't fail the whole nightly refresh.
_RETRY_STATUS = {408, 429, 502, 503, 504}


def _send_with_retry(
    send: Callable[[], httpx.Response],
    *,
    what: str,
    attempts: int = 4,
    base_delay: float = 2.0,
) -> httpx.Response:
    last_exc: Exception | None = None
    for attempt in range(attempts):
        try:
            resp = send()
        except httpx.RequestError as exc:
            last_exc = exc
            if not isinstance(exc, httpx.TransportError) or attempt == attempts - 1:
                # Keep request headers and any echoed project key out of tracebacks.
                raise type(exc)(redact_key(str(exc), SUPABASE_KEY)) from None
            time.sleep(base_delay * (2 ** attempt))
            continue
        if resp.status_code in _RETRY_STATUS and attempt < attempts - 1:
            time.sleep(base_delay * (2 ** attempt))
            continue
        return resp
    assert last_exc is not None
    raise last_exc


SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_SERVICE_KEY", "")

REST = f"{SUPABASE_URL}/rest/v1" if SUPABASE_URL else None


def _client() -> httpx.Client:
    if not SUPABASE_URL or not SUPABASE_KEY:
        raise RuntimeError(
            "Set SUPABASE_URL and SUPABASE_SERVICE_KEY env vars before running."
        )
    return httpx.Client(
        base_url=REST,
        headers={
            **project_headers(SUPABASE_KEY),
            "Content-Profile": "bills",   # writes into the `bills` schema
            "Accept-Profile": "bills",
            "Content-Type": "application/json",
            "Prefer": "resolution=merge-duplicates,return=minimal",
        },
        timeout=60.0,
    )


def _chunks(seq: list, n: int) -> Iterable[list]:
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def _select_all(client: httpx.Client, table: str, params: dict[str, str]) -> list[dict]:
    rows: list[dict] = []
    page_size = 1000
    start = 0
    while True:
        end = start + page_size - 1
        resp = _send_with_retry(
            lambda start=start, end=end: client.get(
                f"/{table}",
                params=params,
                headers={"Range": f"{start}-{end}"},
            ),
            what=f"read {table}",
        )
        if resp.status_code >= 300:
            raise RuntimeError(
                f"Supabase read from {table} failed ({resp.status_code}): "
                f"{redact_key(resp.text, SUPABASE_KEY)[:500]}"
            )
        batch = resp.json()
        rows.extend(batch)
        if len(batch) < page_size:
            return rows
        start += page_size


def _remote_rows_by_in(
    client: httpx.Client,
    table: str,
    *,
    select: str,
    column: str,
    values: Iterable[str],
    chunk: int = 100,
) -> list[dict]:
    unique_values = sorted({value for value in values if value})
    rows: list[dict] = []
    for batch in _chunks(unique_values, chunk):
        rows.extend(_select_all(
            client,
            table,
            {
                "select": select,
                column: f"in.({','.join(batch)})",
                # Order by the FILTER column (then id for stable Range
                # pagination), not id alone. Ordering by id.asc let Postgres
                # walk the id PK index applying the `column in (...)` filter
                # row-by-row until it filled the 1000-row window; on a large
                # child table like bill_actions that scan grew into a 57014
                # statement timeout. Leading with the filter column forces the
                # planner onto the index that already covers it
                # (e.g. idx_actions_bill_occurred on bill_actions(bill_id,...)),
                # so it probes just the matching rows.
                "order": "id.asc" if column == "id" else f"{column}.asc,id.asc",
            },
        ))
    return rows


def _upsert(client: httpx.Client, table: str, rows: list[dict], *,
            on_conflict: str | None = None, chunk: int = 500) -> int:
    if not rows:
        return 0
    written = 0
    for batch in _chunks(rows, chunk):
        params = {}
        if on_conflict:
            params["on_conflict"] = on_conflict
        payload = json.dumps(batch)
        resp = _send_with_retry(
            lambda params=params, payload=payload: client.post(f"/{table}", params=params, content=payload),
            what=f"write {table}",
        )
        if resp.status_code >= 300:
            raise RuntimeError(
                f"Supabase write to {table} failed ({resp.status_code}): "
                f"{redact_key(resp.text, SUPABASE_KEY)[:500]}"
            )
        written += len(batch)
    return written


def _names_a_missing_table(message: str) -> bool:
    return ("PGRST205" in message or "Could not find the table" in message
            or ("relation" in message and "does not exist" in message))


def _tolerate_missing_table(step: Callable[[], int], *, table: str,
                            migration: str) -> int:
    """Run one sync step, skipping it when the REMOTE table is missing.

    The newer tables (encoding_graphs, bill_reconciliations,
    encode_queue) ship as supabase/migrations/*.sql pasted manually into
    Studio (per the README) — a project that hasn't applied them yet
    must degrade to a warning, mirroring how the local reads tolerate a
    missing SQLite table. PostgREST reports an undefined relation as
    PGRST205 / "Could not find the table"; any other error still raises.
    """
    try:
        return step()
    except RuntimeError as exc:
        if _names_a_missing_table(str(exc)):
            print(
                f"WARNING: remote table {table} missing — apply "
                f"supabase/migrations/{migration} in the Supabase SQL "
                "editor; skipping this step.",
                file=sys.stderr,
            )
            return 0
        raise


def _local(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _rows(local: sqlite3.Connection, sql: str) -> list[dict]:
    return [dict(r) for r in local.execute(sql).fetchall()]


def _has_column(local: sqlite3.Connection, table: str, column: str) -> bool:
    return any(r["name"] == column for r in local.execute(f"PRAGMA table_info({table})"))


def _bool(v) -> bool:
    return bool(v) if v not in (None, "") else False


def _remote_session_ids(
    client: httpx.Client, local_rows: list[sqlite3.Row],
) -> tuple[dict[str, str], set[str]]:
    """Map local sessions with the same jurisdiction and name remotely.

    Return all remote session IDs alongside the matches so bill mapping can
    distinguish a re-keyed session from a different session.
    """
    remote_rows = _remote_rows_by_in(
        client,
        "sessions",
        select="id,jurisdiction,name",
        column="jurisdiction",
        values=(r["jurisdiction"] for r in local_rows),
    )
    existing = {
        (r["jurisdiction"], r["name"]): r["id"]
        for r in remote_rows
    }
    mapping = {
        r["id"]: existing[key]
        for r in local_rows
        if (key := (r["jurisdiction"], r["name"])) in existing
    }
    return mapping, {r["id"] for r in remote_rows}


def _map_bill_ids(rows: list[dict], remote_rows: list[dict],
                  known_remote_sessions: set[str]) -> dict[str, str]:
    """Pure mapping logic (extracted for testability): local bill id →
    remote bill id where the same bill already exists remotely."""
    existing = {
        (r["jurisdiction"], r["session_id"], r["chamber"], r["number"]): r["id"]
        for r in remote_rows
    }
    mapped = {
        r["id"]: existing.get(
            (r["jurisdiction"], r["session_id"], r["chamber"], r["number"]),
            r["id"],
        )
        for r in rows
    }
    missing_rows = [r for r in rows if mapped[r["id"]] == r["id"]]
    if not missing_rows:
        return mapped

    # Fallback for bills whose remote session_id differs from the local
    # one because the session was RE-KEYED (local session name unknown
    # remotely): match on (jurisdiction, chamber, number) when
    # unambiguous, so an upsert can't rewrite a bill PK that child rows
    # already reference.
    #
    # Crucially NOT applied when the local row's session exists remotely:
    # bill numbers repeat across Congresses (H.R.7024 exists in the 118th
    # and the 119th as unrelated bills), and adopting the other
    # Congress's PK for a natural key that won't match it produced a
    # 23505 insert crash. A session-matched miss is a genuinely new bill.
    fallback: dict[tuple[Any, ...], str | None] = {}
    for r in remote_rows:
        key = (r["jurisdiction"], r["chamber"], r["number"])
        if key in fallback:
            fallback[key] = None
        else:
            fallback[key] = r["id"]

    for r in missing_rows:
        if r["session_id"] in known_remote_sessions:
            continue  # known session, no exact match → new bill
        key = (r["jurisdiction"], r["chamber"], r["number"])
        if fallback.get(key):
            mapped[r["id"]] = fallback[key]
    return mapped


def _remote_bill_ids(client: httpx.Client, rows: list[dict],
                     known_remote_sessions: set[str] | None = None) -> dict[str, str]:
    return _map_bill_ids(rows, _remote_bills(client, rows), known_remote_sessions or set())


def _remote_bills(client: httpx.Client, rows: list[dict]) -> list[dict]:
    # Look up existing remote bills by JURISDICTION, not session_id.
    # bills.session_id has no index, so a `session_id=in.(...)` lookup is a
    # full-table sequential scan that timed out (57014) once the table grew.
    # jurisdiction is indexed (idx_bills_jurisdiction_status), and a sync only
    # ever covers a single jurisdiction, so this one query is both fast and
    # sufficient — we derive the precise key match and the ambiguity-safe
    # fallback from the same rows instead of issuing a second query.
    return _remote_rows_by_in(
        client,
        "bills",
        select="id,jurisdiction,session_id,chamber,number",
        column="jurisdiction",
        values=(r["jurisdiction"] for r in rows),
    )


def _remote_child_ids(
    client: httpx.Client,
    table: str,
    *,
    rows: list[dict],
    select: str,
    key_columns: tuple[str, ...],
) -> dict[str, str]:
    remote_rows = _remote_rows_by_in(
        client,
        table,
        select=f"id,bill_id,{select}",
        column="bill_id",
        values=(r["bill_id"] for r in rows),
    )
    existing = {
        tuple(r[column] for column in ("bill_id", *key_columns)): r["id"]
        for r in remote_rows
    }
    return {
        r["id"]: existing.get(
            tuple(r[column] for column in ("bill_id", *key_columns)),
            r["id"],
        )
        for r in rows
    }


def _action_rows(
    client: httpx.Client, local: sqlite3.Connection, bill_id_map: dict[str, str],
) -> tuple[list[dict], dict[tuple[str, str], str]]:
    """The rows to write, and the stored date of each undated action.

    The rows are actions not stored yet, and stored ones whose status or source
    URL changed. The dates go by remote bill id and fingerprint.

    A stored row matches only an action of its own chamber. When a scrape gives
    another chamber, nothing here tells a correction from a second action, so
    the stored row stays as it is and the new one goes in beside it.

    An undated action is left out, and updates nothing, when a dated row of its
    chamber has its text: that row may be an old copy or a real event. Its date
    is that of its own stored row, or else of the earliest such dated row.
    """
    actions: dict[tuple[str, str], dict] = {}
    dated_texts: dict[tuple[str, str | None, str], datetime] = {}

    def add_dated(row: dict) -> None:
        text = (row["bill_id"], row["chamber"], row["action_text"])
        when = action_instant(row["occurred_at"])
        dated_texts[text] = min(when, dated_texts.get(text, when))

    for row in local.execute("""
        SELECT id, bill_id, occurred_at, chamber, action_text,
               normalized_status, source_url, fingerprint, ingested_at
          FROM bill_actions
    """):
        row = dict(row, bill_id=bill_id_map[row["bill_id"]],
                   occurred_at=action_instant(row["occurred_at"]).isoformat())
        if not row["fingerprint"].startswith(UNDATED_ACTION):
            # A database from before this scheme still holds older fingerprints.
            row["fingerprint"] = action_fingerprint(
                row["occurred_at"], row["action_text"], row["chamber"])
            add_dated(row)
        # Send each conflict key at most once: two local bills can map to one.
        actions.setdefault((row["bill_id"], row["fingerprint"]), row)

    by_fingerprint: dict[tuple[str, str], dict] = {}
    by_content: dict[tuple[str, str], dict] = {}
    for row in _remote_rows_by_in(
        client, "bill_actions",
        select=("id,bill_id,occurred_at,chamber,action_text,normalized_status,"
                "source_url,fingerprint,ingested_at"),
        column="bill_id", values=(bill_id for bill_id, _ in actions),
    ):
        by_fingerprint[row["bill_id"], row["fingerprint"]] = row
        if not row["fingerprint"].startswith(UNDATED_ACTION):
            add_dated(row)
        if not row["fingerprint"].startswith((DATED_ACTION, UNDATED_ACTION, EVENT)):
            # Only a bare hash is matched by the stored time. An a1 or a2 name
            # holds the right moment even if Postgres read a time with no zone in
            # another one, and the time of a u1 row is only a stand-in.
            fp = action_fingerprint(row["occurred_at"], row["action_text"], row["chamber"])
            by_content[row["bill_id"], fp] = row

    rows, undated_since = [], {}
    for key, action in actions.items():
        bill_id, fp = key
        stored = by_fingerprint.get(key)
        if fp.startswith(UNDATED_ACTION):
            # Earlier syncs stored these under the time of each scrape.
            dated = dated_texts.get((bill_id, action["chamber"], action["action_text"]))
            if stored is not None:
                undated_since[key] = stored["occurred_at"]
            elif dated is not None:
                undated_since[key] = dated.isoformat()
            if dated is not None:
                continue
        elif stored is None:
            stored = by_fingerprint.get(
                (bill_id, event_fingerprint(action["occurred_at"], action["action_text"])))
            if stored is None or stored["chamber"] != action["chamber"]:
                stored = by_content.get(key)
        if stored is not None:
            if all(stored[field] == action[field] for field in ("normalized_status", "source_url")):
                continue
            # The update must target the stored row's own conflict key.
            for field in ("id", "occurred_at", "fingerprint", "ingested_at"):
                action[field] = stored[field]
        rows.append(action)
    return rows, undated_since


def _status_actions(local: sqlite3.Connection) -> dict[str, str]:
    """The fingerprint of the action that gave each local bill its status."""
    found: dict[str, str] = {}
    for bill_id, fingerprint in local.execute("""
        SELECT b.id, a.fingerprint
          FROM bills b
          JOIN bill_actions a ON a.bill_id = b.id
                             AND a.normalized_status = b.current_status
                             AND a.occurred_at = b.current_status_at
         ORDER BY a.rowid
    """):
        found.setdefault(bill_id, fingerprint)
    return found


def _stored_diffs_by_bill(
    client: httpx.Client, remote_bill_ids: Iterable[str],
) -> dict[str, dict]:
    """Remote ``diffs`` (and when they were written) keyed by bill id.

    Small chunks: each row carries the whole diffs JSONB.
    """
    stored: dict[str, dict] = {}
    unique_ids = sorted({bill_id for bill_id in remote_bill_ids if bill_id})
    for batch in _chunks(unique_ids, 20):
        for row in _select_all(client, "bills", {
            "select": "id,diffs,last_scraped_at",
            "id": f"in.({','.join(batch)})",
            "order": "id.asc",
        }):
            if row.get("diffs"):
                stored[row["id"]] = row
    return stored


def _preserve_into_rows(client: httpx.Client, bills_rows: list[dict]) -> int:
    """Write-boundary backstop for ``hydrate-diffs``.

    ``bills_rows`` already carry remote ids. Any row about to overwrite a
    remote section that had matched corpus text with a corpus miss gets
    the stored section back (see section_preservation). After
    ``hydrate-diffs`` it keeps nothing, but it is not free: a bill that
    still holds a miss the stored payload never matched stays a
    candidate, so its stored row is read again.
    """
    candidates = [r for r in bills_rows if has_corpus_miss(r.get("diffs"))]
    if not candidates:
        return 0
    stored = _stored_diffs_by_bill(client, (r["id"] for r in candidates))
    preserved = 0
    for row in candidates:
        remote = stored.get(row["id"])
        if remote is None:
            continue
        merged, kept = preserve_stored_sections(
            row["diffs"], remote["diffs"],
            stored_as_of=remote.get("last_scraped_at"),
        )
        if not kept:
            continue
        row["diffs"] = merged
        touches_corpus, touches_rulespec, needs_new = touch_flags(
            merged["sections"])
        if "touches_corpus" in row:
            row["touches_corpus"] = touches_corpus
            row["touches_rulespec"] = touches_rulespec
        if "needs_new_encoding" in row:
            row["needs_new_encoding"] = needs_new
        preserved += kept
    return preserved


BILL_KEY = ("jurisdiction", "session_id", "chamber", "number")


def sync(db_path: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    local = _local(db_path)
    with _client() as client:
        # 1. Jurisdictions — seeded by the migration but include our
        #    local ones in case they drift.
        rows = _rows(local,
            "SELECT code, name, level, source_url, coverage, created_at FROM jurisdictions")
        counts["jurisdictions"] = _upsert(
            client, "jurisdictions", rows, on_conflict="code"
        )

        # 2. Sessions
        session_rows = local.execute(
            "SELECT id, jurisdiction, name, start_date, end_date, is_current FROM sessions"
        ).fetchall()
        session_id_map, known_remote_sessions = _remote_session_ids(client, session_rows)
        rows = []
        for r in session_rows:
            rows.append({
                "id": session_id_map.get(r["id"], r["id"]),
                "jurisdiction": r["jurisdiction"],
                "name": r["name"],
                "start_date": r["start_date"],
                "end_date": r["end_date"],
                "is_current": _bool(r["is_current"]),
            })
        counts["sessions"] = _upsert(
            client, "sessions", rows, on_conflict="jurisdiction,name"
        )

        # 3. Bills — includes the diffs JSONB, but only when this run
        #    actually computed some. A run that skipped precompute-diffs
        #    (state matrix jobs, FETCH_TEXTS=false) has NULL everywhere
        #    locally, and shipping those NULLs would erase the diffs a
        #    previous run wrote to Supabase.
        include_diffs = (
            _has_column(local, "bills", "diffs")
            and local.execute(
                "SELECT 1 FROM bills WHERE diffs IS NOT NULL LIMIT 1"
            ).fetchone() is not None
        )
        # The touch flags travel with diffs — they're derived from it, so
        # a run that didn't recompute diffs has nothing true to say.
        include_flags = include_diffs and _has_column(
            local, "bills", "touches_rulespec")
        include_backlog = include_flags and _has_column(
            local, "bills", "needs_new_encoding")
        bills_rows: list[dict] = []
        diffs_expr = "diffs" if include_diffs else "NULL AS diffs"
        flags_expr = (", touches_corpus, touches_rulespec"
                      if include_flags else "")
        if include_backlog:
            flags_expr += ", needs_new_encoding"
        for r in local.execute(f"""
            SELECT id, jurisdiction, session_id, chamber, number, title, summary,
                   subjects, sponsors, source_url, current_status, current_status_at,
                   kind, first_seen_at, last_scraped_at, {diffs_expr}{flags_expr}
              FROM bills
        """):
            bills_rows.append({
                "id": r["id"],
                "jurisdiction": r["jurisdiction"],
                "session_id": session_id_map.get(r["session_id"], r["session_id"]),
                "chamber": r["chamber"],
                "number": r["number"],
                "title": r["title"],
                "summary": r["summary"],
                "subjects": json.loads(r["subjects"] or "[]"),
                "sponsors": json.loads(r["sponsors"] or "[]"),
                "source_url": r["source_url"],
                "current_status": r["current_status"],
                "current_status_at": r["current_status_at"],
                "kind": r["kind"],
                "first_seen_at": r["first_seen_at"],
                "last_scraped_at": r["last_scraped_at"],
                **({"diffs": json.loads(r["diffs"]) if r["diffs"] else None}
                   if include_diffs else {}),
                **({
                    "touches_corpus": _bool(r["touches_corpus"]),
                    "touches_rulespec": _bool(r["touches_rulespec"]),
                } if include_flags else {}),
                **({
                    "needs_new_encoding": _bool(r["needs_new_encoding"]),
                } if include_backlog else {}),
            })
        remote_bills = _remote_bills(client, bills_rows)
        bill_id_map = _map_bill_ids(bills_rows, remote_bills, known_remote_sessions)
        action_rows, undated_since = _action_rows(client, local, bill_id_map)
        status_actions = _status_actions(local)
        # last_scraped_at goes in last (step 12), because the next federal
        # refresh starts from the newest one. Until then a stored bill keeps its
        # own, and a new one, whose column can't be empty, gets 1970.
        stored_ids = {bill["id"] for bill in remote_bills}
        stored_bills, new_bills, scraped_at = [], [], []
        for row in bills_rows:
            status_action = status_actions.get(row["id"])
            row["id"] = bill_id_map[row["id"]]
            # An undated action gives the status the date of its stored row, so
            # that the bill and its history show the same one.
            row["current_status_at"] = undated_since.get(
                (row["id"], status_action), row["current_status_at"])
            scraped_at.append({column: row[column] for column in (
                "id", *BILL_KEY, "source_url", "last_scraped_at")})
            if row["id"] not in stored_ids:
                new_bills.append(row)
                row["last_scraped_at"] = "1970-01-01T00:00:00+00:00"
            else:
                stored_bills.append(row)
                del row["last_scraped_at"]
        if include_diffs:
            # A corpus miss must never overwrite a section an earlier run
            # matched to real text. hydrate-diffs does this before the
            # variants are computed; this is the fail-safe for a run that
            # skipped it.
            counts["sections_preserved"] = _preserve_into_rows(
                client, bills_rows)
        # Small chunk: each bill row carries the diffs JSONB, so big batches
        # produce multi-MB request bodies that time out server-side.
        # One request's rows must share their columns, so new bills go apart.
        counts["bills"] = sum(
            _upsert(client, "bills", rows, on_conflict=",".join(BILL_KEY), chunk=50)
            for rows in (stored_bills, new_bills)
        )

        # 4. Bill actions
        counts["bill_actions"] = _upsert(
            client, "bill_actions", action_rows,
            on_conflict="bill_id,fingerprint",
        )

        # 5. Bill versions
        rows = []
        for r in local.execute("""
            SELECT id, bill_id, label, source_url, format, text_sha256, fetched_at
              FROM bill_versions
        """):
            row = dict(r)
            row["bill_id"] = bill_id_map.get(row["bill_id"], row["bill_id"])
            rows.append(row)
        child_id_map = _remote_child_ids(
            client,
            "bill_versions",
            rows=rows,
            select="label",
            key_columns=("label",),
        )
        for row in rows:
            row["id"] = child_id_map[row["id"]]
        counts["bill_versions"] = _upsert(
            client, "bill_versions", rows, on_conflict="bill_id,label"
        )

        # 6. Bill texts — these are large but worth syncing so the
        #    frontend can show the latest version.
        rows = []
        for r in local.execute("""
            SELECT id, bill_id, version_label, source_url, format, text,
                   text_sha256, fetched_at
              FROM bill_texts
        """):
            row = dict(r)
            row["bill_id"] = bill_id_map.get(row["bill_id"], row["bill_id"])
            rows.append(row)
        child_id_map = _remote_child_ids(
            client,
            "bill_texts",
            rows=rows,
            select="version_label",
            key_columns=("version_label",),
        )
        for row in rows:
            row["id"] = child_id_map[row["id"]]
        counts["bill_texts"] = _upsert(
            client, "bill_texts", rows, on_conflict="bill_id,version_label", chunk=200
        )

        # 7. Bill citations
        rows = []
        for r in local.execute("""
            SELECT id, bill_id, raw, citation, source, extracted_at
              FROM bill_citations
        """):
            row = dict(r)
            row["bill_id"] = bill_id_map.get(row["bill_id"], row["bill_id"])
            rows.append(row)
        child_id_map = _remote_child_ids(
            client,
            "bill_citations",
            rows=rows,
            select="citation,source",
            key_columns=("citation", "source"),
        )
        for row in rows:
            row["id"] = child_id_map[row["id"]]
        counts["bill_citations"] = _upsert(
            client, "bill_citations", rows, on_conflict="bill_id,citation,source"
        )

        # 8. Encodings + rules + atoms + rule_variants.
        #
        # Skipped entirely when the local axiom_encodings table is empty:
        # a run that never indexed a rulespec checkout (state matrix jobs)
        # has nothing true to say about these tables, and pushing an
        # empty picture would corrupt what a federal run wrote.
        enc_rows = _rows(local, """
            SELECT id, jurisdiction, repo, kind, citation, file_path, indexed_at
              FROM axiom_encodings
        """)
        if not enc_rows:
            counts["axiom_encodings"] = 0
        else:
            # Remote file_path is unique; adopt the remote id where the
            # same file already exists so an id-churning local re-index
            # can't 23505 against it — mirroring how bills preserve ids.
            remote_encs = _remote_rows_by_in(
                client, "axiom_encodings",
                select="id,file_path",
                column="repo",
                values=(r["repo"] for r in enc_rows),
            )
            remote_by_path = {r["file_path"]: r["id"] for r in remote_encs}
            enc_id_map = {
                r["id"]: remote_by_path.get(r["file_path"], r["id"])
                for r in enc_rows
            }
            for r in enc_rows:
                r["id"] = enc_id_map[r["id"]]
            counts["axiom_encodings"] = _upsert(
                client, "axiom_encodings", enc_rows, on_conflict="file_path"
            )

            # A local index run owns the full slice for its repo(s):
            # remote encodings whose YAML vanished from the checkout are
            # stale — delete them (rules/atoms/variants cascade).
            local_paths = {r["file_path"] for r in enc_rows}
            stale_ids = sorted(
                r["id"] for r in remote_encs
                if r["file_path"] not in local_paths
            )
            for batch in _chunks(stale_ids, 100):
                resp = _send_with_retry(
                    lambda batch=batch: client.delete(
                        "/axiom_encodings",
                        params={"id": f"in.({','.join(batch)})"},
                    ),
                    what="delete stale axiom_encodings",
                )
                if resp.status_code >= 300:
                    raise RuntimeError(
                        f"Supabase delete from axiom_encodings failed "
                        f"({resp.status_code}): {redact_key(resp.text, SUPABASE_KEY)[:500]}"
                    )

            # encoded_rules/atoms get fresh uuids on every local re-index
            # and have no natural key remotely — upserting by id would
            # accumulate duplicates forever. Replace the slice instead:
            # delete remote rules for the encodings we're syncing (atoms
            # cascade), then insert.
            synced_enc_ids = sorted({r["id"] for r in enc_rows})
            for batch in _chunks(synced_enc_ids, 100):
                resp = _send_with_retry(
                    lambda batch=batch: client.delete(
                        "/encoded_rules",
                        params={"encoding_id": f"in.({','.join(batch)})"},
                    ),
                    what="delete encoded_rules",
                )
                if resp.status_code >= 300:
                    raise RuntimeError(
                        f"Supabase delete from encoded_rules failed "
                        f"({resp.status_code}): {redact_key(resp.text, SUPABASE_KEY)[:500]}"
                    )

            rule_rows = _rows(local, """
                SELECT id, encoding_id, rule_name, rule_kind, rule_source, rule_dtype,
                       module_corpus_citation_path, indexed_at
                  FROM encoded_rules
            """)
            for r in rule_rows:
                r["encoding_id"] = enc_id_map.get(r["encoding_id"], r["encoding_id"])
            counts["encoded_rules"] = _upsert(client, "encoded_rules", rule_rows, on_conflict="id")

            atom_rows = _rows(local, """
                SELECT id, rule_id, atom_path, atom_kind, corpus_citation_path, text
                  FROM encoded_rule_atoms
            """)
            counts["encoded_rule_atoms"] = _upsert(
                client, "encoded_rule_atoms", atom_rows, on_conflict="id"
            )

            # rule_variants — Pipeline B's per-bill patched YAML payloads.
            # Upsert on the natural key (bill_id, file_path); ids churn
            # with every local recompute, so adopt the remote id first
            # like every other child table.
            try:
                has_fingerprint = _has_column(
                    local, "rule_variants", "source_ops_fingerprint")
                extra_cols = (
                    ", source_ops_fingerprint, source_text_sha256"
                    if has_fingerprint else ""
                )
                rows = []
                for r in local.execute(f"""
                    SELECT id, bill_id, encoding_id, file_path, tier,
                           patched_rule_names, baseline_yaml, patched_yaml,
                           diff_summary, note, effective_from, computed_at,
                           proposed_by, proposed_model{extra_cols}
                      FROM rule_variants
                """):
                    rows.append({
                        "id": r["id"],
                        "bill_id": bill_id_map.get(r["bill_id"], r["bill_id"]),
                        "encoding_id": enc_id_map.get(r["encoding_id"], r["encoding_id"]),
                        "file_path": r["file_path"],
                        "tier": r["tier"],
                        "patched_rule_names": json.loads(r["patched_rule_names"] or "[]"),
                        "baseline_yaml": r["baseline_yaml"],
                        "patched_yaml": r["patched_yaml"],
                        "diff_summary": r["diff_summary"],
                        "note": r["note"],
                        "effective_from": r["effective_from"],
                        "computed_at": r["computed_at"],
                        "proposed_by": r["proposed_by"],
                        "proposed_model": r["proposed_model"],
                        **({
                            "source_ops_fingerprint": r["source_ops_fingerprint"],
                            "source_text_sha256": r["source_text_sha256"],
                        } if has_fingerprint else {}),
                    })
                # When this run recomputed diffs, the local variant set is
                # authoritative for every synced bill — including bills
                # whose diffs no longer touch any encoding. Fetch remote
                # variants for all of them so stale rows get deleted, not
                # just id-remapped.
                variant_bill_ids = {row["bill_id"] for row in rows}
                if include_diffs:
                    variant_bill_ids |= set(bill_id_map.values())
                remote_variants = _remote_rows_by_in(
                    client,
                    "rule_variants",
                    select="id,bill_id,file_path",
                    column="bill_id",
                    values=variant_bill_ids,
                )
                remote_by_key = {
                    (r["bill_id"], r["file_path"]): r["id"]
                    for r in remote_variants
                }
                for row in rows:
                    row["id"] = remote_by_key.get(
                        (row["bill_id"], row["file_path"]), row["id"])
                counts["rule_variants"] = _upsert(
                    client, "rule_variants", rows,
                    on_conflict="bill_id,file_path", chunk=200,
                )
                if include_diffs:
                    local_keys = {
                        (row["bill_id"], row["file_path"]) for row in rows
                    }
                    stale_variant_ids = sorted(
                        r["id"] for r in remote_variants
                        if (r["bill_id"], r["file_path"]) not in local_keys
                    )
                    for batch in _chunks(stale_variant_ids, 100):
                        resp = _send_with_retry(
                            lambda batch=batch: client.delete(
                                "/rule_variants",
                                params={"id": f"in.({','.join(batch)})"},
                            ),
                            what="delete stale rule_variants",
                        )
                        if resp.status_code >= 300:
                            raise RuntimeError(
                                f"Supabase delete from rule_variants failed "
                                f"({resp.status_code}): {redact_key(resp.text, SUPABASE_KEY)[:500]}"
                            )
                    counts["rule_variants_deleted"] = len(stale_variant_ids)
            except sqlite3.OperationalError as exc:
                if "no such table" not in str(exc):
                    raise
                counts["rule_variants"] = 0

        # 9. Encoding graphs — one RulespecGraph JSON snapshot per
        #    rulespec repo, written by precompute-graph. A run that
        #    never built graphs (state matrix jobs, pre-059 DBs) has
        #    no rows and says nothing about the remote table.
        try:
            graph_rows = _rows(local, """
                SELECT repo, graph, generated_from, generated_at
                  FROM encoding_graphs
            """)
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc):
                raise
            graph_rows = []
        for r in graph_rows:
            r["graph"] = json.loads(r["graph"])
        # Small chunk: each row is a whole dependency graph.
        counts["encoding_graphs"] = _tolerate_missing_table(
            lambda: _upsert(client, "encoding_graphs", graph_rows,
                            on_conflict="repo", chunk=10),
            table="encoding_graphs",
            migration="20260721000000_encoding_graphs.sql",
        )

        # 10. Bill reconciliations — per-section agentic verdicts
        #     written by `reconcile`. Tolerate a pre-060 local DB with
        #     no table (state matrix jobs never run reconcile).
        try:
            rec_rows = _rows(local, """
                SELECT id, bill_id, section_citation, payload, fingerprint,
                       model, computed_at
                  FROM bill_reconciliations
            """)
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc):
                raise
            rec_rows = []
        for r in rec_rows:
            r["bill_id"] = bill_id_map.get(r["bill_id"], r["bill_id"])
            r["payload"] = json.loads(r["payload"])
        counts["bill_reconciliations"] = _tolerate_missing_table(
            lambda: _upsert(client, "bill_reconciliations", rec_rows,
                            on_conflict="bill_id,section_citation", chunk=200),
            table="bill_reconciliations",
            migration="20260721120000_bill_reconciliations.sql",
        )

        # 11. Encode queue — enqueue-once rows materialized by
        #     `trigger-encodes`. Tolerate a pre-061 local DB with no
        #     table. The queue's contract is that an existing row keeps
        #     its status (a dismissed row stays dismissed), and CI
        #     re-scans from a fresh SQLite every run — so a local row
        #     whose (bill, citation, reason) already exists remotely is
        #     only pushed when a local `--run` actually resolved it;
        #     fresh 'pending' duplicates are dropped instead of
        #     clobbering the remote status.
        try:
            queue_rows = _rows(local, """
                SELECT id, bill_id, citation, corpus_citation_path, reason,
                       status, detail, enqueued_at, resolved_at
                  FROM encode_queue
            """)
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc):
                raise
            queue_rows = []
        for r in queue_rows:
            r["bill_id"] = bill_id_map.get(r["bill_id"], r["bill_id"])

        def _push_encode_queue() -> int:
            remote_queue = _remote_rows_by_in(
                client,
                "encode_queue",
                select="id,bill_id,citation,reason,status",
                column="bill_id",
                values=(r["bill_id"] for r in queue_rows),
            )
            remote_by_key = {
                (q["bill_id"], q["citation"], q["reason"]): q
                for q in remote_queue
            }
            push_rows = []
            for r in queue_rows:
                remote = remote_by_key.get(
                    (r["bill_id"], r["citation"], r["reason"]))
                if remote is None:
                    push_rows.append(r)
                elif r["status"] != "pending" and remote["status"] != "dismissed":
                    # A local --run outcome updates the remote row — unless a
                    # human dismissed it there in the meantime: dismissed is
                    # terminal and must never be overwritten, per the queue's
                    # enqueue-once contract.
                    r["id"] = remote["id"]
                    push_rows.append(r)
            return _upsert(
                client, "encode_queue", push_rows,
                on_conflict="bill_id,citation,reason",
            )

        counts["encode_queue"] = _tolerate_missing_table(
            _push_encode_queue,
            table="encode_queue",
            migration="20260721130000_encode_queue.sql",
        )

        # 12. When each bill was scraped, now that the rest is stored. Postgres
        #     checks required columns before it looks for the stored row, so
        #     source_url goes along unchanged.
        _upsert(client, "bills", scraped_at, on_conflict=",".join(BILL_KEY))

    local.close()
    return counts


def _federal_fallback_ranks(
    local: sqlite3.Connection,
    bills: list[dict],
) -> dict[str, int]:
    """Find refreshed federal bills that may have a higher stored edition."""
    local_ranks = {
        row["id"]: -1
        for row in bills
        if row["jurisdiction"] == "us"
        and not (row["diffs"] or {}).get("source_text_sha256")
    }
    for bill_id, label, chamber in local.execute("""
        SELECT t.bill_id, t.version_label, b.chamber
          FROM bill_texts AS t JOIN bills AS b ON b.id = t.bill_id
         WHERE b.jurisdiction = 'us' AND b.diffs IS NOT NULL
    """):
        rank = stage_rank(label, jurisdiction="us", origin_chamber=chamber)
        local_ranks[bill_id] = max(rank, local_ranks.get(bill_id, -1))

    # A version can disappear from the source listing during an outage.
    # Consider stored editions even when the source only lists a lower one.
    final_rank = stage_rank("public-law", jurisdiction="us")
    return {bill_id: rank for bill_id, rank in local_ranks.items() if rank < final_rank}


def _higher_stored_federal_texts(
    client: httpx.Client,
    bills_by_remote_id: dict[str, dict],
    fallback_ranks: dict[str, int],
) -> dict[str, dict]:
    """Select by stage, then fetch only the winning stored text bodies."""
    best: dict[str, tuple[int, str, str]] = {}
    for row in _remote_rows_by_in(
        client,
        "bill_texts",
        select="id,bill_id,version_label,fetched_at",
        column="bill_id",
        values=bills_by_remote_id,
    ):
        remote_id = row["bill_id"]
        bill = bills_by_remote_id[remote_id]
        rank = stage_rank(
            row["version_label"], jurisdiction="us", origin_chamber=bill["chamber"]
        )
        edition = (rank, row["fetched_at"] or "", row["id"])
        if remote_id not in best or edition > best[remote_id]:
            best[remote_id] = edition

    selected = {}
    for remote_id, bill in bills_by_remote_id.items():
        stored = best.get(remote_id)
        if stored and stored[0] > fallback_ranks[bill["id"]]:
            selected[bill["id"]] = stored[2]
    bodies = {
        row["id"]: row
        for row in _remote_rows_by_in(
            client,
            "bill_texts",
            select="id,text,text_sha256",
            column="id",
            values=selected.values(),
            chunk=10,
        )
    }
    if any(text_id not in bodies for text_id in selected.values()):
        raise RuntimeError("A selected Supabase bill text disappeared during hydration")
    return {bill_id: bodies[text_id] for bill_id, text_id in selected.items()}


def hydrate_stored_sections(db_path: str) -> dict[str, int]:
    """Restore missed corpus sections, then recover higher federal editions.

    CI runs start from an empty SQLite, so ``precompute-diffs`` has only
    freshly fetched editions and the live corpus to go on. When the
    corpus no longer serves a section
    (an outage raises instead, so a miss is a real empty answer), the
    fresh section says "no corpus text" and the next ``sync-supabase`` would
    overwrite the matched text an earlier run stored. Commit the restored
    sections before checking for higher editions from the same Congress.
    Run this after ``precompute-diffs`` and before ``precompute-variants``,
    so variants and the encode queue see the hydrated diffs and flags.
    """
    local = _local(db_path)
    try:
        pending = _diff_rows(local)
        corpus_misses = [r for r in pending if has_corpus_miss(r["diffs"])]
        hydrated, first_pass_diffs = _hydrate_corpus_misses(local, corpus_misses)
        fallback_ranks = {}
        if any(r["jurisdiction"] == "us" for r in pending):
            fallback_ranks = _federal_fallback_ranks(local, pending)
            hydrated.update(
                _recover_higher_federal_editions(
                    local, db_path, pending, fallback_ranks, first_pass_diffs
                )
            )
        return {
            "candidates": len({r["id"] for r in corpus_misses} | fallback_ranks.keys()),
            "bills_hydrated": len(hydrated),
            "sections_preserved": sum(kept for _, kept in hydrated.values()),
            "sections_text_only": sum(
                1 for diffs, _ in hydrated.values()
                for section in diffs["sections"] if section.get("corpus_diff_dropped")
            ),
        }
    finally:
        local.close()


def _diff_rows(local: sqlite3.Connection) -> list[dict]:
    try:
        pending = [
            dict(r) for r in local.execute("""
                SELECT id, jurisdiction, session_id, chamber, number, diffs
                  FROM bills
                 WHERE diffs IS NOT NULL
            """)
        ]
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc) or "no such column" in str(exc):
            return []
        raise
    for row in pending:
        row["diffs"] = json.loads(row["diffs"])
    return pending


def _hydrate_corpus_misses(
    local: sqlite3.Connection, pending: list[dict],
) -> tuple[dict[str, tuple[dict, int]], dict[str, dict]]:
    if not pending:
        return {}, {}

    has_flags = _has_column(local, "bills", "touches_rulespec")
    has_backlog = _has_column(local, "bills", "needs_new_encoding")
    with _client() as client:
        session_rows = local.execute(
            "SELECT id, jurisdiction, name FROM sessions"
        ).fetchall()
        session_id_map, known_remote_sessions = _remote_session_ids(
            client, session_rows)
        bill_id_map = _remote_bill_ids(client, [
            {**r, "session_id": session_id_map.get(r["session_id"], r["session_id"])}
            for r in pending
        ], known_remote_sessions)
        stored = _stored_diffs_by_bill(
            client, (bill_id_map[r["id"]] for r in pending))

    hydrated = {}
    for row in pending:
        remote = stored.get(bill_id_map[row["id"]])
        if remote is None:
            continue
        merged, kept = preserve_stored_sections(
            row["diffs"], remote["diffs"],
            stored_as_of=remote.get("last_scraped_at"),
        )
        if not kept:
            continue
        _save_hydrated_diff(local, row["id"], merged,
                            has_flags=has_flags, has_backlog=has_backlog)
        hydrated[row["id"]] = merged, kept
    local.commit()
    return hydrated, stored


def _recover_higher_federal_editions(
    local: sqlite3.Connection,
    db_path: str,
    pending: list[dict],
    fallback_ranks: dict[str, int],
    first_pass_diffs: dict[str, dict],
) -> dict[str, tuple[dict, int]]:
    if not fallback_ranks:
        return {}

    candidates = [r for r in pending if r["id"] in fallback_ranks]
    session_ids = {r["session_id"] for r in candidates}
    session_rows = [
        r for r in local.execute("SELECT id, jurisdiction, name FROM sessions")
        if r["id"] in session_ids
    ]
    with _client() as client:
        session_id_map, known_remote_sessions = _remote_session_ids(
            client, session_rows)
        bill_id_map = _remote_bill_ids(client, [
            {**r, "session_id": session_id_map.get(r["session_id"], r["session_id"])}
            for r in candidates
        ], known_remote_sessions)
        # Bill numbers repeat each Congress. Require a session match before
        # using the bill ID map to look up stored federal text.
        bills_by_remote_id = {
            bill_id_map[r["id"]]: r
            for r in candidates
            if r["session_id"] in session_id_map
        }
        higher_texts = _higher_stored_federal_texts(
            client, bills_by_remote_id, fallback_ranks
        )
        if not higher_texts:
            return {}

        from .diff_precompute import compute_one_bill

        # Keep the remote edition out of the local bill_texts write set.
        recomputed = {
            bill_id: compute_one_bill(local, bill_id, db_path, stored_text=stored_text)
            for bill_id, stored_text in higher_texts.items()
        }
        needed_diffs = {
            bill_id_map[bill_id] for bill_id, diffs in recomputed.items()
            if has_corpus_miss(diffs)
        }
        # Use the same preservation source if both passes found this remote bill.
        stored = {
            bill_id: first_pass_diffs[bill_id]
            for bill_id in needed_diffs & first_pass_diffs.keys()
        }
        stored.update(_stored_diffs_by_bill(client, needed_diffs - stored.keys()))

    has_flags = _has_column(local, "bills", "touches_rulespec")
    has_backlog = _has_column(local, "bills", "needs_new_encoding")
    hydrated = {}
    for bill_id, diffs in recomputed.items():
        merged, kept = diffs, 0
        remote = stored.get(bill_id_map[bill_id])
        if remote is not None:
            merged, kept = preserve_stored_sections(
                diffs, remote["diffs"],
                stored_as_of=remote.get("last_scraped_at"),
            )
        _save_hydrated_diff(local, bill_id, merged,
                            has_flags=has_flags, has_backlog=has_backlog)
        hydrated[bill_id] = merged, kept
    local.commit()
    return hydrated


def _save_hydrated_diff(
    local: sqlite3.Connection, bill_id: str, diffs: dict, *,
    has_flags: bool, has_backlog: bool,
) -> None:
    touches_corpus, touches_rulespec, needs_new = touch_flags(diffs["sections"])
    local.execute(
        "UPDATE bills SET diffs = ? WHERE id = ?",
        (json.dumps(diffs), bill_id),
    )
    if has_flags:
        local.execute(
            "UPDATE bills SET touches_corpus = ?, touches_rulespec = ?"
            " WHERE id = ?",
            (int(touches_corpus), int(touches_rulespec), bill_id),
        )
    if has_backlog:
        local.execute(
            "UPDATE bills SET needs_new_encoding = ? WHERE id = ?",
            (int(needs_new), bill_id),
        )


def hydrate_llm_proposals(db_path: str) -> dict[str, int]:
    """Pull still-valid LLM proposals from Supabase into local SQLite.

    CI runs start from an empty SQLite, so proposals from earlier runs
    live only in Supabase. Run this after ``precompute-variants`` and
    before ``propose-llm-variants``: any remote proposal whose
    source_ops_fingerprint still matches the freshly computed local row
    is copied down, so the LLM is only called for genuinely new or
    changed variants — and the following ``sync-supabase`` pushes the
    hydrated values back instead of overwriting them with NULL.

    A remote proposal whose inputs changed is not copied, and the local
    row is stamped superseded so the encode queue sees it. A remote
    fingerprint from an older scheme is compared under its own
    definition (variants.inputs_changed): if only the definition moved,
    the row is left for redrafting with no stamp. A row held for review
    gets neither the proposal nor the stamp.
    """
    from .variants import REVIEW_NOTE_PREFIX

    counts = {"candidates": 0, "hydrated": 0, "stale_remote": 0,
              "older_scheme": 0}
    local = _local(db_path)
    try:
        legacy_col = (", v.legacy_ops_fingerprint"
                      if _has_column(local, "rule_variants",
                                     "legacy_ops_fingerprint") else "")
        pending = [dict(r) for r in local.execute(f"""
            SELECT v.id, v.bill_id, v.file_path, v.source_ops_fingerprint,
                   b.jurisdiction, b.session_id, b.chamber, b.number{legacy_col}
              FROM rule_variants v
              JOIN bills b ON b.id = v.bill_id
             WHERE v.patched_yaml IS NULL
               AND v.tier IN ('list', 'structural')
               AND v.source_ops_fingerprint IS NOT NULL
               AND coalesce(v.note, '') NOT LIKE ? || '%'
        """, (REVIEW_NOTE_PREFIX,))]
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc) or "no such column" in str(exc):
            local.close()
            return counts
        raise
    counts["candidates"] = len(pending)
    if not pending:
        local.close()
        return counts

    with _client() as client:
        session_rows = local.execute(
            "SELECT id, jurisdiction, name FROM sessions"
        ).fetchall()
        session_id_map, known_remote_sessions = _remote_session_ids(client, session_rows)
        bill_lookup_rows = list({
            row["bill_id"]: {
                "id": row["bill_id"],
                "jurisdiction": row["jurisdiction"],
                "session_id": session_id_map.get(row["session_id"], row["session_id"]),
                "chamber": row["chamber"],
                "number": row["number"],
            }
            for row in pending
        }.values())
        bill_id_map = _remote_bill_ids(client, bill_lookup_rows, known_remote_sessions)

        remote_rows = _remote_rows_by_in(
            client,
            "rule_variants",
            select=("bill_id,file_path,patched_yaml,proposed_by,"
                    "proposed_model,source_ops_fingerprint"),
            column="bill_id",
            values=(bill_id_map[r["bill_id"]] for r in pending),
        )
        remote_by_key = {
            (r["bill_id"], r["file_path"]): r
            for r in remote_rows
            if r["proposed_by"] == "llm" and r["patched_yaml"]
        }

        from .variants import (
            SUPERSEDED_MARKER,
            fingerprint_is_current_scheme,
            inputs_changed,
        )

        for row in pending:
            remote = remote_by_key.get(
                (bill_id_map[row["bill_id"]], row["file_path"])
            )
            if remote is None:
                continue
            remote_fp = remote["source_ops_fingerprint"]
            local_fp = row["source_ops_fingerprint"]
            if remote_fp != local_fp and not (
                fingerprint_is_current_scheme(local_fp)
                and inputs_changed(remote_fp, local_fp,
                                   row.get("legacy_ops_fingerprint"))
            ):
                # Only the fingerprint's definition moved (or this local
                # database predates the current scheme, so the two cannot
                # be compared). Leave the row for propose-llm-variants and
                # raise no stale signal.
                counts["older_scheme"] += 1
                continue
            if remote_fp != local_fp:
                # A prior LLM proposal exists remotely but the bill's
                # inputs changed. Stamp the local row so the encode
                # queue's stale_variant scan can see the supersede on a
                # fresh CI database (where variants._upsert_variant's
                # own supersede branch never fires — there is no prior
                # local row to supersede).
                stale = (f"{SUPERSEDED_MARKER} "
                         f"{remote['proposed_model'] or 'LLM'} proposal: "
                         "bill amendments or baseline changed since it "
                         "was drafted.")
                local.execute(
                    """
                    UPDATE rule_variants
                       SET note = CASE
                             WHEN note IS NULL OR note = '' THEN ?
                             ELSE note || '; ' || ?
                           END
                     WHERE id = ?
                       AND (note IS NULL OR note NOT LIKE ?)
                    """,
                    (stale, stale, row["id"], f"%{SUPERSEDED_MARKER}%"),
                )
                counts["stale_remote"] += 1
                continue
            local.execute(
                """
                UPDATE rule_variants
                   SET patched_yaml = ?, proposed_by = 'llm',
                       proposed_model = ?, note = NULL
                 WHERE id = ?
                """,
                (remote["patched_yaml"], remote["proposed_model"], row["id"]),
            )
            counts["hydrated"] += 1
        local.commit()
    local.close()
    return counts


def hydrate_reconciliations(db_path: str) -> dict[str, int]:
    """Pull still-valid reconciliation verdicts from Supabase into
    local SQLite.

    CI runs start from an empty SQLite, so verdicts from earlier runs
    live only in Supabase — without hydration the ``reconcile``
    fingerprint skip never fires and the same sections get re-analyzed
    hourly. Run after ``hydrate-diffs`` and before ``reconcile``: the
    fingerprints have to come from the hydrated diffs, or every section
    ``hydrate-diffs`` keeps would miss its stored verdict.
    For the same reason, run it after ``index-encodings`` and
    ``propose-llm-variants``.
    Every candidate section's fingerprint is recomputed from the fresh
    local rows (the exact skip key ``reconcile`` uses), and any remote
    row whose fingerprint still matches is copied down so the LLM is
    only called for genuinely new or changed sections.
    """
    from .reconcile_llm import candidate_sections, verdict_fingerprint

    counts = {"candidates": 0, "hydrated": 0, "stale_remote": 0}
    local = _local(db_path)
    try:
        # touches_rulespec is precomputed with exactly the
        # candidate_sections predicate — filtering on it skips the JSON
        # parse of every non-touching bill's diffs blob.
        bill_rows = [dict(r) for r in local.execute("""
            SELECT id, jurisdiction, session_id, chamber, number, diffs
              FROM bills
             WHERE diffs IS NOT NULL
               AND touches_rulespec = 1
        """)]
        # Probe the target table up front so a pre-060 DB degrades to a
        # no-op instead of failing mid-hydration.
        local.execute("SELECT 1 FROM bill_reconciliations LIMIT 1")
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc) or "no such column" in str(exc):
            local.close()
            return counts
        raise

    pending: list[tuple[dict, str, str]] = []  # (bill row, citation, fp)
    for row in bill_rows:
        diffs = (json.loads(row["diffs"])
                 if isinstance(row["diffs"], str) else row["diffs"])
        for section in candidate_sections(diffs):
            fingerprint = verdict_fingerprint(local, row["id"], diffs, section)
            existing = local.execute(
                """
                SELECT fingerprint FROM bill_reconciliations
                 WHERE bill_id = ? AND section_citation = ?
                """, (row["id"], section["citation"]),
            ).fetchone()
            if existing and existing["fingerprint"] == fingerprint:
                continue  # already current locally — reconcile will skip
            pending.append((row, section["citation"], fingerprint))
    counts["candidates"] = len(pending)
    if not pending:
        local.close()
        return counts

    with _client() as client:
        session_rows = local.execute(
            "SELECT id, jurisdiction, name FROM sessions"
        ).fetchall()
        session_id_map, known_remote_sessions = _remote_session_ids(
            client, session_rows)
        bill_lookup_rows = list({
            row["id"]: {
                "id": row["id"],
                "jurisdiction": row["jurisdiction"],
                "session_id": session_id_map.get(row["session_id"], row["session_id"]),
                "chamber": row["chamber"],
                "number": row["number"],
            }
            for row, _, _ in pending
        }.values())
        bill_id_map = _remote_bill_ids(client, bill_lookup_rows,
                                       known_remote_sessions)

        remote_rows = _remote_rows_by_in(
            client,
            "bill_reconciliations",
            select=("bill_id,section_citation,payload,fingerprint,"
                    "model,computed_at"),
            column="bill_id",
            values=(bill_id_map[row["id"]] for row, _, _ in pending),
        )
        remote_by_key = {
            (r["bill_id"], r["section_citation"]): r
            for r in remote_rows
        }

        for row, citation, fingerprint in pending:
            remote = remote_by_key.get((bill_id_map[row["id"]], citation))
            if remote is None:
                continue
            if remote["fingerprint"] != fingerprint:
                counts["stale_remote"] += 1
                continue
            payload = remote["payload"]
            if not isinstance(payload, str):
                payload = json.dumps(payload)
            local.execute(
                """
                INSERT INTO bill_reconciliations
                    (id, bill_id, section_citation, payload, fingerprint,
                     model, computed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(bill_id, section_citation) DO UPDATE SET
                    payload = excluded.payload,
                    fingerprint = excluded.fingerprint,
                    model = excluded.model,
                    computed_at = excluded.computed_at
                """,
                (uuid.uuid4().hex, row["id"], citation, payload,
                 fingerprint, remote["model"], remote["computed_at"]),
            )
            counts["hydrated"] += 1
        local.commit()
    local.close()
    return counts


REFRESH_STATE_MIGRATION = "20261106140000_refresh_state.sql"


def hydrate_refresh_state(db_path: str, jurisdiction: str) -> dict[str, int]:
    """Copy one jurisdiction's saved refresh state from Supabase into local SQLite.

    A missing table stops the run, where other steps only warn. With no state, a
    New York refresh starts a full load, and the migration that creates the table
    also relabels the rows the sync would otherwise insert a second time.
    """
    with _client() as client:
        try:
            rows = _select_all(client, "refresh_state", {
                "select": "session_name,feed_cursor,pending",
                "jurisdiction": f"eq.{jurisdiction}",
                "order": "session_name.asc",
            })
        except RuntimeError as exc:
            if _names_a_missing_table(str(exc)):
                raise RuntimeError(
                    "Remote table refresh_state is missing: apply supabase/migrations/"
                    f"{REFRESH_STATE_MIGRATION} in the Supabase SQL editor."
                ) from exc
            raise
    for row in rows:
        write_refresh_state(
            jurisdiction,
            row["session_name"],
            RefreshState(feed_cursor=row["feed_cursor"], pending=row["pending"]),
            db_path,
        )
    return {"sessions": len(rows)}


def push_refresh_state(db_path: str, jurisdiction: str) -> dict[str, int]:
    """Save one jurisdiction's refresh state to Supabase.

    Sync first: the saved state tells the next run that every bill it doesn't
    list has reached Supabase, so a run whose sync failed must never push it.
    """
    states = refresh_states(jurisdiction, db_path)
    if not states:
        raise RuntimeError(f"No local refresh state to push for {jurisdiction}.")
    updated_at = datetime.now(timezone.utc).isoformat()
    rows = [
        {
            "jurisdiction": jurisdiction,
            "session_name": session_name,
            "feed_cursor": state.feed_cursor,
            "pending": state.pending,
            "updated_at": updated_at,
        }
        for session_name, state in states.items()
    ]
    with _client() as client:
        written = _upsert(
            client, "refresh_state", rows, on_conflict="jurisdiction,session_name"
        )
    return {"sessions": written}
