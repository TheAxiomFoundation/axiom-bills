-- Reduce bills.bill_actions to one row per bill, instant and text, with each
-- Maryland snapshot action folded into one row per bill and text. Copies an
-- older refresh stored at different times, other than those snapshots, stay.
--
-- The old sync could store another copy of an action on each refresh because
-- its fingerprint included a new local bill ID. bill_action_cleanup.py runs
-- the cleanup steps and prints their progress. Installing these functions
-- leaves the data in place.
--
-- The replacement table is built in batches to limit the work per transaction.
--
-- The steps:
--
--   prepare    Refuses all writes to the old table and drops its unique index on
--              (bill_id, fingerprint) to free its disk space. It keeps the
--              bill page's idx_actions_bill_occurred index for reads and the
--              event key if already installed. Creates
--              the new table in this file's own schema,
--              where no API role can reach it.
--   copy       Reads the old table in heap order, 1,000 pages at a time unless told
--              otherwise, and adds each action the new table doesn't hold yet. Each batch
--              commits with its place in the ledger, so a stop loses nothing and
--              a rerun picks up where it stopped.
--   build      Adds the remaining indexes and the foreign key to the new table,
--              one statement each, and collapses Maryland's snapshot actions,
--              one snapshot time per call.
--   verify     Reads the old table again and checks that every row has its action
--              in the new table, by date, text and identity scheme. It counts
--              any row it can't find in rows_missing, and swap refuses while
--              that count is above zero.
--   swap       Checks that the new table matches the old one's columns,
--              constraints, indexes, policies and grants, then moves the old
--              table out of the bills schema and the new one in, in one
--              transaction.
--   finish     Drops the old table and staging schemas. Only this step can't be
--              undone from here. Run it once the bill pages look right, about a
--              week later.
--
-- What each kept row holds:
-- - Its action: bill, moment and text. An action's copies share these.
-- - ingested_at: the earliest copy's, so it still says when we first stored it.
-- - chamber, normalized_status, source_url: those of a copy in the last batch that
--   holds one: within that batch the latest ingest, then the later heap place. A
--   later sync updates these
--   fields when the source values change, except on a dated row whose action
--   the scrapers now leave undated, such as a Delaware row dated with the
--   refresh's clock or an Oregon location dated by its record's ModifiedDate:
--   an undated action updates only a u1 row.
-- - fingerprint: the current scheme's, which the sync computes the same way. A u1
--   row that shares its exact time and text with another row takes the dated one.
--
-- Maryland's feed gives its current status and passage by the General Assembly
-- no date, so the old parser dated them with the feed's StatusCurrentAsOf. The
-- fix gives them undated u1 fingerprints; older rows carry each refresh's time.
-- Cleanup treats a Maryland row as one of these snapshots when its time has
-- seconds or fractions of a second, at least 3 Maryland bills hold a row at
-- that exact time, and no row of its exact event holds the valid a1
-- fingerprint of that time and text. The rule assumes what this repository's
-- one-bill fixture can't show: that StatusCurrentAsOf is one time for the
-- whole file, and that milestone times carry only dates or whole minutes. An
-- event a stored row holds under the valid a1 fingerprint of its time and text
-- keeps its time: sync writes that fingerprint only for an action its parser
-- dated, and cleanup writes it for the dated rows it keeps. Such an event
-- neither counts toward the 3 bills nor folds. Copy notes each Maryland bill's
-- times with seconds or fractions, build picks the snapshot times among them
-- and collapses each snapshot by bill and text to its earliest date, and
-- verify checks against the same times. A dated row that fails the test keeps
-- its exact time and text. A stored u1 row absorbs the snapshots of its
-- text and takes the earliest of their dates.
--
-- To reverse:
-- - Before swap: bill_action_cleanup.py abort drops the new table and removes the
--   write block. The old table then needs its unique index back before any sync
--   can write. Run the statements printed by abort over a direct connection.
-- - After swap, before finish: bill_action_cleanup.py swap-back puts the old table
--   back with the new actions and metadata changes made since the swap. If the
--   old event key already represents a new action, its original row receives
--   the new metadata and retains its identity and first-seen fields. A row
--   that stands for several old copies passes its changes to one of them: the
--   copy at its exact event when the old table has the event key, and
--   otherwise the copy whose ID it kept. For a folded snapshot that can be a
--   later copy than the date it shows; see swap_back. Rebuild
--   the original fingerprint key, then run abort to discard the replacement
--   and lift the write freeze. Refreshes can resume after abort. Between swap
--   and swap-back, the journal trigger refuses an insert that swap-back
--   couldn't replay onto a retired row of its own.
-- - After finish: restoring the original table requires a pre-cleanup backup.

begin;
-- Check here as require_read_committed() does below, which a first install
-- hasn't created yet. A snapshot from before the locks could hide a cleanup
-- another session just prepared under other rules.
do $$
begin
  if current_setting('transaction_isolation') <> 'read committed' then
    raise exception 'run this step at read committed isolation, not %',
      current_setting('transaction_isolation');
  end if;
end
$$;
set local lock_timeout = '5s';

create schema if not exists bill_action_cleanup;
revoke all on schema bill_action_cleanup from public;
-- A separate schema, so both tables keep their own names and their indexes' names
-- through the swap, and the swap needs no renames.
create schema if not exists bill_action_cleanup_old;
revoke all on schema bill_action_cleanup_old from public;

create table if not exists bill_action_cleanup.state (
  only_row boolean primary key default true check (only_row),
  heap_pages bigint not null,
  prepared_at timestamptz not null default now(),
  built_at timestamptz,
  swapped_at timestamptz
);

alter table bill_action_cleanup.state add column if not exists rolled_back_at timestamptz;
-- The rules the cleanup was prepared under; see bill_action_cleanup.rules().
alter table bill_action_cleanup.state add column if not exists rules text;

-- Names the rules copy, build and verify apply. Change it whenever a step would
-- treat a stored row differently: install refuses a cleanup prepared under
-- other rules, or before this stamp existed. Only a file that has the stamp
-- checks it, so run install from this file again after updating the checkout.
-- Never install a copy of this file without rules() over a cleanup in
-- progress: it replaces these steps and the rollback trigger with its own, and
-- its trigger can let swap-back lose a write.
create or replace function bill_action_cleanup.rules() returns text
language sql immutable as $$ select 'a1-dated-events-2026-12-08' $$;

