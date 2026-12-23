-- Reduce bills.bill_actions to one row per bill, instant, text and chamber, with
-- each Maryland snapshot action folded into one row per bill and text. Copies an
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
--   prepare    Blocks writes to the old table and drops its unique index on
--              (bill_id, fingerprint) to free its disk space. It keeps the
--              bill page's idx_actions_bill_occurred index for reads and the
--              event key if already installed. Creates the new table in this
--              file's own schema, where no API role can reach it, with the old
--              one's columns, grants, policies, options and comments. It refuses
--              a table with something it doesn't carry over, such as a trigger
--              or a publication.
--   copy       Reads the old table in heap order, 1,000 pages at a time unless told
--              otherwise, and adds each action the new table doesn't hold yet. Each batch
--              commits with its place in the ledger, so a stop loses nothing and
--              a rerun picks up where it stopped.
--   build      Adds the remaining indexes and the foreign key to the new table,
--              one statement each. Gives each action whose copies disagree on
--              status or source URL those of its latest copy, 100 actions per
--              call, collapses Maryland's snapshot actions, one snapshot time per
--              call, and blocks writes to the new table.
--   verify     Reads the old table again and checks that every row has its action
--              in the new table, by date, text, chamber and identity scheme. It counts
--              any row it can't find in rows_missing, and swap refuses while
--              that count is above zero.
--   swap       Checks that the new table matches the old one's columns,
--              constraints, indexes, policies, grants, comments and the rest
--              that prepare checked, then moves the old table out of the bills
--              schema and the new one in, in one transaction.
--   finish     Drops the old table, lifts the write block and drops this file's
--              schema with anything built on it, in one transaction. Only this
--              step can't be undone from here. Run it once the bill pages look
--              right. Like swap-back and abort, it takes the id prepare returned,
--              so running one again can't touch a later cleanup.
--
-- Triggers on bills.bill_actions refuse inserts, updates, deletes and truncates
-- from prepare until finish or abort, and on the new table from the end of build,
-- so both tables stay as verify read them. A refresh in that time fails at its
-- first new or changed action, after writing other tables, so start none.
--
-- Reads carry on, though they wait while prepare drops the unique index, while
-- swap or swap-back moves the tables, and while finish or abort drops one. That
-- drop locks bills.bills too, which the dropped table references, so every page
-- of the site waits for it. A step that can't get a lock within a few seconds
-- gives up and changes nothing: run it again. Until finish or abort goes
-- through, bills.bill_actions keeps refusing writes.
--
-- The checks assume one cleanup at a time, from install to finish or abort, and
-- no change but the steps' own to either table's columns, grants, policies or
-- triggers, or to this file's schema. They don't promise to catch such a
-- change: swap compares the tables and checks the ledgers as they stand when it
-- runs.
--
-- What each kept row holds:
-- - Its action: bill, moment, text and chamber. An action's copies share these.
--   Rows that differ only in chamber stay apart, no chamber included: both
--   chambers can pass a bill on one day, and nothing here tells that from one
--   action whose chamber changed.
-- - ingested_at: the earliest copy's, so it still says when we first stored it.
-- - id: its first copy's in the old table's own order.
-- - normalized_status, source_url: its latest copy's, by ingest time and then by
--   place in the old table. A folded Maryland snapshot row keeps those of its
--   bill's undated row of that text, or else of its latest snapshot, and that
--   row's chamber too. A later sync updates all three when the source values
--   change, except on a dated row whose action the scrapers now leave undated,
--   such as a Delaware row dated with the refresh's clock or an Oregon location
--   dated by its record's ModifiedDate: an undated action updates only a u1 row.
-- - fingerprint: the current scheme's, which the sync computes the same way. A u1
--   row that shares its exact time and text with another row becomes a dated
--   one, and merges with the dated row of its chamber. A Maryland snapshot time
--   can still fold that row, as below.
-- None of these depends on how many pages a batch reads.
--
-- Maryland's feed gives its current status and passage by the General Assembly
-- no date, so the old parser dated them with the feed's StatusCurrentAsOf. The
-- fix gives them undated u1 fingerprints; older rows carry each refresh's time.
-- Cleanup folds a stored Maryland row as one of these snapshots only where the
-- rows themselves show that it is one:
-- - One version of the parser wrote every Maryland row from the first refresh on,
--   and it gave the text 'Passed by the General Assembly' the feed's time and no
--   other. So where a Maryland bill holds that text at a time with seconds or
--   fractions of a second in UTC, that is a feed's time: a snapshot time.
-- - At its feed's time the parser gave a bill that row and its status, and no more.
--   So a bill's one other text at a snapshot time is its status, and folds too.
--   With two or more other texts there, nothing tells the status from an action
--   that happened then, so they all stay.
-- Every other row keeps its exact time, copies at other times included.
--
-- The rows can't show one thing, that no milestone falls on a feed's time with
-- seconds. Maryland's 2026 list, read on 23 December 2026, agrees: none of its
-- 13,839 milestone times has seconds, and all its 2,671 bills share one
-- StatusCurrentAsOf.
--
-- A time and text that a stored row holds under a valid a2 fingerprint keeps its
-- time: sync writes that fingerprint only for an action its parser dated, and
-- cleanup writes it for the dated rows it keeps. Such a row neither folds nor
-- shows a feed's time. An a1 fingerprint proves nothing: from #109 until the
-- change that added this file, main's sync wrote one for every action, snapshots
-- included.
--
-- Copy lists what each Maryland bill holds at each time with seconds or
-- fractions, build finds the snapshot times in that list and collapses each
-- snapshot by bill and text to its earliest date, and verify goes by the same
-- list. Prepare lists Maryland's bills once, and every step goes by that list. A
-- stored u1 row that stays undated absorbs the snapshots of its text and takes the
-- earliest of its own date and theirs.
--
-- To reverse:
-- - Before swap: bill_action_cleanup.py abort drops the new table and removes the
--   write block. The old table then needs its unique index back before a sync
--   can insert actions again, so keep refreshes off until it is. Run the
--   statements printed by abort over a direct connection.
-- - After swap, before finish: bill_action_cleanup.py swap-back moves the old
--   table back as it was. Rebuild the original fingerprint key, then run abort
--   to drop the new table and lift the write block.
-- - After finish: restoring the original table requires a pre-cleanup backup.

