-- Track scraper implementation per jurisdiction.
--   full     — scraper is implemented
--   stub     — file shape exists, status patterns done, scrape() returns []
--   planned  — listed in the roadmap, no code yet
--
-- The dashboard uses stored bills and scrape timestamps for ingestion status.

ALTER TABLE jurisdictions
  ADD COLUMN coverage TEXT NOT NULL DEFAULT 'planned'
  CHECK (coverage IN ('full', 'stub', 'planned'));

UPDATE jurisdictions SET coverage = 'full' WHERE code IN ('us', 'us-al', 'us-ak', 'us-ny', 'us-co', 'us-de', 'us-fl', 'us-id', 'us-ks', 'us-ma', 'us-md', 'us-mn', 'us-nc', 'us-nd', 'us-ne', 'us-oh', 'us-or', 'us-ri', 'us-sd', 'us-ut', 'us-wi', 'us-wy');