create table if not exists bill_action_cleanup.post_swap_writes (
  id uuid primary key,
  inserted boolean not null
);

alter table bill_action_cleanup.post_swap_writes add column if not exists retired_event_id uuid;

create table if not exists bill_action_cleanup.copied (
  first_page bigint primary key,
  next_page bigint not null,
  rows_read bigint not null,
  actions_read bigint not null,
  rows_added bigint not null,
  rows_changed bigint not null,
  undated_rows bigint not null,
  undated_on_whole_seconds bigint not null,
  done_at timestamptz not null default now()
);

create table if not exists bill_action_cleanup.verified (
  first_page bigint primary key,
  next_page bigint not null,
  rows_read bigint not null,
  rows_missing bigint not null,
  done_at timestamptz not null default now()
);

alter table bill_action_cleanup.state add column if not exists snapshots_found_at timestamptz;

-- An earlier install may have copied or verified rows under its old rules. One
-- prepared before state.rules existed has a null there.
do $$
begin
  if exists (select from bill_action_cleanup.state
              where rules is distinct from bill_action_cleanup.rules())
     or ((to_regclass('bill_action_cleanup.undated_bills') is not null
          or to_regclass('bill_action_cleanup.maryland_times') is null)
         and exists (select from bill_action_cleanup.state)) then
    raise exception 'previous cleanup is active: before swap, abort it before reinstalling; after swap, reconcile both tables before continuing';
  end if;
end
$$;
drop table if exists bill_action_cleanup.undated_bills;

-- Swap-back writes each mapped insert onto its own retired row. After the
-- guard, so a journal an earlier install filled reaches the guard's message.
create unique index if not exists post_swap_writes_retired_event_id
  on bill_action_cleanup.post_swap_writes (retired_event_id);

-- Each Maryland bill seen at each time with seconds or fractions, as the copy reads them.
create table if not exists bill_action_cleanup.maryland_times (
  occurred_at timestamptz not null,
  bill_id uuid not null,
  primary key (occurred_at, bill_id)
);

-- The times that date Maryland snapshots, and what build did at each.
create table if not exists bill_action_cleanup.snapshot_times (
  occurred_at timestamptz primary key,
  bills bigint not null,
  rows_changed bigint,
  rows_removed bigint
);