begin;
-- Check here as require_read_committed() does below, which a first install
-- hasn't created yet. An older snapshot could miss the comment that another
-- session's install of this same file just wrote, and refuse it.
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
-- The schema's comment names the rules of the copy of this file that installed it.
-- Change the name whenever a step would treat a stored row or a write differently,
-- or a working table or what prepare stores changes. A copy with other rules may
-- lack what these steps need, so this file installs only over its own rules.
do $$
declare
  rules constant text := 'compare-at-prepare-2026-12-23';
begin
  if to_regclass('bill_action_cleanup.state') is not null
     and obj_description('bill_action_cleanup'::regnamespace, 'pg_namespace') is distinct from rules then
    raise exception 'a copy of this file with other rules is installed: finish or abort its cleanup with the checkout that installed it, and remove that copy as its notes say, then install this file';
  end if;
  execute format('comment on schema bill_action_cleanup is %L', rules);
end
$$;
-- A separate schema, so both tables keep their own names and their indexes' names
-- through the swap, and the swap needs no renames.
create schema if not exists bill_action_cleanup_old;
revoke all on schema bill_action_cleanup_old from public;

create table if not exists bill_action_cleanup.state (
  only_row boolean primary key default true check (only_row),
  -- Names this cleanup, so finish can tell it from a later one.
  cleanup_id uuid not null default gen_random_uuid(),
  heap_pages bigint not null,
  -- The old table's file, which every rewrite replaces.
  heap_file oid not null,
  prepared_at timestamptz not null default now(),
  snapshots_found_at timestamptz,
  built_at timestamptz,
  swapped_at timestamptz,
  rolled_back_at timestamptz
);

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

-- Maryland's bills, as bills.bills had them when prepare ran. A correction to a
-- bill's jurisdiction during the cleanup would otherwise change which rows fold
-- from one batch to the next.
create table if not exists bill_action_cleanup.maryland_bills (
  bill_id uuid primary key
);

-- The actions whose copies disagree on status or source URL, as the copy finds
-- them, and whether build has given the kept row its latest copy's.
create table if not exists bill_action_cleanup.contested (
  bill_id uuid not null,
  fingerprint text not null,
  settled boolean not null default false,
  primary key (bill_id, fingerprint)
);
create index if not exists contested_left
  on bill_action_cleanup.contested (bill_id, fingerprint) where not settled;

-- What each Maryland bill holds at each time with seconds or fractions, as the
-- copy reads it. The key hashes the text, as the event key does.
create table if not exists bill_action_cleanup.maryland_events (
  occurred_at timestamptz not null,
  bill_id uuid not null,
  action_text text not null,
  -- Whether a row holds the valid a2 fingerprint of this time and text.
  dated boolean not null
);
create unique index if not exists maryland_events_key
  on bill_action_cleanup.maryland_events (occurred_at, bill_id, md5(action_text));

-- The feed times that date Maryland snapshots, and what build did at each.
create table if not exists bill_action_cleanup.snapshot_times (
  occurred_at timestamptz primary key,
  rows_changed bigint,
  rows_removed bigint
);

