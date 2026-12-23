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
    ACTION_METADATA,
    ACTION_SCHEME,
    EVENT_SCHEME,
    UNDATED_ACTION_SCHEME,
    action_fingerprint,
    action_instant,
    action_rank,
    event_fingerprint,
    first_seen,
    is_undated_fingerprint,
    refresh_states,
    write_refresh_state,
)
from .models import Chamber, RefreshState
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


def _postgrest_error(response: httpx.Response) -> dict:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _select_all(client: httpx.Client, table: str, params: dict[str, str]) -> list[dict]:
    rows: list[dict] = []
    page_size = 1000
    start = 0
    previous: list[dict] = []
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
        # The server's max-rows setting can return fewer rows than asked for
        # before the end, so only an empty page ends the read. Every read is
        # ordered by a unique key, so a page that repeats the last one means
        # the server ignored Range or rows moved between requests, and reading
        # on might never end.
        if not batch:
            return rows
        if batch == previous:
            raise RuntimeError(
                f"Supabase read from {table} returned the same page twice: the server "
                "ignored Range, or rows changed between requests"
            )
        rows.extend(batch)
        previous = batch
        start += len(batch)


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
                # A filter on the tiebreak column itself orders by it once.
                "order": (f"{tiebreak}.asc" if column == tiebreak
                          else f"{column}.asc,{tiebreak}.asc"),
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
            lambda params=params, payload=payload: client.post(
                f"/{table}", params=params, content=payload, headers=headers),
            what=f"write {table}",
        )
        if resp.status_code >= 300:
            if table == "bill_actions" and _lost_action_race(resp):
                raise _ActionEventConflict(
                    written, redact_key(resp.text, SUPABASE_KEY)[:500], batch)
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
    # Look up existing remote bills by jurisdiction, not session_id. A sync
    # covers one jurisdiction, which idx_bills_jurisdiction_status indexes, so
    # one query returns both the exact key matches and the rows the fallback
    # below needs for a bill whose session was re-keyed. A session_id lookup
    # would miss those rows and need a second query.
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
_ACTION_METADATA = ACTION_METADATA
# A bill, moment and text. The database's event key holds that and the chamber unique.
_Event = tuple[str, datetime, str]


class _ActionEventConflict(RuntimeError):
    """Another sync stored one of these exact events after this one read them."""

    def __init__(self, written: int, message: str, rows: list[dict]) -> None:
        super().__init__(f"Concurrent bill action write: {message}")
        self.written = written
        self.events = {_event_key(row) for row in rows}


def _lost_action_race(response: httpx.Response) -> bool:
    """Whether a bill_actions write met a unique key that another row holds."""
    error = _postgrest_error(response)
    return (response.status_code == 409 and error.get("code") == "23505"
            and any(f'"{key}"' in error.get("message", "")
                    for key in ("bill_actions_event_key", "bill_actions_bill_id_fingerprint_key")))


def _bill_key(bill_id: str) -> str:
    """One spelling of a bill id: SQLite holds hex, Postgres returns dashes."""
    return bill_id.replace("-", "").lower()


def _instant(value: str) -> datetime:
    return action_instant(datetime.fromisoformat(value))


def _event_key(row: dict) -> tuple[_Event, str | None]:
    return ((_bill_key(row["bill_id"]), _instant(row["occurred_at"]), row["action_text"]),
            row["chamber"])


def _copy_rank(row: dict) -> tuple:
    """Sort key for the copy that stands for an action held in several rows.

    A row on a current scheme comes first, then one that still names its own
    moment and text, then the latest ingest. The fingerprint breaks ties, so the
    order the rows arrive in can't change which row gets written.
    """
    return (
        not row["fingerprint"].startswith((ACTION_SCHEME, UNDATED_ACTION_SCHEME)),
        not row["fingerprint"].startswith(EVENT_SCHEME),
        -_instant(row["ingested_at"]).timestamp(),
        row["fingerprint"],
    )


def _undated_rank(row: dict) -> tuple:
    """Sort key for the row that stands for an undated action: the first date seen."""
    return (_instant(row["occurred_at"]), *_copy_rank(row))


