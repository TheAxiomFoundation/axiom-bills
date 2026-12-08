-- Reject exact event duplicates on a bill.
--
-- The key is bill, moment and text hash. It leaves snapshots with different
-- dates eligible to coexist. It hashes the text because action text can outgrow
-- a btree entry.
--
-- The manual cleanup builds this index on the replacement table. An index
-- already holding the name must be that key, valid and immediate, or the
-- migration fails. If the index is absent, the migration uses the estimated
-- row count as a guard before attempting to build it, and counts up to the
-- guard when the table has no estimate yet. The setting
-- axiom_bills.event_key_row_guard lowers or raises the guard of 5,000,000
-- rows. Exact event duplicates would prevent the index from building.

do $$
declare
  existing constant regclass := to_regclass('bills.bill_actions_event_key');
  guard constant bigint := coalesce(
    nullif(current_setting('axiom_bills.event_key_row_guard', true), '')::bigint, 5000000);
begin
  if existing is not null then
    if not exists (
      select from pg_index i
       where i.indexrelid = existing and i.indrelid = 'bills.bill_actions'::regclass
         and i.indisunique and i.indisvalid and i.indisready and i.indislive and i.indimmediate
         and i.indpred is null
         and pg_get_indexdef(i.indexrelid) =
           'CREATE UNIQUE INDEX bill_actions_event_key ON bills.bill_actions USING btree (bill_id, occurred_at, md5(action_text))'
    ) then
      raise exception 'bills.bill_actions_event_key exists but is not a valid unique key on (bill_id, occurred_at, md5(action_text)): drop it and run this migration again';
    end if;
    return;
  end if;
  -- reltuples is -1 until the table is first analyzed.
  if (select case when reltuples >= 0 then reltuples
                  else (select count(*) from (select from bills.bill_actions limit guard + 1) as some_rows)
             end
        from pg_class where oid = 'bills.bill_actions'::regclass) > guard then
    raise exception 'bills.bill_actions exceeds the size guard of % rows: run supabase/manual/bill_action_cleanup.py first', guard;
  end if;
  create unique index bill_actions_event_key
    on bills.bill_actions (bill_id, occurred_at, md5(action_text));
end
$$;