-- db.action_fingerprint in SQL. test_bill_action_cleanup.py holds the two together.
create or replace function bill_action_cleanup.action_fingerprint(
  occurred_at timestamptz, action_text text, chamber bills.chamber, undated boolean
) returns text
language sql stable parallel safe as $$
  select case when undated
    then 'u1:' || encode(sha256(convert_to(action_text, 'UTF8')), 'hex')
    else 'a2:' || encode(sha256(convert_to(
      to_char(occurred_at at time zone 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US')
        || E'\n' || coalesce(chamber::text, '') || E'\n' || action_text, 'UTF8')), 'hex')
  end
$$;

-- The one text the old Maryland parser never dated with anything but the feed's time.
create or replace function bill_action_cleanup.passage_text() returns text
language sql immutable parallel safe as $$
  select 'Passed by the General Assembly'
$$;

-- Whether a stored row is a Maryland snapshot, by the header's rule. It reads what
-- the copy listed, so it answers once build has found the snapshot times.
create or replace function bill_action_cleanup.is_snapshot(
  bill_id uuid, occurred_at timestamptz, action_text text
) returns boolean
language sql stable parallel safe as $$
  select exists (select from bill_action_cleanup.snapshot_times t where t.occurred_at = $2)
     and exists (
       select from bill_action_cleanup.maryland_events e
        where e.occurred_at = $2 and e.bill_id = $1 and md5(e.action_text) = md5($3)
          and e.action_text = $3 and not e.dated)
     and ($3 = bill_action_cleanup.passage_text() or not exists (
       select from bill_action_cleanup.maryland_events e
        where e.occurred_at = $2 and e.bill_id = $1
          and e.action_text not in ($3, bill_action_cleanup.passage_text())))
$$;

create or replace function bill_action_cleanup.action_batch(first_page bigint, next_page bigint)
returns table (
  id uuid, bill_id uuid, occurred_at timestamptz, chamber bills.chamber,
  action_text text, normalized_status bills.normalized_status, source_url text,
  ingested_at timestamptz, place tid, dated boolean, undated boolean
)
language sql stable parallel safe as $$
  select a.id, a.bill_id, a.occurred_at, a.chamber, a.action_text,
         a.normalized_status, a.source_url, a.ingested_at, a.ctid,
         -- Sync writes this fingerprint only for an action its parser dated.
         a.fingerprint like 'a2:%'
           and a.fingerprint = bill_action_cleanup.action_fingerprint(a.occurred_at, a.action_text, a.chamber, false),
         -- An undated row that shares its exact time and text with another
         -- identity, in any chamber, becomes a dated one of its own chamber. So
         -- the undated row never meets a dated one on the event key, whichever
         -- date and chamber it ends with.
         (a.fingerprint like 'u1:%'
            and a.fingerprint = bill_action_cleanup.action_fingerprint(null, a.action_text, null, true)
            and not exists (
              select from bills.bill_actions d
               where d.bill_id = a.bill_id and d.occurred_at = a.occurred_at
                 and d.action_text = a.action_text and d.fingerprint <> a.fingerprint))
         -- Build fills snapshot_times after the copy, so the copy stores
         -- Maryland snapshots at their exact times and verify reads them as
         -- undated. Testing the time first spares nearly every row the call.
         or (exists (select from bill_action_cleanup.snapshot_times t where t.occurred_at = a.occurred_at)
             and bill_action_cleanup.is_snapshot(a.bill_id, a.occurred_at, a.action_text))
    from bills.bill_actions a
   where a.ctid >= format('(%s,0)', first_page)::tid
     and a.ctid < format('(%s,0)', next_page)::tid
$$;

-- The copy writes these nine columns and no others, so any other column would
-- reach the new table empty or holding its default.
create or replace function bill_action_cleanup.columns_the_copy_drops(target oid) returns text
language sql stable as $$
  select string_agg(attname, ', ' order by attnum) from pg_attribute
   where attrelid = $1 and attnum > 0 and not attisdropped
     and attname not in ('id', 'bill_id', 'occurred_at', 'chamber', 'action_text',
                         'normalized_status', 'source_url', 'fingerprint', 'ingested_at')
$$;

-- A table's grants, its columns' included, in a fixed order.
create or replace function bill_action_cleanup.grants(target oid) returns text[]
language sql stable as $$
  select array_agg(item order by item) from (
    select item::text from pg_class c, unnest(c.relacl) item where c.oid = $1
    union all
    select a.attname || ': ' || item from pg_attribute a, unnest(a.attacl) item
     where a.attrelid = $1 and not a.attisdropped
  ) as all_grants(item)
$$;

-- What else belongs to a table and stays with it when another takes its place,
-- one line each. The write block's triggers have their own check.
create or replace function bill_action_cleanup.belongings(target oid) returns setof text
language sql stable as $$
  select 'owner ' || relowner::regrole from pg_class where oid = $1
  union all
  select 'replica identity ' || relreplident::text from pg_class where oid = $1
  union all
  select 'comment on ' || coalesce('column ' || a.attname, 'the table') || ' ' || quote_literal(d.description)
    from pg_description d
    left join pg_attribute a on a.attrelid = d.objoid and a.attnum = d.objsubid and d.objsubid > 0
   where d.objoid = $1 and d.classoid = 'pg_class'::regclass
  union all
  select 'publication ' || p.pubname from pg_publication_rel r join pg_publication p on p.oid = r.prpubid
   where r.prrelid = $1
  union all
  select 'trigger ' || tgname from pg_trigger
   where tgrelid = $1 and not tgisinternal and tgname not in ('bill_actions_frozen', 'bill_actions_frozen_truncate')
  union all
  select 'rule ' || rulename from pg_rewrite where ev_class = $1
  union all
  select 'statistics ' || stxname from pg_statistic_ext where stxrelid = $1
$$;

create or replace function bill_action_cleanup.refuse_write() returns trigger
language plpgsql as $$
begin
  raise exception 'bills.bill_actions is frozen for the cleanup in supabase/manual/bill_action_cleanup.sql';
end
$$;

-- Whether both of a table's write-block triggers are there and enabled.
create or replace function bill_action_cleanup.refuses_writes(target regclass) returns boolean
language sql stable as $$
  select count(*) = 2 from pg_trigger
   where tgrelid = $1 and tgenabled in ('O', 'A')
     and tgname in ('bill_actions_frozen', 'bill_actions_frozen_truncate')
$$;

-- Each step takes its locks and then reads rows that other sessions may have
-- just written. At repeatable read or serializable, every statement sees the
-- snapshot the transaction took at its first statement, before the locks, so a
-- step could act on the cleanup's progress as it stood before it waited. So every
-- function here that changes anything runs only at read committed, where each
-- statement takes a fresh snapshot after the locks. status and problems only
-- read, and run at any level.
create or replace function bill_action_cleanup.require_read_committed() returns void
language plpgsql as $$
begin
  if current_setting('transaction_isolation') <> 'read committed' then
    raise exception 'run this step at read committed isolation, not %',
      current_setting('transaction_isolation');
  end if;
end
$$;

-- Where the steps stand.
create or replace function bill_action_cleanup.status() returns jsonb
language sql stable as $$
  select jsonb_build_object(
    'prepared', exists (select from bill_action_cleanup.state),
    'cleanup', (select cleanup_id from bill_action_cleanup.state),
    'heap_pages', (select heap_pages from bill_action_cleanup.state),
    'copied_through', (select coalesce(max(next_page), 0) from bill_action_cleanup.copied),
    'rows_read', (select coalesce(sum(rows_read), 0) from bill_action_cleanup.copied),
    -- The rows the copy added less those build folded into an undated row.
    'rows_kept', (select coalesce(sum(rows_added), 0) from bill_action_cleanup.copied)
                 - (select coalesce(sum(rows_removed), 0) from bill_action_cleanup.snapshot_times),
    'rows_changed', (select coalesce(sum(rows_changed), 0) from bill_action_cleanup.copied),
    'undated_rows', (select coalesce(sum(undated_rows), 0) from bill_action_cleanup.copied),
    'undated_on_whole_seconds', (select coalesce(sum(undated_on_whole_seconds), 0) from bill_action_cleanup.copied),
    'contested', (select count(*) from bill_action_cleanup.contested),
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

-- What a swap would change about the table, other than the indexes and
-- constraints, which build adds. prepare checks the table it has just made, so
-- nothing swap would refuse for this waits until the copy is done.
create or replace function bill_action_cleanup.differences(old_table oid, new_table oid) returns text[]
language plpgsql stable set search_path = pg_catalog as $$
declare
  found text[] := '{}';
  extra text;
begin
  -- The columns: same names, order, types, nullability and defaults. Position
  -- counts live columns, since a dropped one keeps its number on the old table.
  select string_agg(x, '; ') into extra from (
    select coalesce(o.c, n.c) as x from (
      select row_number() over (order by a.attnum) as position,
             a.attname || ' ' || format_type(a.atttypid, a.atttypmod)
               || case when a.attnotnull then ' not null' else '' end
               || coalesce(' default ' || pg_get_expr(d.adbin, d.adrelid), '') as c
        from pg_attribute a left join pg_attrdef d on d.adrelid = a.attrelid and d.adnum = a.attnum
       where a.attrelid = old_table and a.attnum > 0 and not a.attisdropped
    ) o full join (
      select row_number() over (order by a.attnum) as position,
             a.attname || ' ' || format_type(a.atttypid, a.atttypmod)
               || case when a.attnotnull then ' not null' else '' end
               || coalesce(' default ' || pg_get_expr(d.adbin, d.adrelid), '') as c
        from pg_attribute a left join pg_attrdef d on d.adrelid = a.attrelid and d.adnum = a.attnum
       where a.attrelid = new_table and a.attnum > 0 and not a.attisdropped
    ) n using (position)
    where o.c is distinct from n.c
  ) differing;
  if extra is not null then
    found := found || format('columns differ: %s', extra);
  end if;
  extra := bill_action_cleanup.columns_the_copy_drops(old_table);
  if extra is not null then
    found := found || format('the old table has columns the copy does not write: %s', extra);
  end if;

  -- Who can read it, and through what.
  if (select (relrowsecurity, relforcerowsecurity, coalesce(reloptions, '{}')) from pg_class where oid = old_table)
     is distinct from
     (select (relrowsecurity, relforcerowsecurity, coalesce(reloptions, '{}')) from pg_class where oid = new_table) then
    found := found || 'row-level security or storage options differ'::text;
  end if;
  if bill_action_cleanup.grants(old_table) is distinct from bill_action_cleanup.grants(new_table) then
    found := found || 'grants differ'::text;
  end if;
  if (select array_agg((policyname, permissive, roles, cmd, qual, with_check)::text order by policyname)
        from pg_policies where schemaname = 'bills' and tablename = 'bill_actions')
     is distinct from
     (select array_agg((policyname, permissive, roles, cmd, qual, with_check)::text order by policyname)
        from pg_policies where schemaname = 'bill_action_cleanup' and tablename = 'bill_actions') then
    found := found || 'policies differ'::text;
  end if;
  select string_agg(item, ', ') into extra from (
    select * from bill_action_cleanup.belongings(old_table)
    except select * from bill_action_cleanup.belongings(new_table)) missing(item);
  if extra is not null then
    found := found || format('the new table lacks the old one''s %s', extra);
  end if;
  select string_agg(item, ', ') into extra from (
    select * from bill_action_cleanup.belongings(new_table)
    except select * from bill_action_cleanup.belongings(old_table)) surplus(item);
  if extra is not null then
    found := found || format('only the new table has %s', extra);
  end if;
  return found;
end
$$;

-- Row-level security forced on the owner could hide rows from the copy and from
-- verify alike, which would then agree. So prepare refuses such a table, and
-- with row_security off, a read that a policy would filter fails instead.
create or replace function bill_action_cleanup.prepare() returns jsonb
language plpgsql set row_security = off as $$
declare
  acl record;
  policy record;
  old_table pg_class;
  found text[];
begin
  perform bill_action_cleanup.require_read_committed();
  perform set_config('lock_timeout', '5s', true);
  -- Like every step that changes the state, before it touches either table.
  lock table bill_action_cleanup.state in exclusive mode;
  if exists (select from bill_action_cleanup.state) then
    raise exception 'prepare already ran';
  end if;
  execute 'create trigger bill_actions_frozen before insert or update or delete on bills.bill_actions
           for each statement execute function bill_action_cleanup.refuse_write()';
  execute 'create trigger bill_actions_frozen_truncate before truncate on bills.bill_actions
           for each statement execute function bill_action_cleanup.refuse_write()';
  alter table bills.bill_actions drop constraint if exists bill_actions_bill_id_fingerprint_key;
  -- Start from nothing, as abort leaves it. The ledgers decide which pages the
  -- copy and verify still have to read, so a row left in either would skip some.
  delete from bill_action_cleanup.copied;
  delete from bill_action_cleanup.verified;
  delete from bill_action_cleanup.maryland_bills;
  delete from bill_action_cleanup.contested;
  delete from bill_action_cleanup.maryland_events;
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
  for acl in
    select r.rolname, a.privilege_type, c.attname
      from pg_attribute c
      cross join lateral aclexplode(c.attacl) a
      join pg_roles r on r.oid = a.grantee
     where c.attrelid = 'bills.bill_actions'::regclass and not c.attisdropped
  loop
    execute format('grant %s (%I) on bill_action_cleanup.bill_actions to %I',
                   acl.privilege_type, acl.attname, acl.rolname);
  end loop;
  -- The columns' comments came with the columns.
  execute format('comment on table bill_action_cleanup.bill_actions is %L',
                 obj_description('bills.bill_actions'::regclass, 'pg_class'));
  select * into old_table from pg_class where oid = 'bills.bill_actions'::regclass;
  if old_table.reloptions is not null then
    execute format('alter table bill_action_cleanup.bill_actions set (%s)',
                   array_to_string(old_table.reloptions, ', '));
  end if;

  for policy in
    select * from pg_policies where schemaname = 'bills' and tablename = 'bill_actions'
  loop
    execute format(
      'create policy %I on bill_action_cleanup.bill_actions as %s for %s to %s',
      policy.policyname, policy.permissive, policy.cmd,
      (select string_agg(quote_ident(role_name), ', ') from unnest(policy.roles) as role_name)
    ) || coalesce(' using (' || policy.qual || ')', '')
      || coalesce(' with check (' || policy.with_check || ')', '');
  end loop;
  if old_table.relrowsecurity then
    alter table bill_action_cleanup.bill_actions enable row level security;
  end if;
  -- The old table's lock, held since the first trigger, keeps its columns and
  -- triggers as they are until commit. swap compares everything once more.
  found := bill_action_cleanup.differences('bills.bill_actions'::regclass, 'bill_action_cleanup.bill_actions'::regclass);
  if cardinality(found) > 0 then
    raise exception 'not preparing: %', array_to_string(found, '; ');
  end if;

  insert into bill_action_cleanup.maryland_bills (bill_id)
    select id from bills.bills where jurisdiction = 'us-md';
  insert into bill_action_cleanup.state (heap_pages, heap_file)
    values (pg_relation_size('bills.bill_actions') / current_setting('block_size')::bigint,
            pg_relation_filenode('bills.bill_actions'));
  return bill_action_cleanup.status();
end
$$;

-- One batch of the copy. The joins probe the unique index row by row. Hash and
-- merge joins would read the whole new table for each batch, and Postgres can't
-- tell how small a batch is from its statistics.
create or replace function bill_action_cleanup.copy_batch(first_page bigint, next_page bigint)
returns jsonb
language plpgsql
set row_security = off
set work_mem = '32MB'
set enable_hashjoin = off
set enable_mergejoin = off
set enable_seqscan = off
set enable_bitmapscan = off
as $$
begin
  perform bill_action_cleanup.require_read_committed();
  -- Every step that changes the state, prepare and abort included, first locks
  -- it in exclusive mode, which waits for this lock. So a batch that passed its
  -- checks writes before an abort can clear the cleanup, and no batch writes
  -- into a later one.
  lock table bill_action_cleanup.state in row share mode;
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
  ), maryland as (
    -- A lookup per row: a join could read the whole batch once per Maryland bill.
    insert into bill_action_cleanup.maryland_events as listed (occurred_at, bill_id, action_text, dated)
    select r.occurred_at, r.bill_id, r.action_text, bool_or(r.dated)
      from raw r
     where r.occurred_at <> date_trunc('minute', r.occurred_at, 'UTC')
       and (select true from bill_action_cleanup.maryland_bills b where b.bill_id = r.bill_id)
     group by r.occurred_at, r.bill_id, r.action_text
    on conflict (occurred_at, bill_id, md5(action_text))
      do update set dated = true where excluded.dated and not listed.dated
  ), identified as (
    select r.*, bill_action_cleanup.action_fingerprint(r.occurred_at, r.action_text, r.chamber, r.undated)
                  as fingerprint
      from raw r
  ), actions as materialized (
    -- One row per action in this batch: the copy with the latest ingest, with the
    -- earliest dates among the batch's copies and the first one's id.
    select distinct on (i.bill_id, i.fingerprint)
           first_value(i.id) over (same_action order by i.place) as id,
           i.bill_id, i.chamber, i.action_text, i.normalized_status, i.source_url, i.fingerprint,
           min(i.occurred_at) over same_action as first_occurred,
           min(i.ingested_at) over same_action as first_ingested
      from identified i
    window same_action as (partition by i.bill_id, i.fingerprint)
     order by i.bill_id, i.fingerprint, i.ingested_at desc, i.place desc
  ), matched as materialized (
    select a.*, s.ctid as stored_place, s.occurred_at as stored_occurred, s.ingested_at as stored_ingested,
           s.normalized_status as stored_status, s.source_url as stored_url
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
  ), noted as (
    -- Which copy is the latest can't be told from one batch, so build looks for
    -- it. When every batch's latest copy agrees with the stored row, there is
    -- nothing to look for.
    insert into bill_action_cleanup.contested (bill_id, fingerprint)
    select m.bill_id, m.fingerprint
      from matched m
     where m.stored_place is not null
       and (m.normalized_status is distinct from m.stored_status
            or m.source_url is distinct from m.stored_url)
    on conflict do nothing
  ), changed as (
    update bill_action_cleanup.bill_actions s
       set occurred_at = least(m.stored_occurred, m.first_occurred),
           ingested_at = least(m.stored_ingested, m.first_ingested)
      from matched m
     where m.stored_place is not null
       and (m.first_occurred < m.stored_occurred or m.first_ingested < m.stored_ingested)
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
         (select count(*) from raw r where r.undated and r.occurred_at = date_trunc('second', r.occurred_at, 'UTC'));

  return bill_action_cleanup.status();
end
$$;

-- Gives the next contested actions the status and source URL of their latest copy:
-- the latest ingest, then the later heap place. Each reads every stored copy of
-- one action, so a call takes only a few. Returns how many it settled.
create or replace function bill_action_cleanup.settle_fields(most integer) returns bigint
language plpgsql
set row_security = off
set enable_hashjoin = off
set enable_mergejoin = off
set enable_seqscan = off
as $$
declare
  settled_now bigint;
begin
  perform bill_action_cleanup.require_read_committed();
  with batch as materialized (
    select c.bill_id, c.fingerprint from bill_action_cleanup.contested c
     where not c.settled order by c.bill_id, c.fingerprint limit most
  ), latest as materialized (
    select s.ctid as place, l.normalized_status, l.source_url
      from batch b
      join bill_action_cleanup.bill_actions s on s.bill_id = b.bill_id and s.fingerprint = b.fingerprint
      cross join lateral (
        select o.normalized_status, o.source_url from bills.bill_actions o
         where o.bill_id = s.bill_id and o.occurred_at = s.occurred_at
           and o.action_text = s.action_text and o.chamber is not distinct from s.chamber
         order by o.ingested_at desc, o.ctid desc limit 1) l
  ), given as (
    update bill_action_cleanup.bill_actions s
       set normalized_status = l.normalized_status, source_url = l.source_url
      from latest l where s.ctid = l.place
  )
  update bill_action_cleanup.contested c set settled = true
    from batch b where c.bill_id = b.bill_id and c.fingerprint = b.fingerprint;
  get diagnostics settled_now = row_count;
  return settled_now;
end
$$;

-- Collapses the Maryland snapshots at one snapshot time. Build runs the times
-- latest first. A text with no undated row on its bill yet gets one: the row at
-- this time becomes it. Every other row of that text at this time then folds into
-- the undated row, which takes the earlier dates and keeps its own metadata,
-- usually a later snapshot's. A text could hold a row per chamber here, though the
-- old parser took the chamber from the bill's number: the chamber that showed up
-- last becomes the undated row.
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
  update bill_action_cleanup.bill_actions n
     set fingerprint = bill_action_cleanup.action_fingerprint(null, n.action_text, null, true)
    from (
      select distinct on (s.bill_id, s.action_text) s.ctid as place
        from bill_action_cleanup.maryland_events e
        join bill_action_cleanup.bill_actions s
          on s.bill_id = e.bill_id and s.occurred_at = e.occurred_at and s.action_text = e.action_text
       where e.occurred_at = snapshot_time
         and s.fingerprint not like 'u1:%'
         and bill_action_cleanup.is_snapshot(e.bill_id, e.occurred_at, e.action_text)
         and not exists (select from bill_action_cleanup.bill_actions u
                          where u.bill_id = s.bill_id
                            and u.fingerprint = bill_action_cleanup.action_fingerprint(null, s.action_text, null, true))
       order by s.bill_id, s.action_text, s.ingested_at desc, s.chamber
    ) latest
   where n.ctid = latest.place;
  get diagnostics changed = row_count;

  with folded as (
    delete from bill_action_cleanup.bill_actions n
     using bill_action_cleanup.maryland_events e
     where e.occurred_at = snapshot_time
       and n.bill_id = e.bill_id and n.occurred_at = e.occurred_at and n.action_text = e.action_text
       and n.fingerprint not like 'u1:%'
       and bill_action_cleanup.is_snapshot(e.bill_id, e.occurred_at, e.action_text)
    returning n.bill_id, n.action_text, n.occurred_at, n.ingested_at
  ), absorbed as (
    update bill_action_cleanup.bill_actions u
       set occurred_at = least(u.occurred_at, f.occurred_at),
           ingested_at = least(u.ingested_at, f.ingested_at)
      from (select bill_id, action_text, min(occurred_at) as occurred_at, min(ingested_at) as ingested_at
              from folded group by bill_id, action_text) f
     where u.bill_id = f.bill_id
       and u.fingerprint = bill_action_cleanup.action_fingerprint(null, f.action_text, null, true)
    returning 1
  )
  -- Count the deleted rows themselves, not the undated rows that absorbed them.
  select count(*) into removed from folded;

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
  settled bigint;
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
  -- Before the snapshots, which take the status and source URL of a row at their time.
  if exists (select from bill_action_cleanup.contested where not contested.settled) then
    settled := bill_action_cleanup.settle_fields(100);
    return format('fields of %s actions, %s left', settled,
                  (select count(*) from bill_action_cleanup.contested where not contested.settled));
  end if;
  if (select snapshots_found_at from bill_action_cleanup.state) is null then
    insert into bill_action_cleanup.snapshot_times (occurred_at)
    select distinct e.occurred_at from bill_action_cleanup.maryland_events e
     where e.action_text = bill_action_cleanup.passage_text() and not e.dated;
    update bill_action_cleanup.state set snapshots_found_at = now();
    return 'snapshot_times';
  end if;
  select t.occurred_at into snapshot_time from bill_action_cleanup.snapshot_times t
   where t.rows_changed is null order by t.occurred_at desc limit 1;
  if snapshot_time is not null then
    perform bill_action_cleanup.collapse_snapshot(snapshot_time);
    return format('snapshot %s, %s left', snapshot_time,
                  (select count(*) from bill_action_cleanup.snapshot_times where rows_changed is null));
  end if;
  if to_regclass('bill_action_cleanup.bill_actions_event_key') is null then
    create unique index bill_actions_event_key on bill_action_cleanup.bill_actions
      (bill_id, occurred_at, md5(action_text), chamber) nulls not distinct;
    return 'bill_actions_event_key';
  end if;
  if not exists (select from pg_constraint
                  where conrelid = 'bill_action_cleanup.bill_actions'::regclass
                    and conname = 'bill_actions_bill_id_fkey') then
    alter table bill_action_cleanup.bill_actions
      add constraint bill_actions_bill_id_fkey foreign key (bill_id) references bills.bills (id) on delete cascade;
    return 'bill_actions_bill_id_fkey';
  end if;
  if not bill_action_cleanup.refuses_writes('bill_action_cleanup.bill_actions') then
    create trigger bill_actions_frozen before insert or update or delete on bill_action_cleanup.bill_actions
      for each statement execute function bill_action_cleanup.refuse_write();
    create trigger bill_actions_frozen_truncate before truncate on bill_action_cleanup.bill_actions
      for each statement execute function bill_action_cleanup.refuse_write();
    return 'write block';
  end if;
  analyze bill_action_cleanup.bill_actions;
  update bill_action_cleanup.state set built_at = now();
  return 'statistics';
end
$$;

-- One batch of the check. An undated source, including a Maryland row at a
-- snapshot time, needs an undated target with the same text and an earlier or
-- equal date. A dated source needs a dated target at the exact same instant, in
-- the same chamber.
create or replace function bill_action_cleanup.verify_batch(first_page bigint, next_page bigint)
returns jsonb
language plpgsql
set row_security = off
set work_mem = '32MB'
set enable_hashjoin = off
set enable_mergejoin = off
set enable_seqscan = off
set enable_bitmapscan = off
as $$
begin
  perform bill_action_cleanup.require_read_committed();
  -- Every step that changes the state, prepare and abort included, first locks
  -- it in exclusive mode, which waits for this lock. So a batch that passed its
  -- checks writes before an abort can clear the cleanup, and no batch writes
  -- into a later one.
  lock table bill_action_cleanup.state in row share mode;
  if (select built_at from bill_action_cleanup.state) is null then
    raise exception 'run build first';
  end if;
  if next_page <= first_page
     or first_page <> (select coalesce(max(v.next_page), 0) from bill_action_cleanup.verified v) then
    raise exception 'verify_batch(%, %) is out of order', first_page, next_page;
  end if;

  with raw as materialized (
    select a.bill_id, a.occurred_at, a.action_text, a.chamber, a.undated
      from bill_action_cleanup.action_batch(first_page, next_page) a
  )
  insert into bill_action_cleanup.verified (first_page, next_page, rows_read, rows_missing)
  select verify_batch.first_page, verify_batch.next_page, count(*),
         count(*) filter (where not case
           when r.undated then exists (
             select from bill_action_cleanup.bill_actions s
              where s.bill_id = r.bill_id and s.occurred_at <= r.occurred_at
                and s.fingerprint = bill_action_cleanup.action_fingerprint(null, r.action_text, null, true)
                and s.action_text = r.action_text)
           else exists (
             select from bill_action_cleanup.bill_actions s
              where s.bill_id = r.bill_id and s.occurred_at = r.occurred_at
                and s.fingerprint = bill_action_cleanup.action_fingerprint(r.occurred_at, r.action_text, r.chamber, false)
                and md5(s.action_text) = md5(r.action_text) and s.action_text = r.action_text
                and s.chamber is not distinct from r.chamber)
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
  file oid;
  extra text;
  old_table constant oid := 'bills.bill_actions'::regclass;
  new_table constant oid := to_regclass('bill_action_cleanup.bill_actions');
begin
  if new_table is null then
    return array['the new table does not exist'];
  end if;
  select heap_pages, heap_file into pages, file from bill_action_cleanup.state;
  if (select built_at from bill_action_cleanup.state) is null then
    found := found || 'build has not run'::text;
  elsif exists (select from bill_action_cleanup.snapshot_times where rows_changed is null) then
    found := found || 'build left Maryland snapshot times uncollapsed'::text;
  elsif exists (select from bill_action_cleanup.contested where not settled) then
    found := found || 'build left actions whose copies disagree unsettled'::text;
  end if;
  if (select rolled_back_at from bill_action_cleanup.state) is not null then
    found := found || 'swap-back already ran; run abort before preparing again'::text;
  end if;
  if not bill_action_cleanup.refuses_writes(old_table) then
    found := found || 'the old table no longer refuses writes, so it may hold rows the copy never read'::text;
  end if;
  if not bill_action_cleanup.refuses_writes(new_table) then
    found := found || 'the new table no longer refuses writes, so it may differ from what verify read'::text;
  end if;
  -- The copy and verify read the old table by page. Growth can add pages they
  -- missed, and a rewrite, such as vacuum full or cluster, moves rows between pages.
  -- Plain vacuum may cut empty pages off the end at any time, and moves no row.
  if pg_relation_size(old_table) / current_setting('block_size')::bigint > pages then
    found := found || 'the old table grew since prepare, so it may hold rows the copy never read'::text;
  end if;
  if pg_relation_filenode(old_table) is distinct from file then
    found := found || 'the old table was rewritten since prepare, so the copy or verify may have missed rows'::text;
  end if;
  if (select coalesce(max(next_page), 0) from bill_action_cleanup.copied) < pages then
    found := found || 'the copy has not reached the last page'::text;
  end if;
  if (select coalesce(max(next_page), 0) from bill_action_cleanup.verified) < pages then
    found := found || 'verify has not reached the last page'::text;
  end if;
  -- Each batch starts where the last one ended, so the ranges run from page 0
  -- end to end. A gap means pages that were never read, an overlap pages read twice.
  if exists (select from (select first_page, lag(next_page, 1, 0::bigint) over (order by first_page) as previous
                            from bill_action_cleanup.copied) c where c.first_page <> c.previous) then
    found := found || 'the copy''s batches leave a gap or overlap'::text;
  end if;
  if exists (select from (select first_page, lag(next_page, 1, 0::bigint) over (order by first_page) as previous
                            from bill_action_cleanup.verified) v where v.first_page <> v.previous) then
    found := found || 'verify''s batches leave a gap or overlap'::text;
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
              where fingerprint !~ '^(a2|u1):[0-9a-f]{64}$') then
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

  found := found || bill_action_cleanup.differences(old_table, new_table);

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
      ('bill_actions_bill_id_fingerprint_key', '(bill_id, fingerprint)', 'UNIQUE (bill_id, fingerprint)'),
      ('bill_actions_event_key', '(bill_id, occurred_at, md5(action_text), chamber) NULLS NOT DISTINCT', null)
    ) as required(index_name, index_key, constraint_def)
   where not exists (
    select from pg_index i join pg_class c on c.oid = i.indexrelid
     where i.indrelid = new_table and c.relname = required.index_name
       and i.indisunique and i.indisvalid and i.indisready and i.indislive and i.indimmediate
       and pg_get_indexdef(i.indexrelid) = format(
         'CREATE UNIQUE INDEX %I ON bill_action_cleanup.bill_actions USING btree %s',
         required.index_name, required.index_key)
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

  return found;
end
$$;

create or replace function bill_action_cleanup.swap() returns jsonb
language plpgsql as $$
declare
  found text[];
  old_table oid;
  new_table oid;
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
  old_table := 'bills.bill_actions'::regclass;
  new_table := 'bill_action_cleanup.bill_actions'::regclass;
  found := bill_action_cleanup.problems();
  if cardinality(found) > 0 then
    raise exception 'not swapping: %', array_to_string(found, '; ');
  end if;
  alter table bills.bill_actions set schema bill_action_cleanup_old;
  alter table bill_action_cleanup.bill_actions set schema bills;
  -- A grant takes no lock on the table, so one that committed after problems()
  -- read the catalog has moved with the old table. The moves rewrote both
  -- tables' catalog rows, so a grant on either fails from here, and this
  -- statement sees every earlier one.
  if bill_action_cleanup.grants(old_table) is distinct from bill_action_cleanup.grants(new_table) then
    raise exception 'not swapping: grants differ: one changed while swap checked';
  end if;
  update bill_action_cleanup.state set swapped_at = now();
  notify pgrst, 'reload schema';
  return bill_action_cleanup.status();
end
$$;

-- Moves the tables back. Both still refuse writes until abort. Like abort and
-- finish, it takes the id prepare returned, so a request sent again after a lost
-- reply, or a command run again later, can't undo a later cleanup.
create or replace function bill_action_cleanup.swap_back(cleanup uuid) returns jsonb
language plpgsql as $$
begin
  perform bill_action_cleanup.require_read_committed();
  perform set_config('lock_timeout', '2s', true);
  lock table bill_action_cleanup.state in exclusive mode;
  if not exists (select from bill_action_cleanup.state where cleanup_id = cleanup) then
    raise exception 'not swapping back: no cleanup has id %; status shows the current one', cleanup;
  end if;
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
  -- The write block is what makes the old table complete, so this only moves tables.
  if not (bill_action_cleanup.refuses_writes('bills.bill_actions')
          and bill_action_cleanup.refuses_writes('bill_action_cleanup_old.bill_actions')) then
    raise exception 'not swapping back: a table no longer refuses writes, so the new one may hold rows the old one lacks';
  end if;
  alter table bills.bill_actions set schema bill_action_cleanup;
  alter table bill_action_cleanup_old.bill_actions set schema bills;
  update bill_action_cleanup.state set swapped_at = null, rolled_back_at = now();
  notify pgrst, 'reload schema';
  return bill_action_cleanup.status();
end
$$;

-- Drops the replacement and lifts the write block. After swap_back, first
-- rebuild the original fingerprint key while both tables are still protected.
-- With no cleanup under way it changes nothing and says whether the key is
-- missing, so an abort whose reply was lost can be sent again.
create or replace function bill_action_cleanup.abort(cleanup uuid) returns jsonb
language plpgsql as $$
declare
  fingerprint_key_valid boolean;
begin
  perform bill_action_cleanup.require_read_committed();
  -- As short as swap's: dropping the new table locks bills.bills, which it
  -- references, and every new read of bills queues behind a waiting lock.
  perform set_config('lock_timeout', '2s', true);
  lock table bill_action_cleanup.state in exclusive mode;
  if exists (select from bill_action_cleanup.state where cleanup_id is distinct from cleanup) then
    raise exception 'not aborting: no cleanup has id %; status shows the current one', cleanup;
  end if;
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
  -- The table first: that locks bills.bills before the triggers need
  -- bills.bill_actions to themselves, the order in which a bill page reads the
  -- two. The other way round, a page that has read bills would block this step.
  drop table if exists bill_action_cleanup.bill_actions;
  drop trigger if exists bill_actions_frozen on bills.bill_actions;
  drop trigger if exists bill_actions_frozen_truncate on bills.bill_actions;
  delete from bill_action_cleanup.maryland_bills;
  delete from bill_action_cleanup.contested;
  delete from bill_action_cleanup.maryland_events;
  delete from bill_action_cleanup.snapshot_times;
  delete from bill_action_cleanup.copied;
  delete from bill_action_cleanup.verified;
  delete from bill_action_cleanup.state;
  return bill_action_cleanup.status()
    || jsonb_build_object('fingerprint_key_needs_rebuild', not fingerprint_key_valid);
end
$$;

-- The one step this file can't undo. It takes the id prepare returned, as above.
create or replace function bill_action_cleanup.finish(cleanup uuid) returns jsonb
language plpgsql as $$
declare
  kept bigint;
begin
  perform bill_action_cleanup.require_read_committed();
  -- As short as swap's: dropping the old table locks bills.bills, as in abort.
  perform set_config('lock_timeout', '2s', true);
  lock table bill_action_cleanup.state in exclusive mode;
  if not exists (select from bill_action_cleanup.state where cleanup_id = cleanup) then
    raise exception 'not finishing: no cleanup has id %; status shows the current one', cleanup;
  end if;
  if (select swapped_at from bill_action_cleanup.state) is null then
    raise exception 'swap has not run';
  end if;
  lock table bills.bill_actions in share row exclusive mode;
  kept := (select count(*) from bills.bill_actions);
  -- The table before the triggers, as in abort.
  drop table if exists bill_action_cleanup_old.bill_actions;
  drop schema if exists bill_action_cleanup_old;
  drop trigger if exists bill_actions_frozen on bills.bill_actions;
  drop trigger if exists bill_actions_frozen_truncate on bills.bill_actions;
  -- In this same transaction: a separate request to drop the schema could
  -- arrive after the next install, and take that cleanup's write block with it.
  -- The cascade also drops anything built on this schema's tables or functions.
  drop schema bill_action_cleanup cascade;
  return jsonb_build_object('rows_now', kept);
end
$$;

notify pgrst, 'reload schema';
commit;
