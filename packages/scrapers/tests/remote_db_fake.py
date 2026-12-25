"""A SQLite stand-in for the Supabase database, reached through a fake PostgREST.

It has the tables, primary keys, unique keys and foreign keys of db/migrations,
so a write that breaks one of them is refused. It is no more faithful than that:
every refusal carries the code of a unique key (23505), and it accepts two rows
with the same conflict key in one request, which Postgres refuses (21000).
Nothing here touches a network.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path

import httpx
import pytest

from axiom_bills._common import supabase_sync

from .new_york_fakes import make_db


def _stored(column: str, value):
    if value is not None and (column == "id" or column.endswith("_id")):
        return str(uuid.UUID(value))  # Postgres adds the dashes uuid4().hex omits
    return json.dumps(value) if isinstance(value, (dict, list)) else value


class RemoteDb:
    def __init__(self, folder: Path) -> None:
        folder.mkdir()
        self.conn = sqlite3.connect(make_db(folder), isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")

    def rows(self, table: str) -> list[dict]:
        return [dict(r) for r in self.conn.execute(f"SELECT * FROM {table} ORDER BY 1")]

    def dump(self) -> dict[str, list[dict]]:
        tables = self.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        return {name: self.rows(name) for (name,) in tables.fetchall()}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        table = request.url.path.rsplit("/", 1)[-1]
        params = dict(request.url.params)
        if not self.conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (table,)).fetchone():
            return httpx.Response(404, json={"code": "PGRST205", "message": table})
        if request.method == "POST":
            return self._upsert(table, params["on_conflict"], json.loads(request.content))
        select, order = params.pop("select", "*"), params.pop("order", "1")
        limit = int(params.pop("limit", -1))
        where, values = ["1"], []
        for column, query in params.items():
            if query.startswith("eq."):
                query = f"in.({query[3:]})"
            assert query.startswith("in.(") and query.endswith(")"), query
            wanted = [_stored(column, v) for v in query[4:-1].split(",")]
            where.append(f"{column} IN ({','.join('?' * len(wanted))})")
            values += wanted
        clause = f"FROM {table} WHERE {' AND '.join(where)}"
        if request.method == "DELETE":
            self.conn.execute(f"DELETE {clause}", values)
            return httpx.Response(204)
        first, last = map(int, request.headers["Range"].split("-"))
        size = last - first + 1 if limit < 0 else limit
        found = [dict(r) for r in self.conn.execute(
            f"SELECT {select} {clause} ORDER BY {order.replace('.', ' ')} LIMIT ? OFFSET ?",
            [*values, size, first],
        )]
        for row in found:
            for column in {"diffs", "payload"} & row.keys():
                row[column] = row[column] and json.loads(row[column])
            if "last_scraped_at" in row:
                row["last_scraped_at"] += "+00:00"  # as timestamptz
        return httpx.Response(200, json=found)

    def _upsert(self, table: str, key: str, rows: list[dict]) -> httpx.Response:
        """One statement per request, as PostgREST runs it: all rows or none."""
        self.conn.execute("BEGIN")
        try:
            for row in rows:
                self.conn.execute(
                    f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' * len(row))})"
                    f" ON CONFLICT ({key}) DO UPDATE SET "
                    + ", ".join(f"{column} = excluded.{column}" for column in row),
                    [_stored(column, value) for column, value in row.items()],
                )
        except sqlite3.IntegrityError as error:
            self.conn.execute("ROLLBACK")
            return httpx.Response(409, json={"code": "23505", "message": str(error)})
        self.conn.execute("COMMIT")
        return httpx.Response(201)


@pytest.fixture
def remote_db(tmp_path, monkeypatch):
    remote = RemoteDb(tmp_path / "remote")
    monkeypatch.setattr(supabase_sync, "_client", lambda: httpx.Client(
        base_url="https://remote.example.invalid", transport=httpx.MockTransport(remote),
    ))
    yield remote
    remote.conn.close()
