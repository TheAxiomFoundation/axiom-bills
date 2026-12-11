"""D.C. LIMS document roles for download and cached-text selection."""
from __future__ import annotations

import sqlite3
from enum import StrEnum
from urllib.parse import urlsplit

from axiom_bills._common.models import BillVersion


class DocumentRole(StrEnum):
    SIGNED_ACT = "signed_act"
    PUBLISHED_ACT = "published_act"
    ENROLLMENT = "enrollment"
    INTRODUCTION = "introduction"
    LEGISLATION_TEXT = "legislation_text"
    ATTACHMENT = "attachment"
    REGISTER = "register"
    UNCLASSIFIED = "unclassified"


_ROLE_RANK: dict[str, int] = {
    DocumentRole.SIGNED_ACT: 85,
    DocumentRole.PUBLISHED_ACT: 82,
    DocumentRole.ENROLLMENT: 80,
    DocumentRole.INTRODUCTION: 10,
    DocumentRole.LEGISLATION_TEXT: 5,
}

# Register metadata overrides every alias. An attachment classification also
# overrides the generic primary-text pointer when no edition is identified.
_ROLE_PRIORITY = {**_ROLE_RANK, DocumentRole.ATTACHMENT: 6, DocumentRole.REGISTER: 100}

HISTORY_ROLES = {
    "signedenacted": DocumentRole.SIGNED_ACT,
    "actpublished": DocumentRole.PUBLISHED_ACT,
    "introduction": DocumentRole.INTRODUCTION,
    "introduced in council": DocumentRole.INTRODUCTION,
}

MEETING_ROLES = {"enrollment": DocumentRole.ENROLLMENT}

_EXCLUDED = {DocumentRole.REGISTER, DocumentRole.ATTACHMENT}


def preferred_role(first: str, second: str) -> str:
    """Resolve the roles of two references to one URL in a LIMS response."""
    return max(first, second, key=lambda role: _ROLE_PRIORITY.get(role, 0))


def effective_source_url(url: str) -> str:
    """Identify the HTTP download while preserving the query string."""
    if url.lower().startswith(("http://", "https://")):
        return url.partition("#")[0]
    return url


def record_versions(conn: sqlite3.Connection, bill_id: str, versions: list[BillVersion]) -> list[BillVersion]:
    if not versions:
        return []
    _ensure_storage(conn)
    roles = source_roles(conn, bill_id)
    incoming_roles = {}
    for version in versions:
        if version.document_role is not None:
            url = effective_source_url(version.source_url)
            incoming_roles[url] = preferred_role(
                incoming_roles.get(url, DocumentRole.UNCLASSIFIED), version.document_role
            )
    _store_source_roles(conn, bill_id, roles, incoming_roles)

    # bill_versions keeps one representative per display label. Retain
    # eligible URLs displaced by the label constraint for download fallback.
    by_label: dict[str, tuple[int, BillVersion]] = {}
    for version in versions:
        rank = _version_rank(version.label, version.source_url, roles)
        if rank >= by_label.get(version.label, (-1, version))[0]:
            by_label[version.label] = (rank, version)

    stored = [
        BillVersion(**dict(row)) for row in conn.execute(
            "SELECT label, source_url, format FROM bill_versions WHERE bill_id = ?", (bill_id,)
        )
    ]
    for prior in stored:
        current = by_label.get(prior.label)
        if current and current[0] == 0:
            rank = _version_rank(prior.label, prior.source_url, roles)
            if rank:
                by_label[prior.label] = (rank, prior)

    representatives = [version for _, version in by_label.values()]
    representative_urls = {effective_source_url(v.source_url) for v in representatives}
    representative_urls.update(
        effective_source_url(v.source_url) for v in stored if v.label not in by_label
    )
    alternates = []
    for version in [*stored, *versions]:
        url = effective_source_url(version.source_url)
        if url not in representative_urls and _version_rank(version.label, url, roles):
            alternates.append((bill_id, url, version.label, version.format))
    conn.executemany("""
        INSERT INTO dc_version_alternates (bill_id, source_url, label, format)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (bill_id, source_url) DO UPDATE SET label = excluded.label, format = excluded.format
        """, alternates)
    return representatives


