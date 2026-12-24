-- Federal bills a refresh couldn't fetch, and when each last failed. A run deletes a
-- row only if the run began after that, so it can't erase a newer failure.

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
