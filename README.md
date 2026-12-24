# axiom-bills

Live bill tracking for federal and state legislatures, feeding the Axiom
encoding pipeline. Not a wrapper around OpenStates or LegiScan — pulls
directly from authoritative sources (Congress.gov, state legislatures).

## Layout

```
axiom-bills/
  packages/
    scrapers/      # Python. Per-jurisdiction bill scrapers + writer.
    api/           # FastAPI read API.
    web/           # Vite + React frontend (jurisdiction-first).
  db/
    migrations/    # Plain .sql files, applied in order.
    axiom_bills.sqlite   # created by `make migrate`
```

## Jurisdictions

The CLI registry (`axiom-bills list`) wires the federal scraper plus 51
state-level jurisdictions — all 50 states and DC — each with its own
scraper, status vocabulary, kind classifier, and citation extractor.
The `coverage` column describes scraper implementation. The dashboard
reports recorded ingestion using stored bills and their scrape timestamps.
A sample of the sources (the registry in `cli.py` is authoritative):

| Code    | Source                        | Scraper     |
|---------|-------------------------------|-------------|
| `us`    | Congress.gov API              | Full impl   |
| `us-al` | alison.legislature.state.al.us official GraphQL | Full impl   |
| `us-ak` | akleg.gov BASIS               | Full impl   |
| `us-ny` | legislation.nysenate.gov API  | Full impl   |
| `us-co` | leg.colorado.gov              | Full impl   |
| `us-de` | legis.delaware.gov JSON feeds | Full impl   |
| `us-fl` | flsenate.gov                  | Full impl   |
| `us-id` | legislature.idaho.gov         | Full impl   |
| `us-ks` | Kansas KLISS REST API         | Full impl   |
| `us-ma` | malegislature.gov public API  | Full impl   |
| `us-md` | mgaleg.maryland.gov JSON data | Full impl   |
| `us-mn` | revisor.mn.gov                | Full impl   |
| `us-nc` | ncleg.gov official RSS feeds  | Full impl   |
| `us-nd` | ndlegis.gov official JSON API | Full impl   |
| `us-ne` | nebraskalegislature.gov       | Full impl   |
| `us-oh` | Ohio SOLAR/LIS API            | Full impl   |
| `us-or` | Oregon OLIS OData API         | Full impl   |
| `us-ri` | status.rilegislature.gov      | Full impl   |
| `us-sd` | sdlegislature.gov official API | Full impl   |
| `us-ut` | le.utah.gov official JSON     | Full impl   |
| `us-wi` | docs.legis.wisconsin.gov      | Full impl   |
| `us-wy` | wyoleg.gov official OData API | Full impl   |

## Quickstart (no Docker, SQLite under the hood)

```bash
# 1. Install scrapers + API
cd packages/scrapers && uv sync --extra dev
cd ../api && uv sync

# 2. Install frontend
cd ../web && npm install
cd ../..

# 3. Create the DB
make migrate

# 4. Free API keys
export CONGRESS_API_KEY=...   # https://api.congress.gov/sign-up/
export NYSENATE_API_KEY=...   # https://legislation.nysenate.gov/

# 5. Pull some bills
make scrape-federal
make scrape-ny
make scrape-co
make scrape-de
make scrape-fl
make scrape-id
make scrape-ks
make scrape-md
make scrape-mn
make scrape-oh
make scrape-or
make scrape-sd
make scrape-ut
make scrape-wi

# 6. Two terminals:
make api    # http://127.0.0.1:8000  (docs at /docs)
make web    # http://127.0.0.1:5180
```

You can also open `db/axiom_bills.sqlite` in any SQLite browser to poke
at the data directly.

If `make migrate` encounters an unexpected SQL error, it rolls back the
failing file's transactional schema and row changes. Earlier files stay
applied. The initial migration switches SQLite to WAL before its transaction,
so WAL can remain enabled after a failure.

## Deploy (Supabase + Vercel)

End state: the frontend at `packages/web/` reads directly from a
Supabase Postgres project; no API service runs in production. Diffs
are precomputed and stored in `bills.bills.diffs` (JSONB).

