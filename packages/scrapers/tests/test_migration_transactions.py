import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

MIGRATE = Path(__file__).resolve().parents[3] / "db" / "migrate.py"


@pytest.fixture
def runner(tmp_path):
    script = tmp_path / MIGRATE.name
    shutil.copyfile(MIGRATE, script)
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    database = tmp_path / "test.sqlite"

    def run():
        return subprocess.run(
            [sys.executable, str(script), str(database)],
            capture_output=True, text=True, check=False,
        )

    return migrations, database, run


@pytest.mark.parametrize("command", [
    "BEGIN IMMEDIATE",
    "/* before */ CoMmIt /* after */ TRANSACTION",
    "-- comment\nEnD",
    "ROLLBACK TRANSACTION",
    'SAVEPOINT "first"',
    'RELEASE SAVEPOINT "first"',
    'RoLlBaCk /* comment */ TO\nSAVEPOINT "first"',
])
def test_rejects_transaction_control_and_rolls_back_file(runner, command):
    migrations, database, run = runner
    (migrations / "010_first.sql").write_text("""
        CREATE TABLE events (value TEXT);
        INSERT INTO events VALUES ('original');
    """, encoding="utf-8")
    (migrations / "011_second.sql").write_text(f"""
        UPDATE events SET value = 'changed';
        INSERT INTO events VALUES ('extra');
        CREATE TABLE probe (id INTEGER);
        {command};
        SELECT * FROM missing_table;
    """, encoding="utf-8")

    result = run()
    assert result.returncode == 1
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT * FROM events").fetchall() == [("original",)]
        probe = db.execute("SELECT name FROM sqlite_schema WHERE name = 'probe'")
        assert probe.fetchone() is None
    assert "011_second.sql: migration files cannot control transactions" in result.stderr
    assert command in result.stderr


def test_rejects_exact_runner_begin_statement(runner):
    migrations, _, run = runner
    # Match the runner's cached SQL exactly, including the missing semicolon.
    (migrations / "010_cached.sql").write_text("BEGIN IMMEDIATE", encoding="utf-8")

    result = run()
    assert result.returncode == 1
    assert result.stderr.strip() == (
        "010_cached.sql: migration files cannot control transactions or savepoints\n"
        "BEGIN IMMEDIATE"
    )


def test_conflict_rolls_back_rows_and_ddl(runner):
    migrations, database, run = runner
    (migrations / "010_first.sql").write_text("""
        CREATE TABLE events (id INTEGER PRIMARY KEY);
        INSERT INTO events VALUES (1);
    """, encoding="utf-8")
    (migrations / "011_conflict.sql").write_text("""
        CREATE TABLE probe (id INTEGER);
        INSERT INTO events VALUES (2);
        INSERT OR ROLLBACK INTO events VALUES (1);
    """, encoding="utf-8")

    result = run()
    assert result.returncode == 1
    assert result.stderr.strip() == (
        "011_conflict.sql: UNIQUE constraint failed: events.id\n"
        "INSERT OR ROLLBACK INTO events VALUES (1);"
    )
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT id FROM events").fetchall() == [(1,)]
        probe = db.execute("SELECT name FROM sqlite_schema WHERE name = 'probe'")
        assert probe.fetchone() is None


def test_commits_successful_file(runner):
    migrations, database, run = runner
    (migrations / "010_success.sql").write_text("""
        CREATE TABLE events (id INTEGER PRIMARY KEY);
        INSERT INTO events VALUES (1);
    """, encoding="utf-8")

    result = run()
    assert result.returncode == 0, result.stderr
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT id FROM events").fetchall() == [(1,)]


def test_rejects_savepoint_during_initial_setup(runner):
    migrations, _, run = runner
    (migrations / "001_init.sql").write_text(
        "PRAGMA foreign_keys = ON; SAVEPOINT setup;", encoding="utf-8",
    )

    result = run()
    assert result.returncode == 1
    assert "001_init.sql: migration files cannot control transactions" in result.stderr


def test_replays_trigger_and_legacy_column_twice(runner):
    migrations, database, run = runner
    (migrations / "000_legacy.sql").write_text(
        "CREATE TABLE IF NOT EXISTS jurisdictions (id INTEGER PRIMARY KEY);",
        encoding="utf-8",
    )
    (migrations / "001_init.sql").write_text("""
        PRAGMA foreign_keys = ON;
        PRAGMA journal_mode = WAL;
        -- COMMIT; END; SAVEPOINT;
        CREATE TABLE IF NOT EXISTS audit ("rollback" TEXT);
        CREATE TRIGGER IF NOT EXISTS log_insert
        AFTER INSERT ON jurisdictions
        BEGIN
            /* BEGIN TRANSACTION; RELEASE; */
            INSERT INTO audit VALUES ('COMMIT; END;');
            INSERT INTO audit VALUES (NEW.coverage);
        END;
        INSERT OR IGNORE INTO jurisdictions (id, coverage)
        VALUES (1, 'full');
    """, encoding="utf-8")
    (migrations / "002_jurisdiction_coverage.sql").write_text(
        "ALTER TABLE jurisdictions ADD COLUMN coverage TEXT;", encoding="utf-8",
    )

    for _ in range(2):
        result = run()
        assert result.returncode == 0, result.stderr
        with closing(sqlite3.connect(database)) as db:
            assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
            assert db.execute("SELECT * FROM audit ORDER BY rowid").fetchall() == [
                ("COMMIT; END;",), ("full",),
            ]
