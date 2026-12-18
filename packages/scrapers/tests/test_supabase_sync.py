from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, timedelta
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory

import httpx
import pytest
from axiom_bills._common import supabase_sync
from axiom_bills._common.db import connect, write_streaming
from hypothesis import example, given, settings
from hypothesis import strategies as st

from . import test_text_fetcher_fallback
from .new_york_fakes import FakeOpenLeg, install, make_db, scraper_for

remote_tables = test_text_fetcher_fallback.remote_tables


@pytest.fixture
def ny_result():
    with pytest.MonkeyPatch.context() as mp:
        install(mp, FakeOpenLeg(print_nos=["S1"]))
        with closing(scraper_for()) as scraper:
            return scraper.scrape()


@pytest.mark.parametrize("legacy", [False, True])
def test_two_fresh_dispatches_reuse_the_remote_action(tmp_path, remote_tables, ny_result, legacy):
    template = make_db(tmp_path)

    @settings(deadline=None, max_examples=10)
    @example(day=8, text="REFERRED TO FINANCE", new_events=False)
    @example(day=8, text="REFERRED TO FINANCE", new_events=True)
    @given(day=st.integers(1, 28), text=st.text(min_size=1, max_size=40), new_events=st.booleans())
    def replay(day, text, new_events):
        remote_tables.clear()
        [bill] = ny_result.model_copy(deep=True).bills
        [action] = bill.actions
        action.occurred_at = action.occurred_at.replace(day=day)
        action.action_text = text

        local_ids, fingerprints = set(), set()
        for dispatch in range(2):
            if dispatch and new_events:
                bill.actions.extend([
                    action.model_copy(update={"action_text": text + "A"}),
                    action.model_copy(update={"occurred_at": action.occurred_at + timedelta(days=1)}),
                ])
            with TemporaryDirectory(dir=tmp_path) as folder:
                db = copyfile(template, Path(folder) / "runner.sqlite")
                write_streaming("us-ny", ny_result.session, iter([bill]), db_path=db)
                with connect(db) as conn:
                    row = conn.execute("SELECT * FROM bill_actions ORDER BY rowid").fetchone()
                    local_ids.add(row["bill_id"])
                    fingerprints.add(row["fingerprint"])
                supabase_sync.sync(db)

            actions = remote_tables["bill_actions"]
            if dispatch == 0:
                [row] = actions.values()
                if legacy:
                    # Simulate an existing pre-upgrade row and Postgres timestamptz.
                    actions.clear()
                    row["fingerprint"] = "old-local-id-hash"
                    row["occurred_at"] = action.occurred_at.astimezone(UTC).isoformat()
                    actions[row["bill_id"], row["fingerprint"]] = row
                first_id = row["id"]

        assert len(local_ids) == 2
        assert len(remote_tables["bills"]) == 1
        assert len(actions) == (3 if new_events else 1)
        assert first_id in {row["id"] for row in actions.values()}
        assert len(fingerprints) == 1

    replay()


def test_replaying_a_legacy_local_action_keeps_its_id(tmp_path, ny_result):
    db = make_db(tmp_path)
    write_streaming("us-ny", ny_result.session, iter(ny_result.bills), db_path=db)
    with connect(db) as conn:
        conn.execute("UPDATE bill_actions SET fingerprint='old-local-id-hash'")
        original = conn.execute("SELECT id FROM bill_actions").fetchone()[0]

    counts = write_streaming("us-ny", ny_result.session, iter(ny_result.bills), db_path=db)

    assert counts["actions_new"] == 0
    with connect(db) as conn:
        assert [r["id"] for r in conn.execute("SELECT id FROM bill_actions")] == [original]


class _Resp:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


def test_send_with_retry_retries_timeout_then_succeeds(monkeypatch) -> None:
    monkeypatch.setattr(supabase_sync.time, "sleep", lambda _s: None)
    calls = {"n": 0}

    def send():
        calls["n"] += 1
        if calls["n"] < 3:
            raise httpx.ReadTimeout("timed out")
        return _Resp(200)

    resp = supabase_sync._send_with_retry(send, what="write bills", base_delay=0)
    assert resp.status_code == 200
    assert calls["n"] == 3


