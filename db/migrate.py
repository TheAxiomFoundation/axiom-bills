"""Replay SQLite migrations with one schema and row transaction per file."""

import sqlite3
import sys
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

MIGRATIONS = Path(__file__).with_name("migrations")

# These historical ALTERs can hit columns added by 001 or by an earlier run
# of this chain. A duplicate in a future migration is an error.
KNOWN_COLUMNS = {
    "002_jurisdiction_coverage.sql": ("coverage",),
    "003_bill_kind.sql": ("kind",),
    "008_rule_variant_provenance.sql": ("proposed_by", "proposed_model"),
    "056_variant_source_tracking.sql": (
        "source_ops_fingerprint", "source_text_sha256", "diffs",
    ),
    "057_bill_touch_flags.sql": ("touches_corpus", "touches_rulespec"),
    "058_needs_new_encoding.sql": ("needs_new_encoding",),
    "062_variant_legacy_fingerprint.sql": ("legacy_ops_fingerprint",),
}


def statements(path: Path) -> Iterator[str]:
    sql = path.read_text(encoding="utf-8")
    start = 0
    for end, char in enumerate(sql, 1):
        if char == ";" and sqlite3.complete_statement(sql[start:end]):
            yield sql[start:end]
            start = end
    if sql[start:].strip():
        yield sql[start:]


def authorize_runner(_action: int, *_args: str | None) -> int:
    return sqlite3.SQLITE_OK


def apply_statement(db: sqlite3.Connection, path: Path, statement: str) -> None:
    denied_transaction_control = False

    def authorize_migration(action: int, *_args: str | None) -> int:
        nonlocal denied_transaction_control
        if action in (sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT):
            denied_transaction_control = True
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    # Restrict file SQL while leaving the runner free to begin, commit or roll back.
    db.set_authorizer(authorize_migration)
    try:
        db.execute(statement)
    except sqlite3.Error as exc:
        known_duplicates = {
            f"duplicate column name: {column}"
            for column in KNOWN_COLUMNS.get(path.name, ())
        }
        message = str(exc)
        if message in known_duplicates:
            return
        if denied_transaction_control:
            message = "migration files cannot control transactions or savepoints"
        raise SystemExit(f"{path.name}: {message}\n{statement.strip()}") from exc
    finally:
        # Python 3.10 needs a callable to restore authorization.
        db.set_authorizer(authorize_runner)


def prepare_legacy_schema(db: sqlite3.Connection) -> None:
    # The original 001 lacked these columns. Apply the historical ALTERs
    # before 001 seeds coverage and creates the kind index on that schema.
    for table, column, filename in (
        ("jurisdictions", "coverage", "002_jurisdiction_coverage.sql"),
        ("bills", "kind", "003_bill_kind.sql"),
    ):
        columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        if columns and column not in columns:
            path = MIGRATIONS / filename
            apply_statement(db, path, next(statements(path)))


def migrate(db_path: str) -> None:
    with closing(sqlite3.connect(db_path, isolation_level=None)) as db:
        for path in sorted(MIGRATIONS.glob("*.sql")):
            print(f"Applying {path.name}", flush=True)
            pending = statements(path)
            is_initial = path.name == "001_init.sql"
            if is_initial:
                # Enable foreign keys and switch to WAL before the transaction.
                # Rolling back the file's schema and row changes leaves WAL in effect.
                for _ in range(2):
                    apply_statement(db, path, next(pending))

            with db:
                db.execute("BEGIN IMMEDIATE")
                if is_initial:
                    prepare_legacy_schema(db)
                for statement in pending:
                    apply_statement(db, path, statement)


if __name__ == "__main__":
    migrate(sys.argv[1])
