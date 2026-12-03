-- Keep the alternate time a previous parser could have assigned to an action.
CREATE TABLE IF NOT EXISTS bill_action_legacy_times (
  bill_id             TEXT NOT NULL,
  fingerprint         TEXT NOT NULL,
  legacy_occurred_at  TEXT NOT NULL,
  PRIMARY KEY (bill_id, fingerprint),
  FOREIGN KEY (bill_id, fingerprint) REFERENCES bill_actions (bill_id, fingerprint)
    ON DELETE CASCADE
);
