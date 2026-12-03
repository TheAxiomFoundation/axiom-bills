import sqlite3
from contextlib import closing
from pathlib import Path

from hypothesis import given
from hypothesis import strategies as st


MIGRATIONS = Path(__file__).resolve().parents[3] / "db" / "migrations"


@given(action_text=st.one_of(st.none(), st.text(min_size=1)))
def test_bill_action_migration_replays_without_changing_existing_data(action_text):
    initial = (MIGRATIONS / "001_init.sql").read_text(encoding="utf-8")
    migration = (MIGRATIONS / "063_bill_action_legacy_time.sql").read_text(encoding="utf-8")
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript(initial)
        if action_text is not None:
            conn.executescript("""
                INSERT INTO sessions (id, jurisdiction, name)
                VALUES ('session', 'us-md', 'Session');
                INSERT INTO bills (id, jurisdiction, session_id, chamber, number, source_url)
                VALUES ('bill', 'us-md', 'session', 'lower', 'HB 1', 'https://example.invalid');
            """)
            conn.execute("""
                INSERT INTO bill_actions (id, bill_id, occurred_at, action_text, fingerprint)
                VALUES ('action', 'bill', '2026-03-03T05:00:00+00:00', ?, 'fingerprint')
            """, (action_text,))
        query = "SELECT id, bill_id, occurred_at, action_text, fingerprint FROM bill_actions"
        before = conn.execute(query).fetchall()
        conn.executescript(migration)
        conn.executescript(migration)
        assert conn.execute(query).fetchall() == before

        if action_text is not None:
            conn.execute("""
                INSERT INTO bill_action_legacy_times (bill_id, fingerprint, legacy_occurred_at)
                VALUES ('bill', 'fingerprint', '2026-03-03T00:00:00+00:00')
            """)
            conn.executescript(migration)
            assert conn.execute("SELECT * FROM bill_action_legacy_times").fetchall() == [
                ("bill", "fingerprint", "2026-03-03T00:00:00+00:00"),
            ]
            assert conn.execute(query).fetchall() == before
