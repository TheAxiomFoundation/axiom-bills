import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from axiom_bills._common import db as bill_db
from axiom_bills._common.models import Bill, BillVersion, Chamber, ScrapeResult, Session

MIGRATE = Path(__file__).resolve().parents[3] / "db" / "migrate.py"
INITIAL_MIGRATION = MIGRATE.with_name("migrations") / "001_init.sql"


@pytest.fixture
def legacy_db(tmp_path):
    db_path = tmp_path / "legacy.sqlite"
    with closing(sqlite3.connect(db_path)) as db:
        db.executescript(INITIAL_MIGRATION.read_text(encoding="utf-8"))
        # Recreate the schema shape from before coverage and kind were added.
        db.executescript("""
            ALTER TABLE jurisdictions DROP COLUMN coverage;
            DROP INDEX idx_bills_kind;
            ALTER TABLE bills DROP COLUMN kind;

            UPDATE jurisdictions SET name = 'Legacy Arkansas' WHERE code = 'us-ar';
            INSERT INTO sessions (id, jurisdiction, name)
            VALUES ('legacy-session', 'us-ar', 'Legacy session');
            INSERT INTO bills (id, jurisdiction, session_id, chamber, number, title,
                               source_url, last_scraped_at)
            VALUES ('legacy-bill', 'us-ar', 'legacy-session', 'lower', 'HB 1',
                    'Legacy bill', 'https://example.invalid/bill', '2000-01-02');
            INSERT INTO bill_actions (id, bill_id, occurred_at, action_text, fingerprint)
            VALUES ('legacy-action', 'legacy-bill', '2000-01-01', 'Introduced', 'legacy-action');
        """)
    return db_path


def test_sqlite_migrations_match_scraper_registry(tmp_path):
    pytest.importorskip("selectolax", reason="The scraper CLI registry requires selectolax")
    from axiom_bills.cli import REGISTRY

    db_path = tmp_path / "bills.sqlite"
    for _ in range(2):
        subprocess.run([sys.executable, str(MIGRATE), str(db_path)], check=True)
        with closing(sqlite3.connect(db_path)) as db:
            coverage = dict(db.execute("SELECT code, coverage FROM jurisdictions"))

        missing_or_uncovered = {
            code: coverage.get(code) for code in REGISTRY
            if coverage.get(code) != "full"
        }
        unexpected_full = {
            code for code, value in coverage.items()
            if value == "full" and code not in REGISTRY
        }
        assert not missing_or_uncovered
        assert not unexpected_full


def test_sqlite_legacy_migration_preserves_rows(legacy_db):
    historical_rows = """
        SELECT j.name, s.id, s.name, b.id, b.number, b.title, b.last_scraped_at,
               a.id, a.occurred_at, a.action_text, a.fingerprint
        FROM jurisdictions j
        JOIN sessions s ON s.jurisdiction = j.code
        JOIN bills b ON b.jurisdiction = j.code AND b.session_id = s.id
        JOIN bill_actions a ON a.bill_id = b.id
        WHERE b.id = 'legacy-bill'
    """
    with closing(sqlite3.connect(legacy_db)) as db:
        before = db.execute(historical_rows).fetchall()
        assert len(before) == 1

    subprocess.run([sys.executable, str(MIGRATE), str(legacy_db)], check=True)

    with closing(sqlite3.connect(legacy_db)) as db:
        assert db.execute(historical_rows).fetchall() == before
        coverage = db.execute("SELECT coverage FROM jurisdictions WHERE code = 'us-ar'").fetchone()
        kind = db.execute("SELECT kind FROM bills WHERE id = 'legacy-bill'").fetchone()
        assert coverage == ("full",)
        assert kind == ("substantive",)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_sqlite_failed_migration_rolls_back_schema_and_rows(tmp_path, legacy_db):
    migrate = tmp_path / MIGRATE.name
    shutil.copyfile(MIGRATE, migrate)
    migrations = tmp_path / "migrations"
    shutil.copytree(INITIAL_MIGRATION.parent, migrations)
    (migrations / INITIAL_MIGRATION.name).write_text(
        INITIAL_MIGRATION.read_text(encoding="utf-8") + """
        CREATE TABLE rollback_probe (id INTEGER PRIMARY KEY);
        UPDATE bills SET title = 'Unexpected rewrite' WHERE id = 'legacy-bill';
        ALTER TABLE bills ADD COLUMN chamber TEXT;
        """,
        encoding="utf-8",
    )
    with closing(sqlite3.connect(legacy_db)) as db:
        assert db.execute("PRAGMA journal_mode = DELETE").fetchone() == ("delete",)
        before = list(db.iterdump())

    result = subprocess.run(
        [sys.executable, str(migrate), str(legacy_db)],
        capture_output=True, text=True, check=False,
    )

    assert result.returncode == 1, result.stderr
    assert "001_init.sql: duplicate column name: chamber" in result.stderr
    with closing(sqlite3.connect(legacy_db)) as db:
        assert list(db.iterdump()) == before
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)