def test_send_with_retry_retries_transient_5xx(monkeypatch) -> None:
    monkeypatch.setattr(supabase_sync.time, "sleep", lambda _s: None)
    codes = iter([503, 504, 200])

    resp = supabase_sync._send_with_retry(
        lambda: _Resp(next(codes)), what="write bills", base_delay=0
    )
    assert resp.status_code == 200


def test_send_with_retry_gives_up_and_raises(monkeypatch) -> None:
    monkeypatch.setattr(supabase_sync.time, "sleep", lambda _s: None)

    def send():
        raise httpx.ReadTimeout("timed out")

    with pytest.raises(httpx.ReadTimeout):
        supabase_sync._send_with_retry(send, what="write bills", attempts=3, base_delay=0)


def test_action_lookup_redacts_terminal_request_errors(monkeypatch) -> None:
    monkeypatch.setattr(supabase_sync, "SUPABASE_KEY", "synthetic-test-value")
    monkeypatch.setattr(supabase_sync.time, "sleep", lambda _s: None)

    def fail(request):
        raise httpx.ReadTimeout(f"timeout for {supabase_sync.SUPABASE_KEY}", request=request)

    with (
        httpx.Client(base_url="https://example.invalid", transport=httpx.MockTransport(fail)) as client,
        pytest.raises(httpx.ReadTimeout) as caught,
    ):
        supabase_sync._remote_rows_by_in(
            client, "bill_actions", select="id", column="bill_id", values=["b1"],
        )
    redacted = str(caught.value) == "timeout for [redacted]"
    assert redacted


def test_send_with_retry_does_not_retry_4xx(monkeypatch) -> None:
    monkeypatch.setattr(supabase_sync.time, "sleep", lambda _s: None)
    calls = {"n": 0}

    def send():
        calls["n"] += 1
        return _Resp(400)

    resp = supabase_sync._send_with_retry(send, what="write bills", base_delay=0)
    assert resp.status_code == 400
    assert calls["n"] == 1  # 400 is a real error, fail fast


def test_tolerate_missing_table_skips_undefined_remote_relation(capsys) -> None:
    # The newer tables ship as manually-pasted supabase migrations; a
    # project that hasn't applied them yet must get a warning naming the
    # migration file, not a failed nightly sync.
    def step():
        raise RuntimeError(
            "Supabase write to encoding_graphs failed (404): "
            '{"code":"PGRST205","message":"Could not find the table '
            "'bills.encoding_graphs' in the schema cache\"}"
        )

    written = supabase_sync._tolerate_missing_table(
        step,
        table="encoding_graphs",
        migration="20260721000000_encoding_graphs.sql",
    )
    assert written == 0
    err = capsys.readouterr().err
    assert "encoding_graphs" in err
    assert "supabase/migrations/20260721000000_encoding_graphs.sql" in err


def test_tolerate_missing_table_reraises_other_errors() -> None:
    def step():
        raise RuntimeError("Supabase write to encode_queue failed (500): boom")

    with pytest.raises(RuntimeError, match="boom"):
        supabase_sync._tolerate_missing_table(
            step,
            table="encode_queue",
            migration="20260721130000_encode_queue.sql",
        )


def test_remote_bill_ids_looks_up_by_jurisdiction_only(monkeypatch) -> None:
    # Must query by the indexed `jurisdiction` column, never the unindexed
    # `session_id` (which seq-scanned and timed out as the table grew).
    calls: list[str] = []

    def fake_remote_rows_by_in(client, table, *, select, column, values, chunk=100):
        calls.append(column)
        return [
            {
                "id": "remote-bill-id",
                "jurisdiction": "us-ok",
                "session_id": "remote-session-id",
                "chamber": "joint",
                "number": "HCR 1001",
            }
        ]

    monkeypatch.setattr(supabase_sync, "_remote_rows_by_in", fake_remote_rows_by_in)

    rows = [
        {
            "id": "local-bill-id",
            "jurisdiction": "us-ok",
            "session_id": "remote-session-id",
            "chamber": "joint",
            "number": "HCR 1001",
        }
    ]

    assert supabase_sync._remote_bill_ids(object(), rows) == {
        "local-bill-id": "remote-bill-id"
    }
    assert calls == ["jurisdiction"]  # single, indexed lookup