```bash
# 1. Create a Supabase project (call it axiom-bills). Apply migrations:
#    Studio → SQL Editor → run supabase/migrations/*.sql in filename order.
#    Run SET search_path TO bills, public; in the same SQL Editor execution
#    as each file from 20260602033000 through 20260602055000.
#    For separate psql connections, set PGOPTIONS='-c search_path=bills,public'.
#    Then in API settings, add `bills` to "Exposed schemas".

# 2. From the project's Settings → API page, grab:
#      Project URL              → SUPABASE_URL
#      anon public key          → SUPABASE_ANON_KEY (frontend)
#      service_role secret key  → SUPABASE_SERVICE_KEY (sync only)

# 3. Push local SQLite → Supabase (idempotent; safe to re-run):
export SUPABASE_URL=https://<project>.supabase.co
export SUPABASE_SERVICE_KEY=eyJ...           # service_role
cd packages/scrapers
.venv/bin/python -m axiom_bills.cli precompute-diffs   # fills bills.diffs
.venv/bin/python -m axiom_bills.cli hydrate-diffs      # keeps stored sections the corpus missed
.venv/bin/python -m axiom_bills.cli sync-supabase      # uploads to PG

# 4. Frontend env:
cd ../web
cp .env.example .env.local
#   VITE_SUPABASE_URL=...     # same URL
#   VITE_SUPABASE_ANON_KEY=...# anon key
npm run dev                                  # http://127.0.0.1:5180

# 5. Vercel:
#    - New project pointing at packages/web/
#    - vercel.json (already committed) declares the Vite framework
#    - Set VITE_SUPABASE_URL and VITE_SUPABASE_ANON_KEY in env vars
#    - Push to main → the Deploy web workflow ships to production
#      (.github/workflows/deploy-web.yml; needs the VERCEL_TOKEN secret)
```

