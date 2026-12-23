from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, timedelta, timezone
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


@pytest.mark.parametrize("offset_minutes", [-300, 330])
def test_naive_action_keeps_id_when_remote_renders_non_utc_timezone(
    tmp_path, remote_tables, ny_result, offset_minutes: int
) -> None:
    """Matching by stored fingerprint preserves action ids under non-UTC DB time zones."""
    template = make_db(tmp_path)
    [bill] = ny_result.model_copy(deep=True).bills
    [action] = bill.actions
    naive_when = action.occurred_at.replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
    action.occurred_at = naive_when
    action.action_text = "REFERRED TO FINANCE"

    with TemporaryDirectory(dir=tmp_path) as folder:
        db1 = copyfile(template, Path(folder) / "runner1.sqlite")
        write_streaming("us-ny", ny_result.session, iter([bill]), db_path=db1)
        supabase_sync.sync(db1)

    actions = remote_tables["bill_actions"]
    [stored] = actions.values()
    first_id = stored["id"]
    stored["ingested_at"] = "2025-01-08T00:00:01Z"
    first_ingested_at = stored["ingested_at"]
    # Simulate Postgres interpreting the naive timestamp in a non-UTC session time zone.
    db_tz = timezone(timedelta(minutes=offset_minutes))
    stored["occurred_at"] = naive_when.replace(tzinfo=db_tz).isoformat()

    # Also add a second naive action whose UTC time coincides with the shifted remote
    # instant of the first action (for -05:00, 00:00-05:00 == 05:00Z); it must insert
    # cleanly rather than hijacking the first row via recomputed fingerprint fallback.
    shifted_same_text = action.model_copy(
        update={"occurred_at": naive_when - timedelta(minutes=offset_minutes)}
    )
    bill_second = bill.model_copy(deep=True)
    bill_second.actions.append(shifted_same_text)

    with TemporaryDirectory(dir=tmp_path) as folder:
        db2 = copyfile(template, Path(folder) / "runner2.sqlite")
        write_streaming("us-ny", ny_result.session, iter([bill_second]), db_path=db2)
        supabase_sync.sync(db2)

    assert len(actions) == 2
    by_fp = {row["fingerprint"]: row for row in actions.values()}
    assert by_fp[stored["fingerprint"]]["id"] == first_id
    assert by_fp[stored["fingerprint"]]["ingested_at"] == first_ingested_at
    assert len({row["id"] for row in actions.values()}) == 2


def test_exact_stored_fingerprint_beats_legacy_duplicate(
    tmp_path, remote_tables, ny_result
) -> None:
    """When remote holds both a legacy row and a current a1: row, sync prefers the a1: row."""
    template = make_db(tmp_path)
    [bill] = ny_result.model_copy(deep=True).bills
    [action] = bill.actions
    naive_when = action.occurred_at.replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
    action.occurred_at = naive_when
    action.action_text = "REFERRED TO FINANCE"

    with TemporaryDirectory(dir=tmp_path) as folder:
        db1 = copyfile(template, Path(folder) / "runner1.sqlite")
        write_streaming("us-ny", ny_result.session, iter([bill]), db_path=db1)
        supabase_sync.sync(db1)

    actions = remote_tables["bill_actions"]
    [current] = list(actions.values())
    current_id = current["id"]
    current_fp = current["fingerprint"]
    # Put a legacy duplicate BEFORE the current row, and render the current row in -05:00.
    legacy_row = {
        **current,
        "id": "legacy-row-id",
        "fingerprint": "old-local-id-hash",
        "occurred_at": naive_when.replace(tzinfo=UTC).isoformat(),
    }
    current["occurred_at"] = naive_when.replace(tzinfo=timezone(timedelta(hours=-5))).isoformat()
    actions.clear()
    actions[legacy_row["bill_id"], legacy_row["fingerprint"]] = legacy_row
    actions[current["bill_id"], current["fingerprint"]] = current

    updated_url = "https://example.invalid/actions/updated"
    action.source_url = updated_url

    with TemporaryDirectory(dir=tmp_path) as folder:
        db2 = copyfile(template, Path(folder) / "runner2.sqlite")
        write_streaming("us-ny", ny_result.session, iter([bill]), db_path=db2)
        supabase_sync.sync(db2)

    assert actions[current["bill_id"], current_fp]["id"] == current_id
    assert actions[current["bill_id"], current_fp]["source_url"] == updated_url
    assert actions[legacy_row["bill_id"], "old-local-id-hash"]["id"] == "legacy-row-id"
    assert actions[legacy_row["bill_id"], "old-local-id-hash"]["source_url"] != updated_url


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
    # One lookup by jurisdiction returns the exact matches and the rows the
    # re-keyed-session fallback needs. A lookup by session_id would miss those.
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
    # Leading the sort with the filter column lets Postgres use an index on
    # that column. The id provides a stable pagination tiebreak.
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


def test_a_read_carries_on_past_a_server_row_cap() -> None:
    # PostgREST returns at most its max-rows setting per request, which can be
    # fewer than the page asked for.
    stored = [{"id": str(n)} for n in range(7)]
    asked: list[str] = []

    def server(request: httpx.Request) -> httpx.Response:
        asked.append(request.headers["Range"])
        start, end = (int(part) for part in request.headers["Range"].split("-"))
        return httpx.Response(200, json=stored[start:min(end + 1, start + 3)])

    client = httpx.Client(transport=httpx.MockTransport(server), base_url="https://example.test")

    assert supabase_sync._select_all(client, "bill_actions", {}) == stored
    assert asked == ["0-999", "3-1002", "6-1005", "7-1006"]


@pytest.mark.parametrize("cap", [1, 1000])
@pytest.mark.parametrize("report_first", [True, False])
@pytest.mark.parametrize(("chamber", "report", "engrossed"), [
    ("lower", "Reported in Senate", "Engrossed in House"),
    ("upper", "Reported in House", "Engrossed in Senate"),
])
def test_recovery_picks_the_same_federal_edition_whatever_the_row_cap(
    chamber, report, engrossed, report_first, cap,
) -> None:
    # A read that stopped at a short page would see only the first edition.
    labels = [report, engrossed] if report_first else [engrossed, report]
    stored = [
        {"id": str(n), "bill_id": "remote", "version_label": label,
         "fetched_at": "2026-12-01T00:00:00+00:00", "text": label, "text_sha256": f"sha of {label}"}
        for n, label in enumerate(labels)
    ]

    def server(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        column = "id" if "id" in params else "bill_id"
        wanted = params[column].removeprefix("in.(").removesuffix(")").replace('"', "").split(",")
        rows = [row for row in stored if row[column] in wanted]
        start, end = (int(part) for part in request.headers["Range"].split("-"))
        return httpx.Response(200, json=rows[start:min(end + 1, start + cap)])

    client = httpx.Client(transport=httpx.MockTransport(server), base_url="https://example.test")
    bill = {"id": "local", "chamber": chamber}

    recovered = supabase_sync._higher_stored_federal_texts(client, {"remote": bill}, {"local": 10})

    assert recovered["local"]["text_sha256"] == f"sha of {report}"


def test_a_read_stops_when_the_server_ignores_range() -> None:
    # Reading on until an empty page would never end.
    def server(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[{"id": "1"}, {"id": "2"}])

    client = httpx.Client(transport=httpx.MockTransport(server), base_url="https://example.test")

    with pytest.raises(RuntimeError, match="returned the same page twice"):
        supabase_sync._select_all(client, "bill_actions", {})
