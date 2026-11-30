import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

from axiom_bills.cli import REGISTRY

MIGRATE = Path(__file__).resolve().parents[3] / "db" / "migrate.py"


def test_sqlite_migrations_match_scraper_registry(tmp_path):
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