def test_remote_bill_ids_falls_back_on_session_rekey(monkeypatch) -> None:
    # Remote session_id differs from local — exact key misses, so fall back to
    # the unambiguous (jurisdiction, chamber, number) match.
    def fake_remote_rows_by_in(client, table, *, select, column, values, chunk=100):
        return [
            {
                "id": "remote-bill-id",
                "jurisdiction": "us-ok",
                "session_id": "remote-session-NEW",
                "chamber": "joint",
                "number": "HCR 1001",
            }
        ]

    monkeypatch.setattr(supabase_sync, "_remote_rows_by_in", fake_remote_rows_by_in)

    rows = [
        {
            "id": "local-bill-id",
            "jurisdiction": "us-ok",
            "session_id": "local-session-OLD",
            "chamber": "joint",
            "number": "HCR 1001",
        }
    ]

    assert supabase_sync._remote_bill_ids(object(), rows) == {
        "local-bill-id": "remote-bill-id"
    }


def test_remote_bill_ids_does_not_fall_back_to_ambiguous_bill_number(monkeypatch) -> None:
    def fake_remote_rows_by_in(client, table, *, select, column, values, chunk=100):
        if column == "session_id":
            return []
        return [
            {
                "id": "remote-bill-id-1",
                "jurisdiction": "us-ok",
                "session_id": "remote-session-id-1",
                "chamber": "joint",
                "number": "HCR 1001",
            },
            {
                "id": "remote-bill-id-2",
                "jurisdiction": "us-ok",
                "session_id": "remote-session-id-2",
                "chamber": "joint",
                "number": "HCR 1001",
            },
        ]

    monkeypatch.setattr(supabase_sync, "_remote_rows_by_in", fake_remote_rows_by_in)

    rows = [
        {
            "id": "local-bill-id",
            "jurisdiction": "us-ok",
            "session_id": "remote-session-id",
            "chamber": "joint",
            "number": "HCR 1001",
        }
    ]

    assert supabase_sync._remote_bill_ids(object(), rows) == {
        "local-bill-id": "local-bill-id"
    }


def test_federal_fallback_ranks_by_origin_chamber() -> None:
    # Include missing and unrecognized origins alongside both chambers.
    with closing(sqlite3.connect(":memory:")) as local:
        local.row_factory = sqlite3.Row
        local.executescript("""
            CREATE TABLE bills (id, jurisdiction, chamber, diffs);
            INSERT INTO bills VALUES
                ('hr1', 'us', 'lower', '{}'), ('s1', 'us', 'upper', '{}'),
                ('missing', 'us', NULL, '{}'), ('unknown', 'us', 'unknown', '{}');
            CREATE TABLE bill_texts (bill_id, version_label);
            INSERT INTO bill_texts SELECT id, 'Reported in Senate' FROM bills;
            INSERT INTO bill_texts SELECT id, 'Engrossed in House' FROM bills;
        """)
        bills = [dict(row, diffs={}) for row in local.execute("SELECT * FROM bills")]

        ranks = supabase_sync._federal_fallback_ranks(local, bills)

    assert ranks == {"hr1": 65, "s1": 60, "missing": 60, "unknown": 60}


def test_remote_rows_by_in_orders_by_filter_column_not_id(monkeypatch) -> None:
    # Regression: ordering child lookups by id.asc let Postgres walk the id PK
    # index filtering `bill_id in (...)` row-by-row, which grew into a 57014
    # statement timeout on bill_actions. The query must lead its order with the
    # filter column so the planner uses the index that already covers it,
    # falling back to id only as a stable-pagination tiebreak.
    seen: list[dict] = []

    class _FakeResp:
        status_code = 200

        @staticmethod
        def json():
            return []  # empty page short-circuits pagination

    class _FakeClient:
        def get(self, path, params, headers):
            seen.append(params)
            return _FakeResp()

    supabase_sync._remote_rows_by_in(
        _FakeClient(),
        "bill_actions",
        select="id,bill_id,fingerprint",
        column="bill_id",
        values=["b1", "b2", "b3"],
    )

    assert seen, "expected at least one query"
    assert seen[0]["order"] == "bill_id.asc,id.asc"