def _local_rank(row: dict) -> tuple:
    """Sort key among local rows for one action, as db.action_rank orders them.

    The whole row breaks ties, so the order the rows arrive in never decides.
    A null sorts apart from the text "None".
    """
    return (action_rank(row),
            sorted((key, value is not None, "" if value is None else str(value))
                   for key, value in row.items()))


def _action_write(local: dict, target: dict | None, *, occurred_at: datetime,
                  undated: bool) -> dict | None:
    """Describe a new action or a stored one's change, or None if it already matches.

    ``stored_fingerprint`` names the row to change, and is None for a new one. An
    a2 fingerprint holds the chamber, so it changes along with it.
    """
    if target is not None and all(local[c] == target[c] for c in _ACTION_METADATA):
        return None
    held = target["fingerprint"] if target else None
    return {
        "bill_id": local["bill_id"],
        "occurred_at": target["occurred_at"] if target else occurred_at.isoformat(),
        "chamber": local["chamber"],
        "action_text": local["action_text"],
        "normalized_status": local["normalized_status"],
        "source_url": local["source_url"],
        "fingerprint": (held if held and not held.startswith(ACTION_SCHEME) else action_fingerprint(
            occurred_at, local["action_text"], local["chamber"], undated=undated)),
        "stored_fingerprint": held,
    }


def _dated_names(moment: datetime, text: str) -> list[str]:
    """Each fingerprint that names an action at this moment and text: an a1 one,
    which leaves the chamber out, and an a2 one per chamber."""
    return [event_fingerprint(moment, text),
            *(action_fingerprint(moment, text, chamber) for chamber in (None, *Chamber))]


def _chamber_order(chamber: str | None) -> tuple[bool, str]:
    """No chamber first: such a row is the likeliest to have gained one."""
    return chamber is not None, chamber or ""


def _counterparts(actions: dict[str | None, dict],
                  stored: list[dict]) -> dict[str | None, dict | None]:
    """The stored row for each chamber's action at one moment and text, or None if new.

    ``actions`` holds what the scrape lists there, by chamber, and ``stored``
    what the database does. A stored row stands for the action in its chamber.
    When the scrape names a chamber that no row has, and a row has one that the
    scrape doesn't name, they are one action whose chamber was corrected, as by
    a scraper fix. That row then takes the new chamber.
    """
    best: dict[str | None, dict] = {}
    for row in sorted(stored, key=_copy_rank):
        best.setdefault(row["chamber"], row)
    unstored = sorted(actions.keys() - best.keys(), key=_chamber_order)
    unlisted = sorted(best.keys() - actions.keys(), key=_chamber_order)
    best.update((chamber, best[old]) for chamber, old in zip(unstored, unlisted))
    return {chamber: best.get(chamber) for chamber in actions}


