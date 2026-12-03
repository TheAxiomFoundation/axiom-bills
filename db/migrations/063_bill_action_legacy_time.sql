-- Keep source evidence for matching an action's time under a previous parser.
ALTER TABLE bill_actions ADD COLUMN legacy_occurred_at TEXT;
