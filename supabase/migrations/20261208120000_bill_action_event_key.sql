-- Reject exact event duplicates on a bill.
--
-- The key is bill, moment, text hash and chamber, and no chamber counts as one,
-- since both chambers can pass a bill on one day. It leaves snapshots with
-- different dates eligible to coexist. It hashes the text because action text can
-- outgrow a btree entry.
--
-- The manual cleanup builds this index on the replacement table. An index
-- already holding the name must be that key, valid and immediate, or the
-- migration fails; when it is, the migration ends there, whatever the guard
-- setting holds. Only when it has to build the index does the migration check
-- the table's size: it uses the estimated row count, and when the table has no
-- estimate yet it counts rows, stopping one past the guard. The setting
-- axiom_bills.event_key_row_guard lowers or raises the guard of 5,000,000 rows.
-- A table that still holds copies of an event can't take the key: the migration
-- then fails, names the cleanup and shows the first event it met twice.

do $$
declare
  existing constant regclass := to_regclass('bills.bill_actions_event_key');
  setting constant text := current_setting('axiom_bills.event_key_row_guard', true);
  guard bigint;
  estimate real;
  too_big boolean;
  copy_found text;
begin
  if existing is not null then
    if not exists (
      select from pg_index i
       where i.indexrelid = existing and i.indrelid = 'bills.bill_actions'::regclass
         and i.indisunique and i.indisvalid and i.indisready and i.indislive and i.indimmediate
         and i.indpred is null
         and pg_get_indexdef(i.indexrelid) =
           'CREATE UNIQUE INDEX bill_actions_event_key ON bills.bill_actions USING btree (bill_id, occurred_at, md5(action_text), chamber) NULLS NOT DISTINCT'
    ) then
      raise exception 'bills.bill_actions_event_key exists but is not a valid unique key on (bill_id, occurred_at, md5(action_text), chamber) with nulls not distinct: drop it and run this migration again';
    end if;
    return;
  end if;
  guard := coalesce(nullif(setting, '')::bigint, 5000000);
  if guard not between 0 and 9223372036854775806 then
    raise exception 'axiom_bills.event_key_row_guard must be between 0 and 9223372036854775806 rows';
  end if;
  -- reltuples is -1 until the table is first analyzed. The estimate is a real
  -- and the count a bigint, so each branch compares on its own: a real would
  -- round a count above 2^24. The estimate's ceiling compares exactly as a
  -- bigint, since a double would round a guard above 2^53; any estimate from
  -- 2^63 up exceeds every guard.
  estimate := (select reltuples from pg_class where oid = 'bills.bill_actions'::regclass);
  if estimate >= 0 then
    too_big := case when estimate >= 9223372036854775808::double precision then true
                    else ceil(estimate)::bigint > guard end;
  else
    too_big := (select count(*) from (select from bills.bill_actions limit guard + 1) as some_rows) > guard;
  end if;
  if too_big then
    raise exception 'bills.bill_actions exceeds the size guard of % rows: run supabase/manual/bill_action_cleanup.py first', guard;
  end if;
  create unique index bill_actions_event_key
    on bills.bill_actions (bill_id, occurred_at, md5(action_text), chamber) nulls not distinct;
exception when unique_violation then
  get stacked diagnostics copy_found = pg_exception_detail;
  raise exception 'bills.bill_actions holds more than one row for an event: run supabase/manual/bill_action_cleanup.py first'
    using errcode = 'unique_violation', detail = copy_found;
end
$$;