Production deploys run from `.github/workflows/deploy-web.yml` on every
push to `main` that touches `packages/web/`. It needs one repo secret,
`VERCEL_TOKEN` (create at https://vercel.com/account/tokens). Until that
secret is set the workflow skips with a warning; deploy manually in the
meantime with `cd packages/web && vercel --prod`.

Every table in `bills` has row-level security and one policy, "Public read",
which lets anon and authenticated select every row. Only the service role
writes, and it bypasses row-level security. The views run with their caller's
rights (`security_invoker`), so the same policies apply through them.

A migration that adds a table to `bills` must, in the same file, create its
"Public read" policy and then enable row-level security. Give the new table a
row in `LATER_SEED_ROWS` in
`packages/scrapers/tests/test_supabase_row_level_security.py`, so the tests can
compare what each role reads. A migration that creates or replaces a view must
create it `with (security_invoker = true)`, because `create or replace view`
resets view options. The migrations need PostgreSQL 15 or later.

That test file's file checks run everywhere. Its Postgres checks replay the
migrations and test each role's access. They need `psql` on `PATH` and
`AXIOM_BILLS_TEST_POSTGRES_URL` set to a superuser connection on PostgreSQL 15
or later. Without the URL they skip, except when `CI` is set, where they fail.
CI runs them on `postgres:17`.

Earlier refreshes could store another copy of an action already in Supabase,
because the action fingerprint hashed a new local bill ID on each run. Sync now
names an action by its moment, chamber and text (`a2:`), since both chambers can
pass a bill on one day, or by its text alone (`u1:`) when its scraper marks it
undated. An unchanged repeat sync writes no action rows.

A dated action matches the stored row of its moment, text and chamber. An `a2:`
row, or an `a1:` one that main's sync wrote from #109 on, goes by the moment and
text its fingerprint names, and any other row by its own. When a scrape names a
chamber that no row there has, and a row there has one the scrape doesn't name,
sync corrects that row's chamber and adds no row. An undated action updates only
a `u1:` row, and any stored row with its text counts as present.

When a source corrects an action's date, both dates stay as two rows. The scrapers
store no source id for an action, so sync can't tell a corrected date from a
second event in the same words, and a second event must never be lost.

Sync refuses a local SQLite file that still holds older fingerprints, `a1:` ones
included: delete it and scrape again (`make reset-db` deletes and remigrates
`db/axiom_bills.sqlite`).

Maryland's feed gives its milestone times no zone. The old parser read them in
the host's zone, and the refresh workflows run on GitHub's Ubuntu runners, which
use UTC. The parser now reads them as UTC on any host, so the actions those
refreshes stored keep their identities.

`supabase/manual/bill_action_cleanup.py` removes stored copies that share a bill,
instant, text and chamber, and Maryland's snapshot copies. It builds a replacement
table in batches, verifies it against the old table and swaps it in.
`bill_action_cleanup.sql` explains each step and how to reverse it, and
`bill_action_cleanup.py` what to do before the first one.

From `prepare` until `finish` or `abort`, `bills.bill_actions` refuses inserts,
updates and deletes, so start no refresh in that time. After an `abort`, a sync
can insert no action until the fingerprint key is rebuilt, with the statements
`abort` prints. A step that can't get a lock within a few seconds gives up and
changes nothing: run it again. The cleanup's checks assume one cleanup at a time
and no other change to the tables while it runs. `swap-back`, `abort` and
`finish` take the id `prepare` prints, so running one of them again can't undo or
end a later cleanup.

Cleanup keeps one row per bill, instant, text and chamber. Rows that differ only
in chamber stay apart, because nothing in them tells two chambers' actions from
one action whose chamber changed.

It also folds Maryland's snapshots, each into one row per bill and text with the
earliest date among its copies, but only where the stored rows show what they
are. The old parser dated the text "Passed by the General Assembly" with the
feed's own time and nothing else, so a Maryland bill holding that text at a time
with seconds or fractions in UTC marks a feed's time. At such a time that text
folds, and so does a bill's one other text, which is its status. A bill with two
or more other texts there keeps them all. So does every bill at any other time,
however many bills share it. `bill_action_cleanup.sql` says what this takes from
the feed itself, and how Maryland's 2026 list bears it out.

A row whose time and text already have a stored row under a valid `a2:`
fingerprint keeps its time: sync writes that fingerprint only for an action its
parser dated, and the cleanup writes it for the dated rows it keeps. Other rows
keep their exact time too, so copies that older refreshes stored at different
times, such as actions dated with the refresh's clock or Oregon locations dated
by a record's modified time, stay. A kept row takes its status and source URL
from its latest copy.

`prepare` lists Maryland's bills once, so correcting a bill's jurisdiction later
doesn't change that cleanup. `install` and every cleanup function that changes
anything refuse to run at an isolation level other than read committed; `status`
and `problems` only read. `install` refuses while a copy of the file with other
rules is installed. `prepare` gives the new table the old one's grants, policies,
options and comments, and refuses a table with something it doesn't carry over,
such as a trigger, a publication or a column the copy doesn't write; `swap`
compares it all again. Run no `vacuum full` or `cluster` on `bills.bill_actions`
until `swap`, which refuses after either. Plain vacuum is safe.

Until the cleanup runs, a sync reads every stored copy of its bills' actions,
so a refresh of a state with many copies may hit the statement timeout after
earlier groups have written. Run the cleanup before refreshing such a state.

The event-key migration adds a unique index on bill, instant, action text hash
and chamber, with no chamber counted as one. An index already under the key's
name must be that key, valid and
immediate, and then the migration does nothing more, whatever its guard
setting. Otherwise it fails on exact copies of an event, saying so, and it
refuses a table over its guard, 5 million rows unless
`axiom_bills.event_key_row_guard` sets another (an empty setting keeps the
default), by the table's row estimate or, when it has none, by counting. A table
holding exact copies needs the cleanup first, and so does one over the guard
unless the guard is raised. Apply
the migration after the cleanup's `finish`: a `swap-back` before then takes the
replacement table's key with it. When an insert hits the event key, sync
re-reads the bills and replans while each re-read shows a new winning row.

A sync writes each bill's `last_scraped_at` last, after everything else. The next
federal refresh starts from the newest one, so after a sync that stopped partway
it lists the same bills again.

`packages/scrapers/tests/test_bill_action_identity.py` checks the sync's
properties. `test_bill_action_postgrest.py` and `test_bill_action_cleanup.py`
run whole syncs through PostgREST. Those cases also need
`AXIOM_BILLS_TEST_POSTGREST` set to the PostgREST binary. Without it they skip,
except when `CI` is set, where they fail. CI downloads PostgREST v14.18.

The FastAPI service in `packages/api/` is kept for local development
convenience (the dev proxy was removed). Production no longer runs it.

## The encoding loop (Pipeline B)

When a bill's amendment ops target a section that rulespec-us encodes,
the tracker computes a *rule variant*: the baseline YAML plus a patched
version reflecting the bill. Scalar substitutions patch automatically;
list/structural changes get an LLM-drafted proposal
(`propose-llm-variants`, needs `ANTHROPIC_API_KEY`).

Variant proposals and reconciliation verdicts default to `claude-sonnet-5-5`.
Set `AXIOM_LLM_MODEL` to override both; both paths send
`output_config.effort`, so the override must be a model that accepts it
(Sonnet 4.5 and Haiku 4.5 do not). Proposals use low effort;
reconciliation uses medium effort, with a 16,000-token budget per call for
both paths. Stored proposals and verdicts retain their original provenance.

```
index-encodings --repo ~/rulespec-us   # rulespec inventory → axiom_encodings
precompute-graph --repo ~/rulespec-us  # rulespec dependency graph → encoding_graphs
fetch-texts / precompute-diffs         # bill text → parsed ops (bills.diffs)
hydrate-diffs                          # keep stored sections the corpus no longer serves
trigger-encodes -j us                  # staleness signals → encode_queue (enqueue-only)
precompute-variants                    # ops × encodings → rule_variants
hydrate-variants                       # reuse prior LLM proposals from Supabase
propose-llm-variants                   # draft the rest via Claude
hydrate-reconciliations                # reuse prior verdicts from Supabase
reconcile -j us                        # agentic bill↔encoding verdicts → bill_reconciliations
sync-supabase                          # push everything up
export-variants --out ./patches        # patched YAML + manifest for downstream
```

`precompute-diffs` rebuilds every section from the live corpus, and a
fresh database (every CI run) has nothing else to go on. When the corpus
does not serve a section that an earlier run matched, `hydrate-diffs`
keeps what that run stored and marks it `corpus_stale`. It never touches
a section the fresh run matched.

- When today's parse reads the same operations as the stored one, the
  whole stored section comes back, diff included.
- When the parse changed (the parser moves between runs, so an unchanged
  bill text does not mean unchanged operations), only the corpus facts
  come back: the current-law text, heading, path and source. The
  operations are today's, none applied, there is no diff, and the
  section is marked `corpus_diff_dropped`.

`corpus_text_as_of` is the stored section's `corpus_fetched_at`: when
its text came from the corpus, which a local cache can make earlier than
the run. Sections written before that field existed fall back to the
row's `last_scraped_at`, which is only a bound, and
`corpus_text_as_of_exact` is then false. `sync-supabase` applies the same merge as a backstop, so
a run that skips `hydrate-diffs` still cannot overwrite matched text
with a miss. The web app labels these sections.

`fetch-texts` prefers HTML > XML > TXT > PDF; PDF text **is** fetched
(extracted via pypdf — scanned/encrypted PDFs are skipped).

`precompute-graph` snapshots the rulespec module dependency graph
(imports, proof-atom imports, formula references) that the web app's
Impact tab renders, with the bill's touched sections overlaid.

`reconcile` (needs `ANTHROPIC_API_KEY`) produces two enum-constrained
verdicts per touched section — billVsLaw (is the change substantive?)
and modelVsLaw (would the encoding be wrong post-enactment?) — that
drive the web app's triage view. `hydrate-reconciliations` runs first
in CI so unchanged sections reuse stored verdicts instead of
re-spending tokens.

The loop is *iterative*: each variant row stores a fingerprint of the
ops + baseline it was computed from (`source_ops_fingerprint`) and the
bill text hash (`source_text_sha256`). Re-running with unchanged inputs
is a no-op — LLM proposals survive. When an engrossed/enrolled text
changes the ops, the variant recomputes, the stale proposal is cleared
with a note, and the next `propose-llm-variants` re-drafts it.

The hourly federal refresh workflow runs the whole chain (it checks out
rulespec-us and indexes it each run). Downstream consumers read the
`bills.current_rule_patches` view in Supabase (latest patched YAML per
bill/file with bill status attached) or use `export-variants` locally.

## Closing the loop: the encode queue

`trigger-encodes` materializes the re-encode queue (`encode_queue`, one
row per bill × citation × reason) from three staleness signals:

- `needs_new_encoding` — a bill adds provisions inside an encoded
  program area that no rule file covers yet (encoder backlog);
- `stale_variant` — a bill's ops fingerprint changed and superseded a
  previously drafted LLM variant;
- `enacted_touch` — an enacted/signed bill amends an encoded file, so
  the baseline encoding itself is stale.

Rows are enqueue-once: a later scan never resurrects an existing row,
so a dismissed row stays dismissed. CI runs the enqueue-only scan
hourly; the pending count surfaces on the bill page ("N citations
queued for re-encode").

Running the queue is local and human-gated:

```bash
export AXIOM_CORPUS_PATH=~/axiom-corpus          # axiom-corpus clone
export AXIOM_POLICY_REPO_PATH=~/rulespec-us      # rulespec clone
export AXIOM_RULES_ENGINE_PATH=~/axiom-rules-engine
axiom-bills trigger-encodes -j us --run --limit 3
```

Each pending row shells out to `axiom-encode encode "<citation>" …`
(validate-only — never `--apply`; applying needs the signing supervisor)
with output under `$AXIOM_ENCODE_OUTPUT` or
`~/.axiom-bills/encode-runs/<queue-id>`, and records ran/failed plus the
exit code, output dir, and a stderr tail on the row.

**Manual prerequisite for enacted bills**: the encoder reads signed
axiom-corpus releases — it cannot consume bill text directly. The loop
for an enacted bill is: bill enacted → axiom-corpus ingests the amended
law text → a signed corpus release ships → the encode toolchain re-pins
to it → run the queue. Until the corpus catches up, an `enacted_touch`
run re-encodes against pre-enactment law and is only useful as a
baseline check.

## How a scrape works

```
RateLimitedClient  → Congress.gov / NYSenate JSON
        ↓
  Bill / BillAction / BillVersion  (pydantic)
        ↓
  axiom_bills._common.db.write()
        ↓
  SQLite: bills (upsert), bill_actions (one row per fingerprint),
          bill_versions, scrape_runs
        ↓
  _refresh_current_status() rolls up actions → bills.current_status
  using STATUS_ORDER so out-of-order actions can't unwind progress.
```

The status-text → normalized-status map lives per-jurisdiction in
`jurisdictions/<code>/bill/status.py`, covered by
`tests/test_status_patterns.py` (24 patterns currently green).

### New York's refresh

The first run for a session chooses a feed cursor before it reads the session's
bill listing. Later runs read the bill update feed with an overlap and append
newly discovered bills after the saved pending list. The scraper checks page
offsets and rechecks the last item of each page at the start of the next.
A mismatch stops planning without advancing the checkpoint. Some changes
can leave page boundaries intact, so the first poll across a calendar month
boundary also queues the current session's full listing after pending bills
and feed changes. The scraper verifies each detail response's base print
number and session and writes each validated bill to SQLite as it arrives.
This uses the initial-load and bounded-poll pattern in the
[Open Legislation update guide](https://legislation.nysenate.gov/static/docs/html/keeping_up.html).

The refresh workflow gives the scrape a 28-minute budget inside the job's
60-minute cap, reserving time for setup, hydration and steps after the scrape.
Requests, including in-flight response reads, use the remaining budget. New
York starts requests at least 0.1 seconds apart and treats redirect responses
as errors. A `Retry-After` wait applies across bills and sessions in the
dispatch. A 429 or 503 asking for more than 300 seconds stops the dispatch.
Direct and full-matrix dispatches share the same job concurrency group for
each jurisdiction.

`hydrate-refresh-state` loads each session's checkpoint. The scrape tries
earlier sessions with pending bills before the current session under the same
deadline. The workflow calls `push-refresh-state` only after `sync-supabase`
succeeds. If sync is interrupted after some batches commit, the next dispatch
can repeat that work from the previous checkpoint. Sync matches actions
within each bill by timestamp and text across fresh databases. Hydration requires
`bills.refresh_state`, which is created by the migration that also corrects
the chamber labels used to match bills during sync.

The workflow uses the `scrape` exit code to decide whether to sync.

| Exit | When | What the workflow does |
|---|---|---|
| 0 | The run completes its planned work | Syncs and saves the checkpoint |
| 4 | The budget alone stops the scrape with work remaining after fetching at least one bill, including while planning a later session | Syncs, saves the checkpoint and warns |
| 3 | A bill fails, planning a later session fails for a reason other than the budget, or the budget runs out after a successful plan but before the first bill is fetched | Syncs completed work, saves the checkpoint and fails the job |
| Any other | Planning the first session fails, including a timeout, or the scrape hits an unexpected error | Fails the job before sync |

Any terminal 4xx other than a 404 stops the session's fetches, as do three
other consecutive failures. The scrape ordinarily treats a 404 as a removal
and retains the stored row. Ten consecutive 404s stop the session and requeue
those bills, which can happen again if all ten bills were genuinely removed.
A `--limit` run bypasses the checkpoint. The reported seconds per bill measure
scrape throughput, including planning, pacing, retries and SQLite writes.

## Why not OpenStates

OpenStates is a great normalizer but: (a) free-tier rate limits make
full 50-state coverage painful, (b) topic-search is keyword-driven so
novel policy areas miss, (c) we want to own the status-normalization
mapping per state — that's what determines when Pipeline B fires the
"enactment" signal into the encoding stack.

## Status

Prototype, but broad: the registry wires federal plus all 51
state-level jurisdictions (50 states + DC), and the hourly federal
refresh runs the full encoding loop in CI. Schema and scraper base
class are stable enough that tuning a jurisdiction is a per-directory
change under `jurisdictions/<code>/`.

For background on where this slots into the broader Axiom auto-update
layer, see the design conversation in the architecture notes (Pipelines
A/B/C).
