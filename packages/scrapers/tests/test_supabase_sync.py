from __future__ import annotations

import sqlite3
from contextlib import closing

import httpx
import pytest

from axiom_bills._common import supabase_sync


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
