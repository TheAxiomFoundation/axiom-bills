#!/usr/bin/env python3
"""Run bill_action_cleanup.sql against a database, one step at a time.

Each command does one step and prints where things stand. A stop at any point
loses nothing. Rerun install, copy, build, verify, swap-back or abort to carry
on: each resumes, or reports what already ran. A swap-back that already ran
prints the rebuild statements again. prepare and swap refuse a second run, so
if one stops without a reply, check that pg_stat_activity no longer shows its
query, then run status: its prepared or swapped field says whether the step
committed. prepare prints the cleanup's id, which status shows as cleanup.
swap-back, abort and finish need it, so one that is run again, after a lost
reply or by mistake, can't undo or end a later cleanup. finish drops the
cleanup's schema in its own transaction, so if it
stops without a reply, rerun it with the same id: it runs again if the first
one never committed, and fails because the cleanup's functions are gone if it
did. prepare, swap, swap-back, abort and finish give up when they can't get a
lock within a few seconds. They then change nothing, so run the step again.
Until finish or abort goes through, bills.bill_actions keeps refusing writes.
Both also lock bills.bills for a moment, so a long read of either table can
stop them. install and every cleanup function that changes anything refuse an
isolation level other than read committed; status and problems only read.
bill_action_cleanup.sql explains the steps and how to reverse them. Its checks
assume one cleanup at a time and no other change to the tables or the
cleanup's schema while it runs.

Before you start:
- Right before prepare, disable each refresh workflow that is enabled, then
  confirm that neither has a run left. A disabled workflow starts no new run.
  Each listing reads every run of one workflow and prints those not completed,
  so go on only when both print nothing: any line names a run that may still
  write, or a listing that failed.
    gh workflow disable refresh-federal-bills.yml -R TheAxiomFoundation/axiom-bills
    gh workflow disable refresh-state-bills.yml -R TheAxiomFoundation/axiom-bills
    gh api --paginate "repos/TheAxiomFoundation/axiom-bills/actions/workflows/refresh-federal-bills.yml/runs?per_page=100" -q '.workflow_runs[] | select(.status != "completed") | [.id, .status] | @tsv' || echo "could not list the federal runs"
    gh api --paginate "repos/TheAxiomFoundation/axiom-bills/actions/workflows/refresh-state-bills.yml/runs?per_page=100" -q '.workflow_runs[] | select(.status != "completed") | [.id, .status] | @tsv' || echo "could not list the state runs"
  Enable only the workflows you disabled, and only after finish, or after abort
  and the rebuild of the fingerprint key: without that key a sync can insert no
  action. From prepare until finish or abort, bills.bill_actions refuses
  inserts, updates and deletes, deletions that cascade from bills included. A
  refresh fails at its first new or changed action, after writing other tables.
  The old table's rows never change, so swap-back returns it as it was.
- Check that the database reads a time with no zone as UTC, because older syncs
  sent some that way (issue #135). The first query should answer UTC or
  Etc/UTC, and the second should find no row.
    show timezone;
    select setrole::regrole, setconfig from pg_db_role_setting where exists (select from unnest(setconfig) s where s ilike 'timezone=%');
  Any other answer means some actions may be stored at another moment than the
  one a sync looks for. Settle that first: the cleanup keeps the stored times,
  and the next refresh would store each such action again beside them.
- Confirm in Studio's Backups page that a backup exists from after the last
  refresh: only a backup can undo finish.
- Right before prepare, note where an ordinary federal refresh, one given no
  since, bills or full_refresh, starts: the newest last_scraped_at among
  federal bills (issue #95).
    select max(last_scraped_at) from bills.bills where jurisdiction = 'us';
  Run it again after finish or abort. If the answer is later than the one you
  noted, look for federal runs during the cleanup: one may have moved that
  starting point past bills whose actions, versions and texts it never stored.
  Then run the federal workflow with since set to the answer you noted: once
  with no congress, for the default Congress, and once naming each other
  Congress such a run covered. The default Congress changes on 1 January of
  odd years, next in 2027. A run lists bills from the newest update back to
  since, so an earlier since only lists more: these runs start no later than
  an ordinary refresh would. Keep the answer you noted until they succeed. A
  run stopped before its last step, sync-supabase, writes no bills; one
  stopped during it may already have moved the starting point, so run it again
  with the same since. A run that named bills or set full_refresh doesn't use
  that starting point: run it again with the same inputs. This note doesn't
  cover a first answer of null, from no federal bills, and doesn't promise a
  catch-up within the workflow's time limit; issue #95 tracks the starting
  point itself.
  New York's refresh saves its starting point only after its sync succeeds, so
  its next run fetches again whatever a failed one didn't store. The other
  state refreshes keep no starting point: a rerun stores what the source still
  shows, but not a Maryland status or Oregon location the source has since
  replaced.
- After updating this checkout partway through a cleanup, run install again
  before the next step, so the installed functions match this file. Install
  refuses while a copy of the file with other rules is installed: finish or
  abort that cleanup with the checkout that installed it, and remove that copy
  as its notes say, then install this one.
- Run no vacuum full or cluster on bills.bill_actions until swap: swap refuses
  after either, so you would have to abort and start again. Plain vacuum,
  autovacuum included, is safe.
- Check available disk space in Studio's Compute and Disk page.

On production, through the Management API (SUPABASE_ACCESS_TOKEN in the
environment), from the repository root:

    python3 supabase/manual/bill_action_cleanup.py --ref <project ref> install
    python3 supabase/manual/bill_action_cleanup.py --ref <project ref> prepare
    # Keep the cleanup id it prints: swap-back, abort and finish need it.
    python3 supabase/manual/bill_action_cleanup.py --ref <project ref> copy --pause 1
    python3 supabase/manual/bill_action_cleanup.py --ref <project ref> build
    python3 supabase/manual/bill_action_cleanup.py --ref <project ref> verify --pause 1
    python3 supabase/manual/bill_action_cleanup.py --ref <project ref> problems
    python3 supabase/manual/bill_action_cleanup.py --ref <project ref> swap
    # Look at some bill pages, then:
    python3 supabase/manual/bill_action_cleanup.py --ref <project ref> finish --cleanup <id>

To go back before swap:

    python3 supabase/manual/bill_action_cleanup.py --ref <project ref> abort --cleanup <id>
    # Then rebuild the fingerprint key with the statements abort prints, over
    # a direct connection.

To go back after swap, before finish:

    python3 supabase/manual/bill_action_cleanup.py --ref <project ref> swap-back --cleanup <id>
    # Rebuild the fingerprint key with the statements swap-back prints, over
    # a direct connection. abort refuses until the key is valid.
    python3 supabase/manual/bill_action_cleanup.py --ref <project ref> abort --cleanup <id>

Either way, refreshes can resume once the key is back and abort has lifted
the write block.

Against any other Postgres, use --url <connection string> in place of --ref, with
psql on PATH and no token.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from collections import Counter
from collections.abc import Callable
from pathlib import Path

SQL_FILE = Path(__file__).with_name("bill_action_cleanup.sql")

REBUILD_UNIQUE_INDEX = """\
-- Run these over a direct connection, one at a time, before any sync writes.
-- If an earlier attempt stopped partway: when the index exists but is invalid,
-- first run drop index concurrently bills.bill_actions_bill_id_fingerprint_key;
-- when it is valid, run only the alter table statement. When the constraint
-- already exists, the key is back, so run abort.
set statement_timeout = 0;
create unique index concurrently bill_actions_bill_id_fingerprint_key
  on bills.bill_actions (bill_id, fingerprint);