@pytest.mark.parametrize(
    "stored_tables",
    [
        (),
        ("dc_document_roles", "dc_cached_text_roles"),
        ("dc_document_roles", "dc_cached_text_roles", "dc_version_alternates"),
    ],
    ids=["base-sqlite", "roles-only", "roles-and-alternates"],
)
def test_dc_scrape_records_current_urls_on_stored_schemas(tmp_path, stored_tables):
    db_path = str(tmp_path / "dc.sqlite")
    with closing(sqlite3.connect(db_path)) as db:
        for filename in ("001_init.sql", "004_encodings_and_citations.sql"):
            db.executescript(INITIAL_MIGRATION.with_name(filename).read_text(encoding="utf-8"))

    older = "https://lims.dccouncil.gov/downloads/LIMS/123/Signed_Act/older.pdf"
    alternate = "https://lims.dccouncil.gov/downloads/LIMS/123/Signed_Act/alternate.pdf"
    current = "https://lims.dccouncil.gov/downloads/LIMS/123/Signed_Act/current.pdf?Id=1"
    session = Session(name="Test session")
    bill = Bill(
        jurisdiction="us-dc", session_name=session.name, chamber=Chamber.LOWER,
        number="B26-0001", source_url="https://lims.dccouncil.gov/Legislation/B26-0001",
        versions=[
            BillVersion(label="SignedEnacted", source_url=url, format="pdf", document_role="signed_act")
            for url in (alternate, older)
        ],
    )
    result = ScrapeResult(jurisdiction=bill.jurisdiction, session=session, bills=[bill])
    bill_db.write(result, db_path)

    with bill_db.connect(db_path) as db:
        # Recreate each historical table shape with a representative and an
        # alternate from the prior scrape wherever that shape retained them.
        for table in ("dc_latest_text_fetches", "dc_current_versions", "dc_document_roles", "dc_cached_text_roles",
                      "dc_version_alternates"):
            if table not in stored_tables:
                db.execute(f"DROP TABLE IF EXISTS {table}")

    bill.versions = [
        BillVersion(
            label=label, source_url=f"{current}#{fragment}", format="pdf",
            document_role="signed_act",
        )
        for label, fragment in (("legislation text", "page=1"), ("Act", "page=2"))
    ]
    bill_db.write(result, db_path)
    bill_db.write(result, db_path)
    with bill_db.connect(db_path) as db:
        assert [row[0] for row in db.execute("SELECT source_url FROM dc_current_versions")] == [current]
        assert older in {row[0] for row in db.execute("SELECT source_url FROM bill_versions")}
        if "dc_version_alternates" in stored_tables:
            assert alternate in {row[0] for row in db.execute("SELECT source_url FROM dc_version_alternates")}
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []

    bill.versions = []
    bill_db.write(result, db_path)
    with bill_db.connect(db_path) as db:
        assert db.execute("SELECT source_url FROM dc_current_versions").fetchall() == []
        assert older in {row[0] for row in db.execute("SELECT source_url FROM bill_versions")}
