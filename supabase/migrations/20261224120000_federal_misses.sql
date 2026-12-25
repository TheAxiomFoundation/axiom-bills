-- Federal bills a refresh couldn't fetch, and when each last failed. A run deletes a
-- row only if the run began after that, so it can't erase a newer failure.
--
-- To apply it:
-- 1. Check that bills.refresh_state exists. If it doesn't, apply
--    20261106140000_refresh_state.sql first. That file also relabels New York bills,
--    so read its header.
-- 2. Merge the code and apply this file, in either order. Without this table the scrape
--    stops at a bill it can't read and prints a warning. Without the code nothing uses
--    the table.
-- 3. After the next federal refresh, of any kind, check that bills.refresh_state has a
--    row for us. A sync that exits 3 only means that bills wait for a retry. When the
--    same bill has failed twice, check that its failed_at moved the second time.
--
-- To undo it, let no other federal refresh start until the end. The stored date is
-- already past the waiting bills, so dropping the table first would lose them.
-- 1. Fetch every bill in bills.federal_misses with bills= runs of the workflow, and
--    congress= for an earlier Congress. Delete the row of a bill that never loads.
-- 2. Let one ordinary run finish, and go back to step 1 if its sync exits 3. Without the
--    stored date, the next run starts at the newest last_scraped_at, which step 1 moved.
-- 3. Run this. An old date left behind would be used if this file came back.
--      begin;
--      drop table bills.federal_misses;
--      drop function bills.stamp_federal_miss();
--      drop function bills.federal_clock();
--      delete from bills.refresh_state where jurisdiction = 'us';
--      commit;

begin;
set local lock_timeout = '2s';
set local statement_timeout = '60s';

create table if not exists bills.federal_misses (
  session_name  text not null,
  bill_id       text not null,
  failed_at     timestamptz not null,
  primary key (session_name, bill_id)
);

-- Both times come from this database, because the scrapers' clocks can differ:
-- a save stamps its rows, and a run asks federal_clock before it reads anything.
create or replace function bills.stamp_federal_miss() returns trigger
language plpgsql set search_path = '' as $$ begin
  new.failed_at := clock_timestamp();
  return new;
end $$;
create or replace trigger stamp_federal_miss before insert or update on bills.federal_misses
  for each row execute function bills.stamp_federal_miss();
create or replace function bills.federal_clock() returns table (began_at timestamptz)
language sql stable set search_path = '' as 'select now()';

do $$ begin
  if not exists (select from pg_policies where schemaname = 'bills'
                 and tablename = 'federal_misses' and policyname = 'Public read') then
    create policy "Public read" on bills.federal_misses
      for select to anon, authenticated using (true);
  end if;
end $$;
alter table bills.federal_misses enable row level security;

grant select on bills.federal_misses to anon, authenticated;
grant all    on bills.federal_misses to service_role;

commit;