alter table bills.bill_actions add constraint bill_actions_bill_id_fingerprint_key
  unique using index bill_actions_bill_id_fingerprint_key;
"""

DROP_STAGING_SCHEMAS = """\
-- Remove the staging schemas after abort and the key rebuild if cleanup is over.
--   drop schema bill_action_cleanup cascade;
--   drop schema bill_action_cleanup_old;
"""


# The steps that undo or end a cleanup, and so have to be told which one.
STEPS_BY_ID = ("swap-back", "abort", "finish")


class Database:
    def run(self, sql: str) -> str:
        """Run SQL and return its result as text. Callers select one value."""
        raise NotImplementedError

    def call(self, sql: str) -> dict:
        return json.loads(self.run(sql))


class ManagementApi(Database):
    def __init__(self, ref: str, token: str) -> None:
        self.url = f"https://api.supabase.com/v1/projects/{ref}/database/query"
        self.token = token

    def run(self, sql: str) -> str:
        request = urllib.request.Request(
            self.url,
            data=json.dumps({"query": sql}).encode(),
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "User-Agent": "axiom-bills-action-cleanup",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=180) as response:
                rows = json.load(response)
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"{error.code}: {error.read().decode()[:2000]}") from error
        except http.client.HTTPException as error:
            raise RuntimeError(f"the reply broke off: {error}") from error
        if not rows:
            return ""
        value = next(iter(rows[0].values()))
        if value is None:
            return ""
        return value if isinstance(value, str) else json.dumps(value)


class Psql(Database):
    def __init__(self, url: str) -> None:
        self.url = url

    def run(self, sql: str) -> str:
        done = subprocess.run(
            ["psql", self.url, "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1"],
            input=sql,
            capture_output=True,
            text=True,
            check=False,
        )
        if done.returncode != 0:
            raise RuntimeError(done.stderr)
        return done.stdout.strip()


def _walk(
    database: Database,
    *,
    function: str,
    through: str,
    pages: int,
    pause: float,
    max_batches: int | None,
    retries: int,
    say: Callable[[str], None],
) -> dict:
    """Call a batch function page range by page range until the last page.

    The ledger says where to go next, so a lost reply can't skip a batch or run
    one twice: the function refuses a range out of order, and each retry starts
    from what the database says.
    """
    started = time.monotonic()
    batches = 0
    failures = 0
    status = database.call("select bill_action_cleanup.status()")
    if not status["prepared"]:
        raise RuntimeError("run prepare first")
    if function == "verify_batch" and not status["built"]:
        raise RuntimeError("run build first")
    first_seen = status[through]
    while status[through] < status["heap_pages"]:
        if max_batches is not None and batches >= max_batches:
            break
        first = status[through]
        try:
            status = database.call(f"select bill_action_cleanup.{function}({first}, {first + pages})")
        except (RuntimeError, OSError) as error:
            failures += 1
            say(f"{function}({first}) failed ({failures}/{retries}): {error}")
            if failures >= retries:
                raise
            time.sleep(30 * failures)
            status = database.call("select bill_action_cleanup.status()")
            continue
        failures = 0
        batches += 1
        if batches % 50 == 0 or status[through] >= status["heap_pages"]:
            done = status[through] - first_seen
            rate = done / max(time.monotonic() - started, 0.001)
            left = (status["heap_pages"] - status[through]) / rate if rate else 0
            say(f"{function}: page {status[through]:,} of {status['heap_pages']:,}, "
                f"{rate:,.0f} pages/s, about {left / 60:,.0f} min left, "
                f"{status['rows_kept']:,} rows kept of {status['rows_read']:,} read, "
                f"{status['rows_verified']:,} verified, {status['rows_missing']:,} missing")
        if pause:
            time.sleep(pause)
    return status


def run_step(
    database: Database,
    step: str,
    *,
    pages: int = 1000,
    pause: float = 0,
    max_batches: int | None = None,
    retries: int = 5,
    cleanup: str | None = None,
    say: Callable[[str], None] = print,
) -> dict | list:
    if step in STEPS_BY_ID and not cleanup:
        raise ValueError(f"{step} needs --cleanup, the id prepare printed")
    this_one = f"'{uuid.UUID(cleanup)}'::uuid" if cleanup else ""
    if step == "install":
        database.run(SQL_FILE.read_text(encoding="utf-8"))
        return database.call("select bill_action_cleanup.status()")
    if step == "status":
        return database.call("select bill_action_cleanup.status()")
    if step == "prepare":
        status = database.call("select bill_action_cleanup.prepare()")
        say(f"cleanup id {status['cleanup']}: {', '.join(STEPS_BY_ID)} need it")
        return status
    if step == "copy":
        return _walk(database, function="copy_batch", through="copied_through", pages=pages,
                     pause=pause, max_batches=max_batches, retries=retries, say=say)
    if step == "build":
        calls: Counter[str] = Counter()
        while piece := database.run("select bill_action_cleanup.build_next()"):
            kind = piece.split(" ")[0]
            calls[kind] += 1
            # Each of these can take thousands of calls, so report every 100th.
            if kind in ("fields", "snapshot") and calls[kind] % 100:
                continue
            say(f"built {piece}")
        return database.call("select bill_action_cleanup.status()")
    if step == "verify":
        return _walk(database, function="verify_batch", through="verified_through", pages=pages,
                     pause=pause, max_batches=max_batches, retries=retries, say=say)
    if step == "problems":
        return database.call("select to_jsonb(bill_action_cleanup.problems())")
    if step == "swap":
        return database.call("select bill_action_cleanup.swap()")
    if step == "swap-back":
        status = database.call(f"select bill_action_cleanup.swap_back({this_one})")
        say("The old table is back, and still refuses writes. Rebuild its fingerprint key, then run abort.")
        say(REBUILD_UNIQUE_INDEX)
        return status
    if step == "abort":
        status = database.call(f"select bill_action_cleanup.abort({this_one})")
        if status["fingerprint_key_needs_rebuild"]:
            say(REBUILD_UNIQUE_INDEX)
        say(DROP_STAGING_SCHEMAS)
        return status
    if step == "finish":
        return database.call(f"select bill_action_cleanup.finish({this_one})")
    raise ValueError(f"unknown step {step}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--ref", help="Supabase project ref, for the Management API")
    target.add_argument("--url", help="Postgres connection string, for psql")
    parser.add_argument("step", choices=["install", "status", "prepare", "copy", "build", "verify",
                                         "problems", "swap", "swap-back", "abort", "finish"])
    parser.add_argument("--pages", type=int, default=1000, help="heap pages per batch")
    parser.add_argument("--pause", type=float, default=0, help="seconds to wait between batches")
    parser.add_argument("--max-batches", type=int, help="stop after this many batches")
    parser.add_argument("--cleanup", help="the cleanup's id, which prepare and status print;"
                                          f" {', '.join(STEPS_BY_ID)} need it")
    args = parser.parse_args()
    if args.ref:
        token = os.environ.get("SUPABASE_ACCESS_TOKEN")
        if not token:
            sys.exit("Set SUPABASE_ACCESS_TOKEN")
        database: Database = ManagementApi(args.ref, token)
    else:
        database = Psql(args.url)
    result = run_step(database, args.step, pages=args.pages, pause=args.pause, max_batches=args.max_batches,
                      cleanup=args.cleanup)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
