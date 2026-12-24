-- The bills the last federal scrape tried, for sync-supabase to settle with the
-- list of missed bills in Supabase. began_at is when that scrape began; failed_at
-- and reason are null for a success.
CREATE TABLE IF NOT EXISTS federal_attempts (
  session_name  TEXT NOT NULL,
  bill_id       TEXT NOT NULL,
  began_at      TEXT NOT NULL,
  failed_at     TEXT,
  reason        TEXT,
  PRIMARY KEY (session_name, bill_id)
);