def _ensure_storage(conn: sqlite3.Connection) -> None:
    # Add D.C. metadata in the same transaction that first records a role.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS dc_document_roles (
            bill_id TEXT NOT NULL REFERENCES bills(id) ON DELETE CASCADE,
            source_url TEXT NOT NULL,
            role TEXT NOT NULL,
            PRIMARY KEY (bill_id, source_url)
        )
        """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS dc_cached_text_roles (
            text_id TEXT PRIMARY KEY REFERENCES bill_texts(id) ON DELETE CASCADE,
            role TEXT NOT NULL
        )
        """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS dc_version_alternates (
            bill_id TEXT NOT NULL REFERENCES bills(id) ON DELETE CASCADE,
            source_url TEXT NOT NULL,
            label TEXT NOT NULL,
            format TEXT NOT NULL,
            PRIMARY KEY (bill_id, source_url)
        )
        """)


def _persistent_role(first: str, second: str) -> str:
    # Explicit exclusions survive later scrapes and relabeling.
    for exclusion in (DocumentRole.REGISTER, DocumentRole.ATTACHMENT):
        if exclusion in (first, second):
            return exclusion
    return preferred_role(first, second)


def _store_source_roles(
    conn: sqlite3.Connection, bill_id: str, roles: dict[str, str], incoming: dict[str, str]
) -> None:
    for url, role in incoming.items():
        roles[url] = _persistent_role(role, roles.get(url, DocumentRole.UNCLASSIFIED))

    conn.executemany("""
        INSERT INTO dc_document_roles (bill_id, source_url, role)
        VALUES (?, ?, ?)
        ON CONFLICT (bill_id, source_url) DO UPDATE SET role = excluded.role
        """, ((bill_id, url, roles[url]) for url in incoming))


def _has_table(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone() is not None


def source_roles(conn: sqlite3.Connection, bill_id: str) -> dict[str, str]:
    roles: dict[str, str] = {}
    if _has_table(conn, "dc_document_roles"):
        for url, role in conn.execute(
            "SELECT source_url, role FROM dc_document_roles WHERE bill_id = ?", (bill_id,)
        ):
            url = effective_source_url(url)
            roles[url] = _persistent_role(role, roles.get(url, DocumentRole.UNCLASSIFIED))
    return roles


def alternate_versions(
    conn: sqlite3.Connection, bill_id: str, versions: list[sqlite3.Row]
) -> list[sqlite3.Row]:
    if not _has_table(conn, "dc_version_alternates"):
        return []
    known = {effective_source_url(row["source_url"]) for row in versions}
    return [
        row for row in conn.execute(
            "SELECT label, source_url, format FROM dc_version_alternates WHERE bill_id = ? ORDER BY rowid",
            (bill_id,),
        )
        if row["source_url"] not in known
    ]


def store_cached_role(
    conn: sqlite3.Connection, text_id: str, version: sqlite3.Row, source_role: str | None
) -> None:
    role = _eligible_role(version["label"], version["source_url"], source_role)
    if role is None:
        return
    if source_role is None:
        _ensure_storage(conn)
    conn.execute("""
        INSERT INTO dc_cached_text_roles (text_id, role) VALUES (?, ?)
        ON CONFLICT (text_id) DO UPDATE SET role = excluded.role
        """, (text_id, role))


def _eligible_role(label: str, url: str, role: str | None) -> str | None:
    if role is not None:
        return role if role in _ROLE_RANK else None

    # Rows written before role tracking can still identify editions by the
    # official LIMS download directory. Free-form edition titles cannot do so.
    source = urlsplit(url)
    if source.hostname != "lims.dccouncil.gov":
        return None
    parts = source.path.lower().split("/")
    if len(parts) >= 6 and parts[1:3] == ["downloads", "lims"] and parts[3].isdigit():
        if parts[4] == "signed_act":
            return DocumentRole.SIGNED_ACT
        if parts[4] == "introduction":
            return DocumentRole.INTRODUCTION
        if parts[4].startswith("meeting") and parts[5] == "enrollment":
            return DocumentRole.ENROLLMENT

    # Accept the oldest edition or the primary-text label as a legacy fallback.
    if label.strip().lower() in {"legislation text", "introduction", "introduced", "introduced in council"}:
        return DocumentRole.LEGISLATION_TEXT
    return None


def _version_rank(label: str, url: str, roles: dict[str, str]) -> int:
    role = _eligible_role(label, url, roles.get(effective_source_url(url)))
    return _ROLE_RANK[role] if role is not None else 0


def fetch_candidates(
    versions: list[sqlite3.Row], roles: dict[str, str], format_preference: dict[str, int]
) -> list[sqlite3.Row]:
    ranked = []
    for version in versions:
        rank = _version_rank(version["label"], version["source_url"], roles)
        format_rank = format_preference.get(version["format"].lower())
        if rank and format_rank is not None:
            ranked.append((-rank, format_rank, version))

    candidates = {}
    for _, _, version in sorted(ranked, key=lambda row: row[:2]):
        candidates.setdefault(effective_source_url(version["source_url"]), version)
    return list(candidates.values())


def _cached_rank(label: str, url: str, roles: dict[str, str], fetched_role: str | None) -> int:
    if roles.get(effective_source_url(url)) in _EXCLUDED:
        return 0
    # Current positive metadata applies to a download. Legacy bytes can
    # only retain the role inferred from the URL and label saved with them.
    role = _eligible_role(label, url, fetched_role)
    return _ROLE_RANK[role] if role is not None else 0


def keep_cached_text(
    conn: sqlite3.Connection, cached: sqlite3.Row, version: sqlite3.Row, roles: dict[str, str]
) -> bool:
    """Keep the stronger of two downloads competing for one cache label."""
    cached_url = cached["source_url"]
    new_url = version["source_url"]
    if effective_source_url(cached_url) == effective_source_url(new_url):
        return False
    fetched_role = None
    if _has_table(conn, "dc_cached_text_roles"):
        row = conn.execute(
            "SELECT role FROM dc_cached_text_roles WHERE text_id = ?", (cached["id"],)
        ).fetchone()
        if row is not None:
            fetched_role = row["role"]
    label = version["label"]
    return _cached_rank(label, cached_url, roles, fetched_role) > _version_rank(label, new_url, roles)


def best_cached_text(conn: sqlite3.Connection, bill_id: str, rows: list[sqlite3.Row]) -> sqlite3.Row | None:
    roles = source_roles(conn, bill_id)
    has_roles = _has_table(conn, "dc_cached_text_roles")
    if has_roles:
        rows = conn.execute("""
            SELECT texts.version_label, texts.source_url, texts.text, texts.text_sha256,
                   texts.fetched_at, fetched.role AS fetched_role
              FROM bill_texts AS texts
              LEFT JOIN dc_cached_text_roles AS fetched ON fetched.text_id = texts.id
             WHERE texts.bill_id = ?
            """, (bill_id,)).fetchall()

    ranked = []
    for row in rows:
        fetched_role = row["fetched_role"] if has_roles else None
        rank = _cached_rank(row["version_label"], row["source_url"], roles, fetched_role)
        if rank:
            ranked.append((rank, row["fetched_at"] or "", row))
    best = max(ranked, key=lambda row: row[:2], default=None)
    return best[2] if best else None
