-- Federal bills a refresh couldn't fetch, and when each last failed. A run deletes a
-- row only if the run began after that, so it can't erase a newer failure.

begin;
set local lock_timeout = '2s';
set local statement_timeout = '60s';

create table if not exists bills.federal_misses (
  session_name  text not null,
  bill_id       text not null,          -- as Congress.gov has it: 'hr/7024'
  failed_at     timestamptz not null,
  primary key (session_name, bill_id)
);

-- PostgREST's upsert always takes the new value, so keep the later time here.
create or replace function bills.keep_latest_failure() returns trigger
language plpgsql set search_path = '' as $$ begin
  new.failed_at := greatest(new.failed_at, old.failed_at);
  return new;
end $$;
create or replace trigger keep_latest_failure before update on bills.federal_misses
  for each row execute function bills.keep_latest_failure();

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