def _action_changes(local_rows: list[dict], remote_rows: list[dict]) -> list[dict]:
    """The inserts and updates that store the local actions.

    ``local_rows`` carry remote bill ids and current fingerprints, and
    ``remote_rows`` hold everything stored for those bills. Applying the plan
    then planning again yields no writes. The plan preserves each stored row's
    date, text, id and ingested_at, and any fingerprint but an a2 one whose
    chamber was corrected.

    A dated action is one moment and text in one chamber, so both chambers can
    pass a bill on one day. A stored a1 or a2 row stands for the moment and text
    its fingerprint names (#135, #136). An earlier sync sent zone-less times,
    which a database session outside UTC would have stored at another moment,
    where the row could pass for a different action. Any other row stands for
    its own moment and text. _counterparts then goes by chamber.

    An undated action is present when any stored row on its bill has its text,
    but only a stored undated row takes its metadata: a dated row records its
    own event. When a scrape also gives that text a real date, the dated action
    speaks for it.
    """
    # One local row per action. Several local bills can map to one stored bill,
    # so pick the same row whatever order they arrive in: the metadata
    # _local_rank puts last, with an undated action's first date seen.
    dated_rows: dict[_Event, dict[str | None, list[dict]]] = {}
    undated_rows: dict[tuple, list[dict]] = {}
    for row in local_rows:
        bill, text = _bill_key(row["bill_id"]), row["action_text"]
        if is_undated_fingerprint(row["fingerprint"]):
            undated_rows.setdefault((bill, text), []).append(row)
        else:
            event = bill, _instant(row["occurred_at"]), text
            dated_rows.setdefault(event, {}).setdefault(row["chamber"], []).append(row)
    undated = {
        key: {**max(rows, key=_local_rank),
              "occurred_at": first_seen(row["occurred_at"] for row in rows)}
        for key, rows in undated_rows.items()
    }

    named = {(bill, name): (bill, moment, text)
             for bill, moment, text in dated_rows for name in _dated_names(moment, text)}
    copies_of_event: dict[_Event, list[dict]] = {}
    texts: set[tuple] = set()
    undated_copies: dict[tuple, list[dict]] = {}
    for row in remote_rows:
        bill, text = _bill_key(row["bill_id"]), row["action_text"]
        event = (named.get((bill, row["fingerprint"]))
                 if row["fingerprint"].startswith((ACTION_SCHEME, EVENT_SCHEME))
                 else (bill, _instant(row["occurred_at"]), text))
        if event is not None:  # None: its fingerprint names no action this scrape dates.
            copies_of_event.setdefault(event, []).append(row)
        texts.add((bill, text))
        if is_undated_fingerprint(row["fingerprint"]):
            undated_copies.setdefault((bill, text), []).append(row)

    writes: list[dict | None] = []
    for event, by_chamber in dated_rows.items():
        actions = {chamber: max(rows, key=_local_rank) for chamber, rows in by_chamber.items()}
        for chamber, target in _counterparts(actions, copies_of_event.get(event, [])).items():
            writes.append(_action_write(actions[chamber], target, occurred_at=event[1], undated=False))
    dated_texts = {(bill, text) for bill, _, text in dated_rows}
    for key, row in undated.items():
        if key in dated_texts:
            continue
        copies = undated_copies.get(key)
        if copies:
            writes.append(_action_write(row, min(copies, key=_undated_rank),
                                        occurred_at=_instant(row["occurred_at"]), undated=True))
        elif key not in texts:
            writes.append(_action_write(row, None, occurred_at=_instant(row["occurred_at"]),
                                        undated=True))
    return [write for write in writes if write is not None]


def _write_action_changes(client: httpx.Client, changes: list[dict]) -> int:
    inserts = [{column: value for column, value in row.items() if column != "stored_fingerprint"}
               for row in changes if row["stored_fingerprint"] is None]

    # Ignore fingerprint races so a stale plan can't overwrite a stored date.
    written = _upsert(
        client, "bill_actions", inserts, on_conflict="bill_id,fingerprint", ignore_duplicates=True,
    )
    for row in changes:
        stored = row["stored_fingerprint"]
        if stored is None:
            continue
        match = {"bill_id": f"eq.{row['bill_id']}", "fingerprint": f"eq.{stored}"}
        changed = {column: row[column] for column in _ACTION_METADATA}
        if row["fingerprint"] != stored:
            changed["fingerprint"] = row["fingerprint"]
        resp = _send_with_retry(
            lambda match=match, changed=changed: client.patch("/bill_actions", params=match, json=changed),
            what="update bill_actions metadata",
        )
        # Only a corrected chamber can meet a unique key here.
        if _lost_action_race(resp):
            raise _ActionEventConflict(written, redact_key(resp.text, SUPABASE_KEY)[:500], [row])
        if resp.status_code >= 300:
            raise RuntimeError(
                f"Supabase update of bill_actions failed ({resp.status_code}): "
                f"{redact_key(resp.text, SUPABASE_KEY)[:500]}"
            )
        written += 1

    return written


