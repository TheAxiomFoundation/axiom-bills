-- Local provenance for choosing legislative text from collected documents.
CREATE TABLE IF NOT EXISTS bill_version_document_roles (
  version_id   TEXT PRIMARY KEY REFERENCES bill_versions(id) ON DELETE CASCADE,
  is_bill_text INTEGER NOT NULL CHECK (is_bill_text IN (0, 1))
);
