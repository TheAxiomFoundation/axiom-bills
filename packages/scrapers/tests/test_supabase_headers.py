"""Exercise the request sites with synthetic project keys and no network."""

import runpy
import sys
from functools import partial
from pathlib import Path
from textwrap import dedent
from unittest.mock import Mock

import httpx
import pytest

from axiom_bills._common import corpus_client, supabase_sync

TESTS = Path(__file__).parent
URL = "https://example.invalid"
LEGACY = "header.payload.sig"
PUBLIC = pytest.mark.parametrize(
    "key", [LEGACY, "sb_publishable_test"], ids=["legacy", "publishable"]
)
SERVER = pytest.mark.parametrize("key", [LEGACY, "sb_secret_test"], ids=["legacy", "secret"])


def expected(key, profile, *, writes=False):
    headers = {"apikey": key}
    if key == LEGACY:
        headers["Authorization"] = "Bearer header.payload.sig"
    if writes:
        headers["Content-Profile"] = profile
    return {**headers, "Accept-Profile": profile}


@PUBLIC
def test_corpus_request(monkeypatch, key):
    monkeypatch.setattr(corpus_client, "SUPABASE_KEY", key)
    monkeypatch.setattr(corpus_client, "SUPABASE_URL", URL)
    get = Mock(return_value=httpx.Response(200, json=[]))
    monkeypatch.setattr(httpx, "get", get)
    corpus_client._fetch_supabase("us/statute/26/32")
    assert get.call_args.kwargs["headers"] == expected(key, "corpus")


@PUBLIC
def test_slicer_fixture_request(monkeypatch, key):
    monkeypatch.setattr(corpus_client, "SUPABASE_KEY", key)
    monkeypatch.setattr(corpus_client, "SUPABASE_URL", URL)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    get = Mock(return_value=httpx.Response(200, json=[]))
    monkeypatch.setattr(httpx, "get", get)
    fixture = runpy.run_path(str(TESTS / "fixtures/refresh_slicer_cases.py"))
    fixture["_get"](limit="1")
    assert get.call_args.kwargs["headers"] == expected(key, "corpus")


@SERVER
def test_federal_cursor_request(monkeypatch, key):
    monkeypatch.setenv("SUPABASE_URL", URL)
    monkeypatch.setenv("SUPABASE_SERVICE_KEY", key)
    get = Mock(return_value=httpx.Response(200, json=[]))
    monkeypatch.setattr(httpx, "get", get)
    workflow = TESTS.parents[2] / ".github/workflows/refresh-federal-bills.yml"
    cursor = workflow.read_text().split("python - <<'PY'\n", 1)[1].split("PY\n", 1)[0]
    exec(dedent(cursor), {})
    assert get.call_args.kwargs["headers"] == expected(key, "bills")


@SERVER
def test_sync_requests(monkeypatch, key):
    monkeypatch.setattr(supabase_sync, "SUPABASE_KEY", key)
    monkeypatch.setattr(supabase_sync, "SUPABASE_URL", URL)
    monkeypatch.setattr(supabase_sync, "REST", URL + "/rest/v1")
    send = Mock(side_effect=lambda request: httpx.Response(200, json=[]))
    transport = httpx.MockTransport(send)
    monkeypatch.setattr(
        httpx, "Client", partial(httpx.Client, transport=transport, trust_env=False)
    )
    defaults = {
        **expected(key, "bills", writes=True),
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates,return=minimal",
    }
    with supabase_sync._client() as client:
        with httpx.Client(headers=defaults) as reference:
            assert client.headers.raw == reference.headers.raw
        supabase_sync._select_all(client, "bills", {})
        supabase_sync._upsert(client, "bills", [{"id": "test"}])
        client.delete("/encoded_rules")
    assert [c.args[0].method for c in send.call_args_list] == ["GET", "POST", "DELETE"]
    for call in send.call_args_list:
        headers = call.args[0].headers
        assert headers.get("Authorization") == defaults.get("Authorization")
        assert all(headers[name] == value for name, value in defaults.items())


@SERVER
def test_error_redacts_echoed_key_before_truncating(monkeypatch, key):
    monkeypatch.setattr(supabase_sync, "SUPABASE_KEY", key)
    client = Mock()
    client.get.return_value = httpx.Response(401, text="x" * 490 + key)
    with pytest.raises(RuntimeError) as error:
        supabase_sync._select_all(client, "bills", {})
    assert str(error.value).endswith("[redacted]")


@SERVER
@pytest.mark.parametrize("refused", ["insert", "update"])
def test_an_action_write_error_redacts_an_echoed_key_before_truncating(monkeypatch, key, refused):
    monkeypatch.setattr(supabase_sync, "SUPABASE_KEY", key)
    row = {"bill_id": "b1", "occurred_at": "2026-06-01T00:00:00+00:00", "action_text": "Passed",
           "chamber": None, "normalized_status": None, "source_url": None, "fingerprint": "a2:1",
           "stored_fingerprint": "a2:1" if refused == "update" else None}
    # The event key refuses the insert, which has an error of its own.
    start = ('{"code": "23505", "message": "duplicate key value violates unique constraint '
             '\\"bill_actions_event_key\\"", "details": "')
    client = Mock()
    client.post.return_value = httpx.Response(409, text=start + "x" * (490 - len(start)) + key + '"}')
    client.patch.return_value = httpx.Response(400, text="x" * 490 + key)
    with pytest.raises(RuntimeError) as error:
        supabase_sync._write_action_changes(client, [row])
    assert (client.post.called, client.patch.called) == (refused == "insert", refused == "update")
    assert str(error.value).endswith("[redacted]")