-- db.action_fingerprint in SQL. test_bill_action_cleanup.py holds the two together.
create or replace function bill_action_cleanup.action_fingerprint(
  occurred_at timestamptz, action_text text, undated boolean
) returns text
language sql stable parallel safe as $$
  select case when undated
    then 'u1:' || encode(sha256(convert_to(action_text, 'UTF8')), 'hex')
    else 'a1:' || encode(sha256(convert_to(
      to_char(occurred_at at time zone 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US')
        || E'\n' || action_text, 'UTF8')), 'hex')
  end
$$;

-- Whether a stored row of this exact event (bill, moment, text) holds the
-- valid a1 fingerprint of that moment and text. Sync writes one only for an
-- action its parser dated, and cleanup for the dated rows it keeps, so cleanup
-- never reads that event as a Maryland snapshot.
-- Copy, build and verify call it before the swap, while bills.bill_actions is
-- still the old table.
create or replace function bill_action_cleanup.dated_by_source(
  bill_id uuid, occurred_at timestamptz, action_text text
) returns boolean
language sql stable parallel safe as $$
  select exists (
    select from bills.bill_actions d
     where d.bill_id = $1 and d.occurred_at = $2 and d.action_text = $3
       and d.fingerprint = bill_action_cleanup.action_fingerprint($2, $3, false))
$$;

create or replace function bill_action_cleanup.action_batch(first_page bigint, next_page bigint)
returns table (
  id uuid, bill_id uuid, occurred_at timestamptz, chamber bills.chamber,
  action_text text, normalized_status bills.normalized_status, source_url text,
  ingested_at timestamptz, place tid, undated boolean
)
language sql stable parallel safe as $$
  select a.id, a.bill_id, a.occurred_at, a.chamber, a.action_text,
         a.normalized_status, a.source_url, a.ingested_at, a.ctid,
         -- An undated row that shares its exact event with another identity
         -- takes the dated one, so the replacement holds one row per event.
         (a.fingerprint like 'u1:%'
            and a.fingerprint = bill_action_cleanup.action_fingerprint(null, a.action_text, true)
            and not exists (
              select from bills.bill_actions d
               where d.bill_id = a.bill_id and d.occurred_at = a.occurred_at
                 and d.action_text = a.action_text and d.fingerprint <> a.fingerprint))
         -- Build fills snapshot_times after the copy, so the copy stores
         -- Maryland snapshots at their exact times and verify reads them as undated.
         -- An event stored under its valid a1 fingerprint keeps its time.
         or (exists (select from bill_action_cleanup.snapshot_times t where t.occurred_at = a.occurred_at)
             and exists (select from bills.bills b where b.id = a.bill_id and b.jurisdiction = 'us-md')
             and not bill_action_cleanup.dated_by_source(a.bill_id, a.occurred_at, a.action_text))
    from bills.bill_actions a
   where a.ctid >= format('(%s,0)', first_page)::tid
     and a.ctid < format('(%s,0)', next_page)::tid
$$;

create or replace function bill_action_cleanup.refuse_write() returns trigger
language plpgsql as $$
begin
  raise exception 'bills.bill_actions is frozen for the cleanup in supabase/manual/bill_action_cleanup.sql';
end
$$;

-- Each step takes its locks and then reads rows that other sessions may have
-- just written. At repeatable read or serializable, every statement sees the
-- snapshot the transaction took at its first statement, before the locks, so
-- a step could miss a write committed while it waited (swap-back would then
-- drop a post-swap insert). So every step that changes anything runs only at
-- read committed, where each statement takes a fresh snapshot after the locks.
-- status and problems only read, and run at any level. The trigger below runs
-- at its writer's level. At any level, PostgreSQL refuses the second of two
-- open inserts that claim one retired row.
create or replace function bill_action_cleanup.require_read_committed() returns void
language plpgsql as $$
begin
  if current_setting('transaction_isolation') <> 'read committed' then
    raise exception 'run this step at read committed isolation, not %',
      current_setting('transaction_isolation');
  end if;
end
$$;

-- Record the first operation on each changed ID in the same transaction as the
-- write. The trigger owner can reach the journal when the API role cannot.
create or replace function bill_action_cleanup.record_post_swap_write() returns trigger
language plpgsql security definer set search_path = pg_catalog as $$
declare
  replay_event_id uuid;
  same_action boolean;
  same_action_text boolean;
begin
  if tg_op = 'INSERT' then
    -- Reserve the retired IDs and fingerprints for journal replay.
    if exists (select from bill_action_cleanup_old.bill_actions where id = new.id) then
      raise unique_violation using message = 'action ID or fingerprint is reserved for swap-back';
    end if;
    -- A retired row with this fingerprint keeps it. When that row records the
    -- same action (a u1 row by its text, any other by its time and text),
    -- swap-back writes this insert's metadata onto it instead.
    select o.id, o.action_text = new.action_text
                 and (o.fingerprint like 'u1:%' or o.occurred_at = new.occurred_at)
      into replay_event_id, same_action
      from bill_action_cleanup_old.bill_actions o
     where o.bill_id = new.bill_id and o.fingerprint = new.fingerprint
     limit 1;
    if same_action is false then
      raise unique_violation using message = 'action ID or fingerprint is reserved for swap-back';
    end if;
    if replay_event_id is null
       and to_regclass('bill_action_cleanup_old.bill_actions_event_key') is not null then
      select o.id, o.action_text = new.action_text into replay_event_id, same_action_text
        from bill_action_cleanup_old.bill_actions o
       where o.bill_id = new.bill_id and o.occurred_at = new.occurred_at
         and md5(o.action_text) = md5(new.action_text);
      if same_action_text is false then
        raise unique_violation using message = 'action text hash conflicts with a retired event';
      end if;
    end if;
    -- Swap-back writes a live row's changes onto the retired row at its exact
    -- event when the retired table has the event key and such a row exists, and
    -- otherwise onto the retired row with its ID. So this insert can't take a
    -- retired row that another insert claimed, that a live row with its ID
    -- writes onto, or, with the retired event key, whose exact event another
    -- live row holds. That last check counts an inserted row too, which
    -- swap-back never writes onto that retired row, so it can refuse more than
    -- it must. Unless a retired row holds an a1 or u1 fingerprint of another
    -- time or text, sync never sends an insert these checks refuse. A stored row
    -- with an undated action's text counts as present, so sync's u1 inserts
    -- map onto no retired row. A dated insert maps onto one only at an event no
    -- live row holds, and no other write can claim that row: a second insert at
    -- the event hits the live event key, and a valid fingerprint's own row is
    -- live. The unique index on the journal refuses the later of two inserts
    -- whose open transactions claim one retired row at once.
    if replay_event_id is not null and (
         exists (select from bill_action_cleanup.post_swap_writes w
                  where w.retired_event_id = replay_event_id)
         or exists (
           select from bills.bill_actions a
            where a.id = replay_event_id
              and (to_regclass('bill_action_cleanup_old.bill_actions_event_key') is null
                   or not exists (select from bill_action_cleanup_old.bill_actions e
                                   where e.bill_id = a.bill_id and e.occurred_at = a.occurred_at
                                     and e.action_text = a.action_text)))
         or (to_regclass('bill_action_cleanup_old.bill_actions_event_key') is not null
             and exists (select from bills.bill_actions a
                           join bill_action_cleanup_old.bill_actions o on o.id = replay_event_id
                          where a.id <> new.id and a.bill_id = o.bill_id
                            and a.occurred_at = o.occurred_at and a.action_text = o.action_text))) then
      raise unique_violation using message = 'swap-back could not keep this action apart from a retired row another live row already claims';
    end if;
  end if;
  if tg_op = 'UPDATE' and
     (new.id, new.bill_id, new.occurred_at, new.action_text, new.fingerprint, new.ingested_at)
       is distinct from
     (old.id, old.bill_id, old.occurred_at, old.action_text, old.fingerprint, old.ingested_at) then
    raise exception 'action identity and first-seen timestamps are frozen until finish';
  end if;
  insert into bill_action_cleanup.post_swap_writes (id, inserted, retired_event_id)
    values (new.id, tg_op = 'INSERT', replay_event_id)
    on conflict (id) do nothing;
  return null;
end
$$;

revoke all on function bill_action_cleanup.record_post_swap_write() from public;

-- Where the steps stand.
create or replace function bill_action_cleanup.status() returns jsonb
language sql stable as $$
  select jsonb_build_object(
    'prepared', exists (select from bill_action_cleanup.state),
    'heap_pages', (select heap_pages from bill_action_cleanup.state),
    'copied_through', (select coalesce(max(next_page), 0) from bill_action_cleanup.copied),
    'rows_read', (select coalesce(sum(rows_read), 0) from bill_action_cleanup.copied),
    -- The rows the copy added less those build folded into an undated row.
    'rows_kept', (select coalesce(sum(rows_added), 0) from bill_action_cleanup.copied)
                 - (select coalesce(sum(rows_removed), 0) from bill_action_cleanup.snapshot_times),
    'rows_changed', (select coalesce(sum(rows_changed), 0) from bill_action_cleanup.copied),
    'undated_rows', (select coalesce(sum(undated_rows), 0) from bill_action_cleanup.copied),
    'undated_on_whole_seconds', (select coalesce(sum(undated_on_whole_seconds), 0) from bill_action_cleanup.copied),
    'snapshot_times', (select count(*) from bill_action_cleanup.snapshot_times),
    'snapshot_times_done', (select count(rows_changed) from bill_action_cleanup.snapshot_times),
    'snapshot_rows_removed', (select coalesce(sum(rows_removed), 0) from bill_action_cleanup.snapshot_times),
    'built', (select built_at is not null from bill_action_cleanup.state),
    'verified_through', (select coalesce(max(next_page), 0) from bill_action_cleanup.verified),
    'rows_verified', (select coalesce(sum(rows_read), 0) from bill_action_cleanup.verified),
    'rows_missing', (select coalesce(sum(rows_missing), 0) from bill_action_cleanup.verified),
    'swapped', (select swapped_at is not null from bill_action_cleanup.state),
    'rolled_back', (select rolled_back_at is not null from bill_action_cleanup.state)
  )
$$;

create or replace function bill_action_cleanup.prepare() returns jsonb
language plpgsql as $$
declare
  acl record;
  policy record;
begin
  perform bill_action_cleanup.require_read_committed();
  perform set_config('lock_timeout', '5s', true);
  if exists (select from bill_action_cleanup.state) then
    raise exception 'prepare already ran';
  end if;
  execute 'create trigger bill_actions_frozen before insert or update or delete on bills.bill_actions
           for each statement execute function bill_action_cleanup.refuse_write()';
  execute 'create trigger bill_actions_frozen_truncate before truncate on bills.bill_actions
           for each statement execute function bill_action_cleanup.refuse_write()';
  alter table bills.bill_actions drop constraint if exists bill_actions_bill_id_fingerprint_key;
  delete from bill_action_cleanup.maryland_times;
  delete from bill_action_cleanup.snapshot_times;

  create table bill_action_cleanup.bill_actions (
    like bills.bill_actions
      including defaults including constraints including storage including comments
  );
  alter table bill_action_cleanup.bill_actions
    add constraint bill_actions_bill_id_fingerprint_key unique (bill_id, fingerprint);

  for acl in
    select r.rolname, a.privilege_type
      from pg_class c
      cross join lateral aclexplode(c.relacl) a
      join pg_roles r on r.oid = a.grantee
     where c.oid = 'bills.bill_actions'::regclass and a.grantee <> c.relowner
  loop
    execute format('grant %s on bill_action_cleanup.bill_actions to %I', acl.privilege_type, acl.rolname);
  end loop;

  for policy in
    select * from pg_policies where schemaname = 'bills' and tablename = 'bill_actions'
  loop
    execute format(
      'create policy %I on bill_action_cleanup.bill_actions as %s for %s to %s using (%s)',
      policy.policyname, policy.permissive, policy.cmd,
      (select string_agg(quote_ident(role_name), ', ') from unnest(policy.roles) as role_name),
      policy.qual
    );
  end loop;
  if (select relrowsecurity from pg_class where oid = 'bills.bill_actions'::regclass) then
    alter table bill_action_cleanup.bill_actions enable row level security;
  end if;

  insert into bill_action_cleanup.state (heap_pages, rules)
    values (pg_relation_size('bills.bill_actions') / current_setting('block_size')::bigint,
            bill_action_cleanup.rules());
  return bill_action_cleanup.status();
end
$$;

-- One batch of the copy. The joins probe the unique index row by row. Hash and
-- merge joins would read the whole new table for each batch, and Postgres can't
-- tell how small a batch is from its statistics.
create or replace function bill_action_cleanup.copy_batch(first_page bigint, next_page bigint)
returns jsonb
language plpgsql
set work_mem = '32MB'
set enable_hashjoin = off
set enable_mergejoin = off
set enable_seqscan = off
set enable_bitmapscan = off
as $$
begin
  perform bill_action_cleanup.require_read_committed();
  if not exists (select from bill_action_cleanup.state) then
    raise exception 'run prepare first';
  end if;
  if (select built_at from bill_action_cleanup.state) is not null then
    raise exception 'build already ran, so the copy is finished';
  end if;
  if next_page <= first_page
     or first_page <> (select coalesce(max(c.next_page), 0) from bill_action_cleanup.copied c) then
    raise exception 'copy_batch(%, %) is out of order', first_page, next_page;
  end if;

  with raw as materialized (
    select * from bill_action_cleanup.action_batch(first_page, next_page)
  ), maryland_events as materialized (
    -- A lookup per row: a join could read the whole batch once per Maryland bill.
    select distinct r.occurred_at, r.bill_id, r.action_text
      from raw r
     where r.occurred_at <> date_trunc('minute', r.occurred_at)
       and (select b.jurisdiction from bills.bills b where b.id = r.bill_id) = 'us-md'
  ), maryland as (
    -- dated_by_source reads every stored copy of an event. So it runs once per
    -- Maryland event here: called on raw, it would run for every copy, other
    -- states' included, and the work would grow with the square of the copies.
    insert into bill_action_cleanup.maryland_times (occurred_at, bill_id)
    select distinct e.occurred_at, e.bill_id
      from maryland_events e
     where not bill_action_cleanup.dated_by_source(e.bill_id, e.occurred_at, e.action_text)
    on conflict do nothing
  ), identified as (
    select r.*, bill_action_cleanup.action_fingerprint(r.occurred_at, r.action_text, r.undated) as fingerprint
      from raw r
  ), actions as materialized (
    -- One row per action in this batch: the copy with the latest ingest, with the
    -- earliest dates among the batch's copies.
    select distinct on (i.bill_id, i.fingerprint)
           i.id, i.bill_id, i.chamber, i.action_text, i.normalized_status, i.source_url, i.fingerprint,
           min(i.occurred_at) over same_action as first_occurred,
           min(i.ingested_at) over same_action as first_ingested
      from identified i
    window same_action as (partition by i.bill_id, i.fingerprint)
     order by i.bill_id, i.fingerprint, i.ingested_at desc, i.place desc
  ), matched as materialized (
    select a.*, s.ctid as stored_place, s.occurred_at as stored_occurred, s.ingested_at as stored_ingested,
           s.chamber as stored_chamber, s.normalized_status as stored_status, s.source_url as stored_url
      from actions a
      left join bill_action_cleanup.bill_actions s
        on s.bill_id = a.bill_id and s.fingerprint = a.fingerprint
  ), added as (
    insert into bill_action_cleanup.bill_actions
      (id, bill_id, occurred_at, chamber, action_text, normalized_status, source_url, fingerprint, ingested_at)
    select m.id, m.bill_id, m.first_occurred, m.chamber, m.action_text, m.normalized_status,
           m.source_url, m.fingerprint, m.first_ingested
      from matched m
     where m.stored_place is null
    returning 1
  ), changed as (
    update bill_action_cleanup.bill_actions s
       set chamber = m.chamber,
           normalized_status = m.normalized_status,
           source_url = m.source_url,
           occurred_at = least(m.stored_occurred, m.first_occurred),
           ingested_at = least(m.stored_ingested, m.first_ingested)
      from matched m
     where m.stored_place is not null
       and (m.chamber is distinct from m.stored_chamber
            or m.normalized_status is distinct from m.stored_status
            or m.source_url is distinct from m.stored_url
            or m.first_occurred < m.stored_occurred
            or m.first_ingested < m.stored_ingested)
       and s.ctid = m.stored_place
    returning 1
  )
  insert into bill_action_cleanup.copied
    (first_page, next_page, rows_read, actions_read, rows_added, rows_changed, undated_rows, undated_on_whole_seconds)
  select copy_batch.first_page, copy_batch.next_page,
         (select count(*) from raw),
         (select count(*) from actions),
         (select count(*) from added),
         (select count(*) from changed),
         (select count(*) from raw r where r.undated),
         (select count(*) from raw r where r.undated and r.occurred_at = date_trunc('second', r.occurred_at));

  return bill_action_cleanup.status();
end
$$;

-- Collapses the Maryland snapshots at one snapshot time. Build runs the times
-- latest first. A row whose action already has an undated row folds into it:
-- the undated row takes the earlier dates and keeps its own metadata, usually
-- a later snapshot's. Any other row at the time becomes that undated row. An event stored
-- under its valid a1 fingerprint (dated_by_source) stays as it is.
create or replace function bill_action_cleanup.collapse_snapshot(snapshot_time timestamptz)
returns void
language plpgsql
set enable_hashjoin = off
set enable_mergejoin = off
set enable_seqscan = off
set enable_bitmapscan = off
as $$
declare
  removed bigint;
  changed bigint;
begin
  perform bill_action_cleanup.require_read_committed();
  with folded as (
    delete from bill_action_cleanup.bill_actions n
     using bill_action_cleanup.maryland_times m
     where m.occurred_at = snapshot_time and n.bill_id = m.bill_id and n.occurred_at = snapshot_time
       and n.fingerprint not like 'u1:%'
       and not bill_action_cleanup.dated_by_source(n.bill_id, n.occurred_at, n.action_text)
       and exists (select from bill_action_cleanup.bill_actions u
                    where u.bill_id = n.bill_id
                      and u.fingerprint = bill_action_cleanup.action_fingerprint(null, n.action_text, true))
    returning n.bill_id, n.action_text, n.occurred_at, n.ingested_at
  ), absorbed as (
    update bill_action_cleanup.bill_actions u
       set occurred_at = least(u.occurred_at, f.occurred_at),
           ingested_at = least(u.ingested_at, f.ingested_at)
      from folded f
     where u.bill_id = f.bill_id
       and u.fingerprint = bill_action_cleanup.action_fingerprint(null, f.action_text, true)
    returning 1
  )
  -- Count the deleted rows themselves, not the undated rows that absorbed them.
  select count(*) into removed from folded;

  update bill_action_cleanup.bill_actions n
     set fingerprint = bill_action_cleanup.action_fingerprint(null, n.action_text, true)
    from bill_action_cleanup.maryland_times m
   where m.occurred_at = snapshot_time and n.bill_id = m.bill_id and n.occurred_at = snapshot_time
     and n.fingerprint not like 'u1:%'
     and not bill_action_cleanup.dated_by_source(n.bill_id, n.occurred_at, n.action_text);
  get diagnostics changed = row_count;

  update bill_action_cleanup.snapshot_times
     set rows_changed = changed, rows_removed = removed
   where occurred_at = snapshot_time;
end
$$;

-- Adds one missing piece to the new table per call. The driver calls it until
-- it returns null, and a rerun skips pieces already in place.
create or replace function bill_action_cleanup.build_next() returns text
language plpgsql as $$
declare
  through bigint;
  pages bigint;
  snapshot_time timestamptz;
begin
  perform bill_action_cleanup.require_read_committed();
  lock table bill_action_cleanup.state in exclusive mode;
  select heap_pages into pages from bill_action_cleanup.state;
  select coalesce(max(next_page), 0) into through from bill_action_cleanup.copied;
  if pages is null or through < pages then
    raise exception 'the copy reached page % of %', through, pages;
  end if;
  if (select built_at from bill_action_cleanup.state) is not null then
    return null;
  end if;

  if not exists (select from pg_constraint
                  where conrelid = 'bill_action_cleanup.bill_actions'::regclass
                    and conname = 'bill_actions_pkey') then
    alter table bill_action_cleanup.bill_actions add constraint bill_actions_pkey primary key (id);
    return 'bill_actions_pkey';
  end if;
  if to_regclass('bill_action_cleanup.idx_actions_bill_occurred') is null then
    create index idx_actions_bill_occurred on bill_action_cleanup.bill_actions (bill_id, occurred_at desc);
    return 'idx_actions_bill_occurred';
  end if;
  if (select snapshots_found_at from bill_action_cleanup.state) is null then
    insert into bill_action_cleanup.snapshot_times (occurred_at, bills)
    select m.occurred_at, count(*) from bill_action_cleanup.maryland_times m
     group by m.occurred_at having count(*) >= 3;
    update bill_action_cleanup.state set snapshots_found_at = now();
    return 'snapshot_times';
  end if;
  select t.occurred_at into snapshot_time from bill_action_cleanup.snapshot_times t
   where t.rows_changed is null order by t.occurred_at desc limit 1;
  if snapshot_time is not null then
    perform bill_action_cleanup.collapse_snapshot(snapshot_time);
    return 'snapshot ' || snapshot_time;
  end if;
  if to_regclass('bill_action_cleanup.bill_actions_event_key') is null then
    create unique index bill_actions_event_key on bill_action_cleanup.bill_actions
      (bill_id, occurred_at, md5(action_text));
    return 'bill_actions_event_key';
  end if;
  if not exists (select from pg_constraint
                  where conrelid = 'bill_action_cleanup.bill_actions'::regclass
                    and conname = 'bill_actions_bill_id_fkey') then
    alter table bill_action_cleanup.bill_actions
      add constraint bill_actions_bill_id_fkey foreign key (bill_id) references bills.bills (id) on delete cascade;
    return 'bill_actions_bill_id_fkey';
  end if;
  analyze bill_action_cleanup.bill_actions;
  update bill_action_cleanup.state set built_at = now();
  return 'statistics';
end
$$;

-- One batch of the check. An undated source, including a Maryland row at a
-- snapshot time, needs an undated target with the same text and an earlier or
-- equal date. A dated source needs a dated target at the exact same instant.
create or replace function bill_action_cleanup.verify_batch(first_page bigint, next_page bigint)
returns jsonb
language plpgsql
set work_mem = '32MB'
set enable_hashjoin = off
set enable_mergejoin = off
set enable_seqscan = off
set enable_bitmapscan = off
as $$
begin
  perform bill_action_cleanup.require_read_committed();
  if (select built_at from bill_action_cleanup.state) is null then
    raise exception 'run build first';
  end if;
  if next_page <= first_page
     or first_page <> (select coalesce(max(v.next_page), 0) from bill_action_cleanup.verified v) then
    raise exception 'verify_batch(%, %) is out of order', first_page, next_page;
  end if;

  with raw as materialized (
    select a.bill_id, a.occurred_at, a.action_text, a.undated
      from bill_action_cleanup.action_batch(first_page, next_page) a
  )
  insert into bill_action_cleanup.verified (first_page, next_page, rows_read, rows_missing)
  select verify_batch.first_page, verify_batch.next_page, count(*),
         count(*) filter (where not case
           when r.undated then exists (
             select from bill_action_cleanup.bill_actions s
              where s.bill_id = r.bill_id and s.occurred_at <= r.occurred_at
                and s.fingerprint = bill_action_cleanup.action_fingerprint(null, r.action_text, true)
                and s.action_text = r.action_text)
           else exists (
             select from bill_action_cleanup.bill_actions s
              where s.bill_id = r.bill_id and s.occurred_at = r.occurred_at
                and s.fingerprint = bill_action_cleanup.action_fingerprint(r.occurred_at, r.action_text, false)
                and md5(s.action_text) = md5(r.action_text) and s.action_text = r.action_text)
         end)
    from raw r;

  return bill_action_cleanup.status();
end
$$;

-- Everything that stands between the new table and the swap. Empty means go.
create or replace function bill_action_cleanup.problems() returns text[]
language plpgsql stable set search_path = pg_catalog as $$
declare
  found text[] := '{}';
  pages bigint;
  extra text;
  old_table constant oid := 'bills.bill_actions'::regclass;
  new_table constant oid := to_regclass('bill_action_cleanup.bill_actions');
begin
  if new_table is null then
    return array['the new table does not exist'];
  end if;
  select heap_pages into pages from bill_action_cleanup.state;
  if (select built_at from bill_action_cleanup.state) is null then
    found := found || 'build has not run'::text;
  elsif exists (select from bill_action_cleanup.snapshot_times where rows_changed is null) then
    found := found || 'build left Maryland snapshot times uncollapsed'::text;
  end if;
  if (select rolled_back_at from bill_action_cleanup.state) is not null then
    found := found || 'swap-back already ran; run abort before preparing again'::text;
  end if;
  if not exists (select from pg_trigger
                  where tgrelid = old_table and tgname = 'bill_actions_frozen' and tgenabled <> 'D')
     or not exists (select from pg_trigger
                     where tgrelid = old_table and tgname = 'bill_actions_frozen_truncate' and tgenabled <> 'D') then
    found := found || 'the old table no longer refuses writes, so it may hold rows the copy never read'::text;
  end if;
  if pg_relation_size(old_table) / current_setting('block_size')::bigint <> pages then
    found := found || 'the old table changed size since prepare, so it may hold rows the copy never read'::text;
  end if;
  if (select coalesce(max(next_page), 0) from bill_action_cleanup.copied) < pages then
    found := found || 'the copy has not reached the last page'::text;
  end if;
  if (select coalesce(max(next_page), 0) from bill_action_cleanup.verified) < pages then
    found := found || 'verify has not reached the last page'::text;
  end if;
  if (select coalesce(sum(rows_missing), 0) from bill_action_cleanup.verified) > 0 then
    found := found || format('verify found %s rows with no action in the new table',
                             (select sum(rows_missing) from bill_action_cleanup.verified));
  end if;
  if (select coalesce(sum(rows_read), 0) from bill_action_cleanup.copied)
     <> (select coalesce(sum(rows_read), 0) from bill_action_cleanup.verified) then
    found := found || 'the copy and verify read different numbers of rows'::text;
  end if;
  if (select coalesce(sum(rows_added), 0) from bill_action_cleanup.copied)
     - (select coalesce(sum(rows_removed), 0) from bill_action_cleanup.snapshot_times)
     <> (select count(*) from bill_action_cleanup.bill_actions) then
    found := found || 'the new table holds a different number of rows from the ones the copy added and build kept'::text;
  end if;
  if exists (select from bill_action_cleanup.bill_actions
              where fingerprint !~ '^(a1|u1):[0-9a-f]{64}$') then
    found := found || 'the new table holds a fingerprint outside the current schemes'::text;
  end if;

  -- Moving the table leaves anything that depends on it pointing at the old one.
  select string_agg(distinct r.ev_class::regclass::text, ', ') into extra
    from pg_depend d
    join pg_rewrite r on r.oid = d.objid
   where d.refobjid = old_table and d.refclassid = 'pg_class'::regclass
     and d.classid = 'pg_rewrite'::regclass and r.ev_class <> old_table;
  if extra is not null then
    found := found || format('views depend on the old table: %s', extra);
  end if;
  select string_agg(c.conrelid::regclass::text, ', ') into extra
    from pg_constraint c where c.confrelid = old_table;
  if extra is not null then
    found := found || format('foreign keys reference the old table: %s', extra);
  end if;

  -- The columns: same names, order, types, nullability and defaults.
  select string_agg(x, '; ') into extra from (
    select coalesce(o.c, n.c) as x from (
      select a.attnum, a.attname || ' ' || format_type(a.atttypid, a.atttypmod)
               || case when a.attnotnull then ' not null' else '' end
               || coalesce(' default ' || pg_get_expr(d.adbin, d.adrelid), '') as c
        from pg_attribute a left join pg_attrdef d on d.adrelid = a.attrelid and d.adnum = a.attnum
       where a.attrelid = old_table and a.attnum > 0 and not a.attisdropped
    ) o full join (
      select a.attnum, a.attname || ' ' || format_type(a.atttypid, a.atttypmod)
               || case when a.attnotnull then ' not null' else '' end
               || coalesce(' default ' || pg_get_expr(d.adbin, d.adrelid), '') as c
        from pg_attribute a left join pg_attrdef d on d.adrelid = a.attrelid and d.adnum = a.attnum
       where a.attrelid = new_table and a.attnum > 0 and not a.attisdropped
    ) n using (attnum)
    where o.c is distinct from n.c
  ) differing;
  if extra is not null then
    found := found || format('columns differ: %s', extra);
  end if;

  -- The constraints: the new table holds every one of the old table's, plus the
  -- unique key prepare dropped from the old table, and nothing else.
  select string_agg(conname, ', ') into extra from (
    (select c.conname, pg_get_constraintdef(c.oid) from pg_constraint c where c.conrelid = old_table)
    except
    (select c.conname, pg_get_constraintdef(c.oid) from pg_constraint c where c.conrelid = new_table)
  ) missing;
  if extra is not null then
    found := found || format('constraints missing from the new table: %s', extra);
  end if;
  select string_agg(conname, ', ') into extra from (
    (select c.conname from pg_constraint c where c.conrelid = new_table)
    except
    (select c.conname from pg_constraint c where c.conrelid = old_table)
    except
    (select 'bill_actions_bill_id_fingerprint_key'::name)
  ) surplus;
  if extra is not null then
    found := found || format('constraints only on the new table: %s', extra);
  end if;

  -- The indexes, the same way, plus the event key.
  select string_agg(def, ', ') into extra from (
    (select replace(pg_get_indexdef(i.indexrelid), ' ON bills.bill_actions ', ' ON t ') as def
       from pg_index i where i.indrelid = old_table)
    except
    (select replace(pg_get_indexdef(i.indexrelid), ' ON bill_action_cleanup.bill_actions ', ' ON t ')
       from pg_index i where i.indrelid = new_table)
  ) missing;
  if extra is not null then
    found := found || format('indexes missing from the new table: %s', extra);
  end if;
  select string_agg(relname, ', ') into extra from (
    (select c.relname from pg_index i join pg_class c on c.oid = i.indexrelid where i.indrelid = new_table)
    except
    (select c.relname from pg_index i join pg_class c on c.oid = i.indexrelid where i.indrelid = old_table)
    except
    (select unnest(array['bill_actions_bill_id_fingerprint_key', 'bill_actions_event_key']::name[]))
  ) surplus;
  if extra is not null then
    found := found || format('indexes only on the new table: %s', extra);
  end if;

  -- The fingerprint key was dropped, and the old table may lack the event key.
  -- Both replacement keys must enforce immediate uniqueness.
  select string_agg(required.index_name, ', ') into extra
    from (values
      ('bill_actions_bill_id_fingerprint_key', 'bill_id, fingerprint', 'UNIQUE (bill_id, fingerprint)'),
      ('bill_actions_event_key', 'bill_id, occurred_at, md5(action_text)', null)
    ) as required(index_name, index_columns, constraint_def)
   where not exists (
    select from pg_index i join pg_class c on c.oid = i.indexrelid
     where i.indrelid = new_table and c.relname = required.index_name
       and i.indisunique and i.indisvalid and i.indisready and i.indislive and i.indimmediate
       and pg_get_indexdef(i.indexrelid) = format(
         'CREATE UNIQUE INDEX %I ON bill_action_cleanup.bill_actions USING btree (%s)',
         required.index_name, required.index_columns)
       and (required.constraint_def is null or exists (
         select from pg_constraint c
          where c.conindid = i.indexrelid and c.conrelid = new_table
            and c.conname = required.index_name and c.contype = 'u'
            and c.convalidated and not c.condeferrable
            and pg_get_constraintdef(c.oid) = required.constraint_def))
  );
  if extra is not null then
    found := found || format('missing or invalid keys on the new table: %s', extra);
  end if;

  -- Who can read it, and through what.
  if (select (relrowsecurity, relforcerowsecurity, coalesce(reloptions, '{}')) from pg_class where oid = old_table)
     is distinct from
     (select (relrowsecurity, relforcerowsecurity, coalesce(reloptions, '{}')) from pg_class where oid = new_table) then
    found := found || 'row-level security or storage options differ'::text;
  end if;
  if (select array_agg(item::text order by item::text) from pg_class c, unnest(c.relacl) item where c.oid = old_table)
     is distinct from
     (select array_agg(item::text order by item::text) from pg_class c, unnest(c.relacl) item where c.oid = new_table) then
    found := found || 'grants differ'::text;
  end if;
  if (select array_agg((policyname, permissive, roles, cmd, qual, with_check)::text order by policyname)
        from pg_policies where schemaname = 'bills' and tablename = 'bill_actions')
     is distinct from
     (select array_agg((policyname, permissive, roles, cmd, qual, with_check)::text order by policyname)
        from pg_policies where schemaname = 'bill_action_cleanup' and tablename = 'bill_actions') then
    found := found || 'policies differ'::text;
  end if;
  return found;
end
$$;

create or replace function bill_action_cleanup.swap() returns jsonb
language plpgsql as $$
declare
  found text[];
begin
  perform bill_action_cleanup.require_read_committed();
  perform set_config('lock_timeout', '2s', true);
  lock table bill_action_cleanup.state in exclusive mode;
  if (select swapped_at from bill_action_cleanup.state) is not null then
    raise exception 'swap already ran';
  end if;
  if to_regclass('bill_action_cleanup.bill_actions') is null then
    raise exception 'not swapping: the new table does not exist';
  end if;
  -- Block writes and index or constraint changes during the gate. Plain reads
  -- can continue until the schema moves take their access-exclusive locks.
  lock table bills.bill_actions, bill_action_cleanup.bill_actions in share row exclusive mode;
  found := bill_action_cleanup.problems();
  if cardinality(found) > 0 then
    raise exception 'not swapping: %', array_to_string(found, '; ');
  end if;
  alter table bills.bill_actions set schema bill_action_cleanup_old;
  alter table bill_action_cleanup.bill_actions set schema bills;
  create trigger bill_actions_record_post_swap_write after insert or update on bills.bill_actions
    for each row execute function bill_action_cleanup.record_post_swap_write();
  create trigger bill_actions_freeze_destructive before delete or truncate on bills.bill_actions
    for each statement execute function bill_action_cleanup.refuse_write();
  update bill_action_cleanup.state set swapped_at = now();
  notify pgrst, 'reload schema';
  return bill_action_cleanup.status();
end
$$;

create or replace function bill_action_cleanup.swap_back() returns jsonb
language plpgsql as $$
begin
  perform bill_action_cleanup.require_read_committed();
  perform set_config('lock_timeout', '2s', true);
  lock table bill_action_cleanup.state in exclusive mode;
  -- A retry after a reply was lost finds the work done and reports it, so the
  -- driver prints the rebuild statements again.
  if exists (select from bill_action_cleanup.state
              where swapped_at is null and rolled_back_at is not null) then
    return bill_action_cleanup.status();
  end if;
  if (select swapped_at from bill_action_cleanup.state) is null then
    raise exception 'swap has not run';
  end if;
  if to_regclass('bill_action_cleanup_old.bill_actions') is null then
    raise exception 'finish already dropped the old table';
  end if;
  lock table bills.bill_actions, bill_action_cleanup_old.bill_actions in share row exclusive mode;
  if (select count(*) from pg_trigger
       where tgrelid = 'bills.bill_actions'::regclass
         and tgname in ('bill_actions_record_post_swap_write', 'bill_actions_freeze_destructive')
         and tgenabled in ('O', 'A')) <> 2 then
    raise exception 'cannot swap back without the post-swap write journal and its guards';
  end if;
  -- The locks exclude refreshes while we restore the journal. Existing rows keep
  -- their legacy fingerprints and timestamps when their metadata is reconciled.
  -- Without the old event key, one event can have several old copies, so a live
  -- row's changes go to the copy whose ID it kept: the same bill and text, but
  -- for a folded snapshot perhaps a later time than the live row shows. If the
  -- change was to a dated action, its next sync writes it to the copy at its time.
  -- Check journals written before the reservation trigger was installed.
  if exists (
    select from bill_action_cleanup.post_swap_writes w join bills.bill_actions a using (id)
     where w.inserted and w.retired_event_id is null and exists (
       select from bill_action_cleanup_old.bill_actions o
        where o.bill_id = a.bill_id and o.fingerprint = a.fingerprint)
  ) then
    raise exception 'post-swap writes conflict with the original fingerprint key';
  end if;
  if to_regclass('bill_action_cleanup_old.bill_actions_event_key') is not null then
    -- A retained snapshot can carry the ID of a later copy while its time
    -- comes from the first copy. Replay both writes at their exact events.
    update bill_action_cleanup.post_swap_writes w
       set retired_event_id = o.id
      from bills.bill_actions a
      join bill_action_cleanup_old.bill_actions o
        on o.bill_id = a.bill_id and o.occurred_at = a.occurred_at
       and md5(o.action_text) = md5(a.action_text) and o.action_text = a.action_text
     where not w.inserted and w.id = a.id;
  end if;
  alter table bill_action_cleanup_old.bill_actions disable trigger bill_actions_frozen;
  insert into bill_action_cleanup_old.bill_actions
    (id, bill_id, occurred_at, chamber, action_text, normalized_status, source_url, fingerprint, ingested_at)
  select a.id, a.bill_id, a.occurred_at, a.chamber, a.action_text, a.normalized_status,
         a.source_url, a.fingerprint, a.ingested_at
    from bill_action_cleanup.post_swap_writes w join bills.bill_actions a using (id)
   where w.inserted and w.retired_event_id is null;
  update bill_action_cleanup_old.bill_actions o
     set chamber = a.chamber, normalized_status = a.normalized_status, source_url = a.source_url
    from bill_action_cleanup.post_swap_writes w join bills.bill_actions a using (id)
   where (not w.inserted or w.retired_event_id is not null)
     and o.id = coalesce(w.retired_event_id, w.id);
  alter table bill_action_cleanup_old.bill_actions enable trigger bill_actions_frozen;
  drop trigger bill_actions_record_post_swap_write on bills.bill_actions;
  drop trigger bill_actions_freeze_destructive on bills.bill_actions;
  create trigger bill_actions_frozen_after_swap_back
    before insert or update or delete or truncate on bills.bill_actions
    for each statement execute function bill_action_cleanup.refuse_write();
  alter table bills.bill_actions set schema bill_action_cleanup;
  alter table bill_action_cleanup_old.bill_actions set schema bills;
  update bill_action_cleanup.state set swapped_at = null, rolled_back_at = now();
  notify pgrst, 'reload schema';
  return bill_action_cleanup.status();
end
$$;

-- Drops the replacement and lifts the write block. After swap_back, first
-- rebuild the original fingerprint key while both tables are still protected.
create or replace function bill_action_cleanup.abort() returns jsonb
language plpgsql as $$
declare
  fingerprint_key_valid boolean;
begin
  perform bill_action_cleanup.require_read_committed();
  perform set_config('lock_timeout', '5s', true);
  lock table bill_action_cleanup.state in exclusive mode;
  if (select swapped_at from bill_action_cleanup.state) is not null then
    raise exception 'swap already ran: use swap-back';
  end if;
  lock table bills.bill_actions in share row exclusive mode;
  select exists (
    select from pg_constraint c join pg_index i on i.indexrelid = c.conindid
     where c.conrelid = 'bills.bill_actions'::regclass
       and c.conname = 'bill_actions_bill_id_fingerprint_key' and c.contype = 'u'
       and c.convalidated and not c.condeferrable
       and i.indisunique and i.indisvalid and i.indisready and i.indislive and i.indimmediate
       and pg_get_constraintdef(c.oid) = 'UNIQUE (bill_id, fingerprint)'
  ) into fingerprint_key_valid;
  if not fingerprint_key_valid
     and exists (select from bill_action_cleanup.state where rolled_back_at is not null) then
    raise exception 'rebuild the original fingerprint key before abort';
  end if;
  drop table if exists bill_action_cleanup.bill_actions;
  drop trigger if exists bill_actions_frozen on bills.bill_actions;
  drop trigger if exists bill_actions_frozen_truncate on bills.bill_actions;
  delete from bill_action_cleanup.maryland_times;
  delete from bill_action_cleanup.snapshot_times;
  delete from bill_action_cleanup.copied;
  delete from bill_action_cleanup.verified;
  delete from bill_action_cleanup.post_swap_writes;
  delete from bill_action_cleanup.state;
  return bill_action_cleanup.status()
    || jsonb_build_object('fingerprint_key_needs_rebuild', not fingerprint_key_valid);
end
$$;

-- The one step this file can't undo.
create or replace function bill_action_cleanup.finish() returns jsonb
language plpgsql as $$
declare
  kept bigint;
begin
  perform bill_action_cleanup.require_read_committed();
  perform set_config('lock_timeout', '5s', true);
  lock table bill_action_cleanup.state in exclusive mode;
  if (select swapped_at from bill_action_cleanup.state) is null then
    raise exception 'swap has not run';
  end if;
  lock table bills.bill_actions in share row exclusive mode;
  kept := (select count(*) from bills.bill_actions);
  drop table if exists bill_action_cleanup_old.bill_actions;
  drop schema if exists bill_action_cleanup_old;
  drop trigger if exists bill_actions_record_post_swap_write on bills.bill_actions;
  drop trigger if exists bill_actions_freeze_destructive on bills.bill_actions;
  return jsonb_build_object('rows_now', kept);
end
$$;

notify pgrst, 'reload schema';
commit;
