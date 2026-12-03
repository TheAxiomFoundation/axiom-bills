"""Sync local SQLite → Supabase Postgres for the bills schema.

Reads the local axiom_bills.sqlite database, transforms each table to
the Postgres shape, and upserts into the matching ``bills.*`` table on
the Supabase project pointed at by:

    SUPABASE_URL          — https://<project>.supabase.co
    SUPABASE_SERVICE_KEY  — service-role key (never anon)

The script is idempotent: runs as many times as you like, mutates only
the rows whose primary key matches. It also precomputes per-bill diffs
into the ``bills.bills.diffs`` JSONB column so the frontend can fetch
finished diff data without any API service.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import time
import uuid
from datetime import datetime
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

import httpx

from .db import (
    ACTION_SCHEME,
    UNDATED_ACTION_SCHEME,
    action_fingerprint,
    action_instant,
    is_undated_fingerprint,
)
from .section_preservation import (
    has_corpus_miss,
    preserve_stored_sections,
    touch_flags,
)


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
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            last_exc = exc
            if attempt == attempts - 1:
                raise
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
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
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


def _postgrest_error(response: httpx.Response) -> dict:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _select_all(client: httpx.Client, table: str, params: dict[str, str], *,
                allow_missing_rpc: bool = False) -> list[dict]:
    rows: list[dict] = []
    page_size = 1000
    start = 0
    while True:
        end = start + page_size - 1
        resp = _send_with_retry(
            lambda: client.get(
                f"/{table}",
                params=params,
                headers={"Range": f"{start}-{end}"},
            ),
            what=f"read {table}",
        )
        if allow_missing_rpc and resp.status_code == 404 and _postgrest_error(resp).get("code") == "PGRST202":
            return []
        if resp.status_code >= 300:
            raise RuntimeError(
                f"Supabase read from {table} failed ({resp.status_code}): "
                f"{resp.text[:500]}"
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
    tiebreak: str = "id",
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
                # row-by-row until it filled the page. Leading with the filter
                # column lets Postgres use an index that already covers it
                # (e.g. idx_actions_bill_occurred on bill_actions(bill_id,...)).
                "order": f"{column}.asc,{tiebreak}.asc",
            },
        ))
    return rows


def _upsert(client: httpx.Client, table: str, rows: list[dict], *,
            on_conflict: str | None = None, chunk: int = 500,
            ignore_duplicates: bool = False) -> int:
    if not rows:
        return 0
    headers = {"Prefer": "resolution=ignore-duplicates,return=minimal"} if ignore_duplicates else None
    written = 0
    for batch in _chunks(rows, chunk):
        params = {}
        if on_conflict:
            params["on_conflict"] = on_conflict
        payload = json.dumps(batch)
        resp = _send_with_retry(
            lambda: client.post(f"/{table}", params=params, content=payload, headers=headers),
            what=f"write {table}",
        )
        if resp.status_code >= 300:
            if table == "bill_actions" and resp.status_code == 409:
                error = _postgrest_error(resp)
                if (error.get("code") == "23505"
                        and '"bill_actions_event_key"' in error.get("message", "")):
                    raise _ActionEventConflict(written, resp.text[:500], batch)
            raise RuntimeError(
                f"Supabase write to {table} failed ({resp.status_code}): "
                f"{resp.text[:500]}"
            )
        written += len(batch)
    return written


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
        msg = str(exc)
        if ("PGRST205" in msg or "Could not find the table" in msg
                or ("relation" in msg and "does not exist" in msg)):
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
    """Map local session ids to remote ones; also return the set of all
    remote session ids so bill mapping can tell 're-keyed session' apart
    from 'different session entirely'."""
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
        r["id"]: existing.get((r["jurisdiction"], r["name"]), r["id"])
        for r in local_rows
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
    # Look up existing remote bills by JURISDICTION, not session_id.
    # bills.session_id has no index, so a `session_id=in.(...)` lookup can scan
    # the full table.
    # jurisdiction is indexed (idx_bills_jurisdiction_status), and a sync only
    # ever covers a single jurisdiction, so this one query is both fast and
    # sufficient — we derive the precise key match and the ambiguity-safe
    # fallback from the same rows instead of issuing a second query.
    remote_rows = _remote_rows_by_in(
        client,
        "bills",
        select="id,jurisdiction,session_id,chamber,number",
        column="jurisdiction",
        values=(r["jurisdiction"] for r in rows),
    )
    return _map_bill_ids(rows, remote_rows, known_remote_sessions or set())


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


# Limit each remote read to this many bills. Pages deep in the result have to
# walk past earlier rows, including any copies that predate cleanup.
_ACTION_BILLS_PER_READ = 20
_ACTION_METADATA = ("chamber", "normalized_status", "source_url")
_MARYLAND_TIMEZONE = ZoneInfo("America/New_York")
_ActionEvent = tuple[str, datetime, str]


class _ActionEventConflict(RuntimeError):
    """The action batch raced with another fingerprint for an exact event."""

    def __init__(self, written: int, message: str, batch: list[dict]) -> None:
        super().__init__(f"Concurrent bill action insert: {message}")
        self.written = written
        self.events = {_action_event(row) for row in batch}


def _bill_key(bill_id: str) -> str:
    """One spelling of a bill id: SQLite holds hex, Postgres returns dashes."""
    return bill_id.replace("-", "").lower()


def _instant(value: str) -> datetime:
    return action_instant(datetime.fromisoformat(value))


def _action_event(row: dict) -> _ActionEvent:
    return _bill_key(row["bill_id"]), _instant(row["occurred_at"]), row["action_text"]


def _confirmed_milestone(event: _ActionEvent, fingerprint: str | None) -> _ActionEvent | None:
    if fingerprint is None:
        return None
    bill, legacy_time, text = event
    # The old UTC-host parser read a Maryland wall time as UTC. Recover the
    # corrected instant and check it against the source-confirmed fingerprint.
    corrected = action_instant(legacy_time.replace(tzinfo=_MARYLAND_TIMEZONE))
    if action_fingerprint(corrected, text) == fingerprint:
        return bill, corrected, text
    return None


def _copy_rank(row: dict) -> tuple:
    """Sort key for the copy that stands for an action held in several rows.

    A row on a current scheme comes first, then the latest ingest. The
    fingerprint breaks ties, so the order the rows arrive in can't change which
    row gets written.
    """
    return (
        not row["fingerprint"].startswith((ACTION_SCHEME, UNDATED_ACTION_SCHEME)),
        -_instant(row["ingested_at"]).timestamp(),
        row["fingerprint"],
    )


def _undated_rank(row: dict) -> tuple:
    """Sort key for the row that stands for an undated action: the first date seen."""
    return (
        not is_undated_fingerprint(row["fingerprint"]),
        _instant(row["occurred_at"]),
        *_copy_rank(row),
    )


def _action_write(local: dict, target: dict | None, *, occurred_at: datetime,
                  undated: bool) -> dict | None:
    """Describe a new action or metadata change, or None if it already matches."""
    if target is not None and all(local[c] == target[c] for c in _ACTION_METADATA):
        return None
    return {
        "bill_id": local["bill_id"],
        "occurred_at": target["occurred_at"] if target else occurred_at.isoformat(),
        "chamber": local["chamber"],
        "action_text": local["action_text"],
        "normalized_status": local["normalized_status"],
        "source_url": local["source_url"],
        "fingerprint": (target["fingerprint"] if target else action_fingerprint(
            occurred_at, local["action_text"], undated=undated)),
    }


def _action_changes(local_rows: list[dict], remote_rows: list[dict], *,
                    snapshot_evidence: frozenset[tuple[str, str]] = frozenset(),
                    milestone_evidence: Iterable[dict] = ()) -> list[dict]:
    """The inserts and metadata updates that store the local actions.

    ``local_rows`` carry remote bill ids, and ``remote_rows`` hold everything
    stored for those bills. Applying the plan then planning again with the
    same evidence yields no writes. The plan preserves each stored row's
    date, text, fingerprint, id and ingested_at.

    Dated actions match on bill, moment and text. A Maryland alias also needs
    source evidence for the exact legacy fingerprint and, for a remote match,
    its row ID. An undated action matches on bill and text. When a scrape also
    gives that text a real date, the dated action speaks for it.
    """
    copies_of_event: dict[_ActionEvent, list[dict]] = {}
    copies_of_text: dict[tuple, list[dict]] = {}
    for row in remote_rows:
        event = _action_event(row)
        bill, _, text = event
        copies_of_event.setdefault(event, []).append(row)
        copies_of_text.setdefault((bill, text), []).append(row)

    confirmed_legacy = {}
    confirmed_remote = {}
    for evidence in milestone_evidence:
        bill = _bill_key(evidence["bill_id"])
        legacy = evidence["legacy_fingerprint"]
        if (bill, legacy) in snapshot_evidence:
            continue
        milestone = evidence["milestone_fingerprint"]
        confirmed_legacy[bill, legacy] = milestone
        if evidence["action_id"]:
            row_id = _bill_key(evidence["action_id"])
            for fingerprint in (legacy, evidence["cleaned_fingerprint"]):
                if fingerprint:
                    confirmed_remote[bill, row_id, fingerprint] = milestone

    # A stored event can represent a different milestone only when all of its
    # copies are confirmed for that milestone. The claim survives fresh SQLite
    # scrapes through the remote evidence, even when the milestone is absent.
    claims: dict[_ActionEvent, _ActionEvent] = {}
    if confirmed_remote:
        for event, copies in copies_of_event.items():
            fingerprints = {
                confirmed_remote.get((event[0], _bill_key(row.get("id") or ""), row["fingerprint"]))
                for row in copies
            }
            if len(fingerprints) == 1:
                milestone = _confirmed_milestone(event, next(iter(fingerprints)))
                if milestone is not None:
                    claims[event] = milestone

    # One local row per action. A database that outlived an old fingerprint can
    # hold two, and both name the same event.
    dated: dict[_ActionEvent, dict] = {}
    undated: dict[tuple, dict] = {}
    known_milestones = set(claims.values())
    if confirmed_legacy:
        known_milestones.update(
            _action_event(row) for row in local_rows
            if not row.get("legacy_maryland") and not is_undated_fingerprint(row["fingerprint"])
        )
    for row in local_rows:
        event = _action_event(row)
        bill, _, text = event
        fingerprint = row["fingerprint"]
        if is_undated_fingerprint(fingerprint) or (
            row.get("legacy_maryland") and (bill, fingerprint) in snapshot_evidence
        ):
            previous = undated.get((bill, text))
            if previous is not None:
                first_seen = min(previous["occurred_at"], row["occurred_at"], key=_instant)
                if is_undated_fingerprint(previous["fingerprint"]):
                    row = previous
                row = {**row, "occurred_at": first_seen}
            undated[bill, text] = row
        else:
            if row.get("legacy_maryland"):
                milestone = _confirmed_milestone(event, confirmed_legacy.get((bill, fingerprint)))
                if milestone is not None and (milestone in known_milestones or milestone in copies_of_event):
                    event = milestone
            if (event not in dated or dated[event].get("legacy_maryland")
                    or row.get("legacy_occurred_at")):
                dated[event] = row

    # Exact events and aliases can't share a target. If a later scrape needs
    # the alias's physical instant, store the proven milestone at its corrected
    # instant and let the exact match keep the stored row's first-seen fields.
    alias_copies: dict[_ActionEvent, list[dict]] = {}
    displaced_aliases: dict[_ActionEvent, list[dict]] = {}
    for event, milestone in claims.items():
        if milestone not in copies_of_event:
            candidates = displaced_aliases if event in dated else alias_copies
            candidates.setdefault(milestone, []).extend(copies_of_event[event])
    for milestone, copies in displaced_aliases.items():
        dated.setdefault(milestone, min(copies, key=_copy_rank))

    writes: list[dict | None] = []
    for event, row in dated.items():
        copies = copies_of_event.get(event)
        if not copies and event not in displaced_aliases:
            copies = alias_copies.get(event)
        target = min(copies, key=_copy_rank) if copies else None
        writes.append(_action_write(row, target, occurred_at=event[1], undated=False))
    dated_texts = {(bill, text) for bill, _, text in dated}
    for key, row in undated.items():
        if key in dated_texts:
            continue
        copies = copies_of_text.get(key)
        target = min(copies, key=_undated_rank) if copies else None
        writes.append(_action_write(row, target, occurred_at=_instant(row["occurred_at"]),
                                    undated=True))
    return [write for write in writes if write is not None]


def _write_action_changes(
    client: httpx.Client, changes: list[dict], remote_rows: list[dict],
) -> int:
    existing = {(_bill_key(row["bill_id"]), row["fingerprint"]) for row in remote_rows}
    inserts = []
    updates = []
    for row in changes:
        if (_bill_key(row["bill_id"]), row["fingerprint"]) in existing:
            updates.append(row)
        else:
            inserts.append(row)

    # Store a corrected milestone before updating the row whose metadata it
    # inherited. A failed insert must leave that metadata available for retry.
    # Ignore fingerprint races so a stale plan can't overwrite a snapshot date.
    written = _upsert(
        client, "bill_actions", inserts, on_conflict="bill_id,fingerprint", ignore_duplicates=True,
    )
    for row in updates:
        match = {column: f"eq.{row[column]}" for column in ("bill_id", "fingerprint")}
        metadata = {column: row[column] for column in _ACTION_METADATA}
        resp = _send_with_retry(
            lambda: client.patch("/bill_actions", params=match, json=metadata),
            what="update bill_actions metadata",
        )
        if resp.status_code >= 300:
            raise RuntimeError(
                f"Supabase update of bill_actions failed ({resp.status_code}): {resp.text[:500]}"
            )
        written += 1

    return written


def _snapshot_evidence(client: httpx.Client, local_rows: list[dict],
                       milestone_evidence: list[dict]) -> frozenset[tuple[str, str]]:
    bills = {row["bill_id"] for row in local_rows if row.get("legacy_maryland")}
    # Snapshot evidence takes precedence over a conflicting milestone registration.
    bills.update(row["bill_id"] for row in milestone_evidence)
    return frozenset(
        (_bill_key(row["bill_id"]), row["legacy_fingerprint"])
        for row in _read_action_evidence(client, "bill_action_snapshot_evidence", bills)
    )


def _read_action_evidence(client: httpx.Client, rpc: str, bills: set[str]) -> list[dict]:
    if not bills:
        return []
    return _select_all(
        client, f"rpc/{rpc}",
        {
            "bill_ids": "{" + ",".join(sorted(bills)) + "}",
            "order": "bill_id.asc,legacy_fingerprint.asc",
        },
        allow_missing_rpc=True,
    )


def _sync_actions(client: httpx.Client, local: sqlite3.Connection,
                  bill_id_map: dict[str, str]) -> int:
    """Push local actions to bills.bill_actions, a few bills at a time.

    Each read pulls only the stored rows of the bills in hand, so memory stays
    bounded by the largest bills, and a repeat sync writes no row at all.
    Returns the number of inserts and updates submitted. A concurrent insert
    can make a submitted insert a no-op.
    """
    maryland_bills = set()
    if _has_column(local, "bills", "jurisdiction"):
        maryland_bills = {
            row["id"] for row in local.execute("SELECT id FROM bills WHERE jurisdiction = 'us-md'")
        }
    by_bill: dict[str, list[dict]] = {}
    legacy_time = (
        "action.legacy_occurred_at" if _has_column(local, "bill_actions", "legacy_occurred_at") else "NULL"
    )
    legacy_join = ""
    if _has_column(local, "bill_action_legacy_times", "legacy_occurred_at"):
        legacy_time = f"COALESCE({legacy_time}, legacy.legacy_occurred_at)"
        legacy_join = "LEFT JOIN bill_action_legacy_times AS legacy USING (bill_id, fingerprint)"
    for r in local.execute(f"""
        SELECT action.bill_id, action.occurred_at, action.chamber, action.action_text,
               action.normalized_status, action.source_url, action.fingerprint,
               {legacy_time} AS legacy_occurred_at
          FROM bill_actions AS action
          {legacy_join}
    """):
        row = dict(r)
        local_id = row["bill_id"]
        if local_id in maryland_bills and len(row["fingerprint"]) == 64:
            historical = local_id + row["occurred_at"] + row["action_text"]
            row["legacy_maryland"] = row["fingerprint"] == hashlib.sha256(historical.encode()).hexdigest()
        row["bill_id"] = bill_id_map.get(local_id, local_id)
        by_bill.setdefault(row["bill_id"], []).append(row)

    written = 0
    remote_maryland_bills = {bill_id_map.get(bill_id, bill_id) for bill_id in maryland_bills}
    for bill_ids in _chunks(sorted(by_bill), _ACTION_BILLS_PER_READ):
        local_rows = [row for bill_id in bill_ids for row in by_bill[bill_id]]
        evidence_bills = {
            row["bill_id"] for row in local_rows
            if row["legacy_occurred_at"] or (
                row["bill_id"] in remote_maryland_bills and not is_undated_fingerprint(row["fingerprint"])
            )
        }
        conflict = None
        resolved_events = set()
        while True:
            remote_rows = _remote_rows_by_in(
                client,
                "bill_actions",
                select=("id,bill_id,occurred_at,chamber,action_text,normalized_status,"
                        "source_url,fingerprint,ingested_at"),
                column="bill_id",
                values=bill_ids,
                tiebreak="fingerprint",
            )
            if conflict is not None:
                winners = conflict.events.intersection(_action_event(row) for row in remote_rows)
                if not winners - resolved_events:
                    raise conflict
                resolved_events.update(winners)
            milestone_evidence = _read_action_evidence(client, "bill_action_milestone_evidence", evidence_bills)
            changes = _action_changes(
                local_rows, remote_rows, snapshot_evidence=_snapshot_evidence(client, local_rows, milestone_evidence),
                milestone_evidence=milestone_evidence,
            )
            try:
                written += _write_action_changes(client, changes, remote_rows)
                break
            except _ActionEventConflict as exc:
                # Each rejected POST is atomic. Re-read this bill group to
                # match the winning row and submit the remaining inserts.
                written += exc.written
                conflict = exc
    return written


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
                "id": session_id_map[r["id"]],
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
        bill_id_map = _remote_bill_ids(client, bills_rows, known_remote_sessions)
        for row in bills_rows:
            row["id"] = bill_id_map[row["id"]]
        if include_diffs:
            # A corpus miss must never overwrite a section an earlier run
            # matched to real text. hydrate-diffs does this before the
            # variants are computed; this is the fail-safe for a run that
            # skipped it.
            counts["sections_preserved"] = _preserve_into_rows(
                client, bills_rows)
        # Small chunk: each bill row carries the diffs JSONB, so big batches
        # produce multi-MB request bodies that time out server-side.
        counts["bills"] = _upsert(
            client, "bills", bills_rows,
            on_conflict="jurisdiction,session_id,chamber,number",
            chunk=50,
        )

        # 4. Bill actions
        counts["bill_actions"] = _sync_actions(client, local, bill_id_map)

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
                    lambda: client.delete(
                        "/axiom_encodings",
                        params={"id": f"in.({','.join(batch)})"},
                    ),
                    what="delete stale axiom_encodings",
                )
                if resp.status_code >= 300:
                    raise RuntimeError(
                        f"Supabase delete from axiom_encodings failed "
                        f"({resp.status_code}): {resp.text[:500]}"
                    )

            # encoded_rules/atoms get fresh uuids on every local re-index
            # and have no natural key remotely — upserting by id would
            # accumulate duplicates forever. Replace the slice instead:
            # delete remote rules for the encodings we're syncing (atoms
            # cascade), then insert.
            synced_enc_ids = sorted({r["id"] for r in enc_rows})
            for batch in _chunks(synced_enc_ids, 100):
                resp = _send_with_retry(
                    lambda: client.delete(
                        "/encoded_rules",
                        params={"encoding_id": f"in.({','.join(batch)})"},
                    ),
                    what="delete encoded_rules",
                )
                if resp.status_code >= 300:
                    raise RuntimeError(
                        f"Supabase delete from encoded_rules failed "
                        f"({resp.status_code}): {resp.text[:500]}"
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
                            lambda: client.delete(
                                "/rule_variants",
                                params={"id": f"in.({','.join(batch)})"},
                            ),
                            what="delete stale rule_variants",
                        )
                        if resp.status_code >= 300:
                            raise RuntimeError(
                                f"Supabase delete from rule_variants failed "
                                f"({resp.status_code}): {resp.text[:500]}"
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

    local.close()
    return counts


def hydrate_stored_sections(db_path: str) -> dict[str, int]:
    """Pull stored diff sections back for sections the corpus missed.

    CI runs start from an empty SQLite, so ``precompute-diffs`` has only
    the live corpus to go on. When the corpus no longer serves a section
    (an outage raises instead, so a miss is a real empty answer), the
    fresh section says "no corpus text" and the next ``sync-supabase`` would
    overwrite the matched text an earlier run stored. Run this after
    ``precompute-diffs`` and before ``precompute-variants``, so variants,
    the encode queue and the touch flags all see the preserved sections.
    """
    counts = {"candidates": 0, "bills_hydrated": 0,
              "sections_preserved": 0, "sections_text_only": 0}
    local = _local(db_path)
    try:
        return _hydrate_stored_sections(local, counts)
    finally:
        local.close()


def _hydrate_stored_sections(
    local: sqlite3.Connection, counts: dict[str, int],
) -> dict[str, int]:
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
            return counts
        raise
    for row in pending:
        row["diffs"] = json.loads(row["diffs"])
    pending = [r for r in pending if has_corpus_miss(r["diffs"])]
    counts["candidates"] = len(pending)
    if not pending:
        return counts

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
        touches_corpus, touches_rulespec, needs_new = touch_flags(
            merged["sections"])
        local.execute(
            "UPDATE bills SET diffs = ? WHERE id = ?",
            (json.dumps(merged), row["id"]),
        )
        if has_flags:
            local.execute(
                "UPDATE bills SET touches_corpus = ?, touches_rulespec = ?"
                " WHERE id = ?",
                (int(touches_corpus), int(touches_rulespec), row["id"]),
            )
        if has_backlog:
            local.execute(
                "UPDATE bills SET needs_new_encoding = ? WHERE id = ?",
                (int(needs_new), row["id"]),
            )
        counts["bills_hydrated"] += 1
        counts["sections_preserved"] += kept
        counts["sections_text_only"] += sum(
            1 for s in merged["sections"] if s.get("corpus_diff_dropped"))
    local.commit()
    return counts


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
    the row is left for redrafting with no stamp.
    """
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
        """)]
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
    fingerprint skip never fires and each refresh re-analyzes the same
    sections. Run after ``hydrate-diffs`` and before ``reconcile``: the
    fingerprints have to come from the hydrated diffs, or every section
    ``hydrate-diffs`` keeps would miss its stored verdict.
    Every candidate section's fingerprint is recomputed from the fresh
    local diffs (the exact skip key ``reconcile`` uses), and any remote
    row whose fingerprint still matches is copied down so the LLM is
    only called for genuinely new or changed sections.
    """
    from .reconcile_llm import candidate_sections, section_fingerprint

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
            fingerprint = section_fingerprint(section)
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