def _refuse_old_action_fingerprints(local: sqlite3.Connection) -> None:
    """Stop before any write if the local database holds fingerprints of an older scheme.

    Those can't say whether an action was dated or only observed: #109's a1
    names both the same way, and what came before it hashed a random local bill
    id. Sync would treat an observed action as a dated event and store it again
    at each new observed time. A refresh builds a new database, so only one
    kept from before the current schemes holds them.
    """
    if not _has_column(local, "bill_actions", "fingerprint"):
        return
    (old,) = local.execute(
        "SELECT COUNT(*) FROM bill_actions WHERE substr(fingerprint, 1, 3) NOT IN (?, ?)",
        (ACTION_SCHEME, UNDATED_ACTION_SCHEME),
    ).fetchone()
    if old:
        held = "action has" if old == 1 else "actions have"
        raise RuntimeError(
            f"{old:,} local bill {held} fingerprints from before the "
            f"{ACTION_SCHEME} and {UNDATED_ACTION_SCHEME} schemes, which can't tell a dated action "
            "from one a scrape only observed, so syncing them could store those actions again. "
            "Nothing was written. Delete the local database "
            "(make reset-db does that for db/axiom_bills.sqlite), scrape again, then sync."
        )


def _sync_actions(client: httpx.Client, local: sqlite3.Connection,
                  bill_id_map: dict[str, str]) -> int:
    """Push local actions to bills.bill_actions, a few bills at a time.

    Local actions load at once; stored rows load for a few bills at a time, so
    each remote read stays bounded by those bills. A repeat sync writes no row.
    Returns the number of inserts and updates submitted. A concurrent insert
    can make a submitted insert a no-op.
    """
    by_bill: dict[str, list[dict]] = {}
    for r in local.execute("""
        SELECT bill_id, occurred_at, chamber, action_text,
               normalized_status, source_url, fingerprint
          FROM bill_actions
    """):
        row = dict(r)
        row["bill_id"] = bill_id_map.get(row["bill_id"], row["bill_id"])
        by_bill.setdefault(row["bill_id"], []).append(row)

    written = 0
    for bill_ids in _chunks(sorted(by_bill), _ACTION_BILLS_PER_READ):
        local_rows = [row for bill_id in bill_ids for row in by_bill[bill_id]]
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
                winners = conflict.events.intersection(_event_key(row) for row in remote_rows)
                if not winners - resolved_events:
                    raise conflict
                resolved_events.update(winners)
            changes = _action_changes(local_rows, remote_rows)
            try:
                written += _write_action_changes(client, changes)
                break
            except _ActionEventConflict as exc:
                # Each rejected request is atomic. Re-read this bill group to
                # match the winning row and submit the remaining changes.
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


_BILL_KEY = ("jurisdiction", "session_id", "chamber", "number")
_NEVER_SCRAPED = "1970-01-01T00:00:00+00:00"


def sync(db_path: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    local = _local(db_path)
    _refuse_old_action_fingerprints(local)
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
        bill_id_map = _remote_bill_ids(client, bills_rows, known_remote_sessions)
        # last_scraped_at goes in last (step 12). The next federal refresh starts
        # from the newest one, so a sync that stopped partway after moving it
        # would leave that refresh to skip bills it never finished storing. Until
        # then a stored bill keeps its own, and a new one, whose column can't be
        # empty, says it was never scraped.
        stored_bills, new_bills, scraped_at = [], [], []
        for row in bills_rows:
            local_id, row["id"] = row["id"], bill_id_map[row["id"]]
            scraped_at.append({column: row[column] for column in (
                "id", *_BILL_KEY, "source_url", "last_scraped_at")})
            if row["id"] == local_id:
                new_bills.append(row)
                row["last_scraped_at"] = _NEVER_SCRAPED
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
            _upsert(client, "bills", rows, on_conflict=",".join(_BILL_KEY), chunk=50)
            for rows in (stored_bills, new_bills)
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
        #     checks the required columns before it looks for the stored row, so
        #     source_url goes along unchanged.
        _upsert(client, "bills", scraped_at, on_conflict=",".join(_BILL_KEY))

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
    fingerprint skip never fires and the same sections get re-analyzed
    hourly. Run after ``hydrate-diffs`` and before ``reconcile``: the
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
