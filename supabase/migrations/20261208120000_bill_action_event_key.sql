-- Reject exact event duplicates on a bill.
--
-- The key is bill, moment and text hash. It leaves snapshots with different
-- dates eligible to coexist. It hashes the text because action text can outgrow
-- a btree entry.
--
-- The manual cleanup builds this index on the replacement table. If the index
-- is absent, the migration uses the estimated row count as a guard before
-- attempting to build it, and counts up to the guard when the table has no
-- estimate yet. Event duplicates would prevent the index from building.

do $$
begin
  if to_regclass('bills.bill_actions_event_key') is not null then
    return;
  end if;
  -- reltuples is -1 until the table is first analyzed.
  if (select case when reltuples >= 0 then reltuples
                  else (select count(*) from (select from bills.bill_actions limit 5000001) as some_rows)
             end
        from pg_class where oid = 'bills.bill_actions'::regclass) > 5000000 then
    raise exception 'bills.bill_actions exceeds the estimated size guard: run supabase/manual/bill_action_cleanup.py first';
  end if;
  create unique index bill_actions_event_key
    on bills.bill_actions (bill_id, occurred_at, md5(action_text));
end
$$;
