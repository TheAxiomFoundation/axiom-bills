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


def record_versions(conn: sqlite3.Connection, bill_id: str, versions: list[BillVersion]) -> list[BillVersion]:
    roles = _store_source_roles(
        conn, bill_id, {v.source_url: v.document_role for v in versions if v.document_role is not None}
    )
    if not roles:
        return versions

    # SQLite has one row per label. Keep the edition when an attachment
    # uses the same label, while recording both URLs' roles above.
    by_label = {}
    for version in versions:
        rank = _ROLE_RANK.get(roles.get(version.source_url, ""), 0)
        if version.label not in by_label or rank >= by_label[version.label][0]:
            by_label[version.label] = (rank, version)
    return [version for _, version in by_label.values()]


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


def _store_source_roles(conn: sqlite3.Connection, bill_id: str, roles: dict[str, str]) -> dict[str, str]:
    if not roles:
        return {}

    _ensure_storage(conn)
    previous = source_roles(conn, bill_id)
    merged = {}
    for url, role in roles.items():
        prior = previous.get(url, DocumentRole.UNCLASSIFIED)
        # Keep explicit exclusions through later scrapes and relabeling.
        if DocumentRole.REGISTER in (prior, role):
            role = DocumentRole.REGISTER
        elif DocumentRole.ATTACHMENT in (prior, role):
            role = DocumentRole.ATTACHMENT
        else:
            role = preferred_role(role, prior)
        merged[url] = role

    conn.executemany("""
        INSERT INTO dc_document_roles (bill_id, source_url, role)
        VALUES (?, ?, ?)
        ON CONFLICT (bill_id, source_url) DO UPDATE SET role = excluded.role
        """, ((bill_id, url, role) for url, role in merged.items()))
    return merged


def source_roles(conn: sqlite3.Connection, bill_id: str) -> dict[str, str]:
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'dc_document_roles'").fetchone() is None:
        return {}
    return dict(conn.execute(
        "SELECT source_url, role FROM dc_document_roles WHERE bill_id = ?", (bill_id,)
    ))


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


def fetch_candidates(
    versions: list[sqlite3.Row], roles: dict[str, str], format_preference: dict[str, int]
) -> list[sqlite3.Row]:
    ranked = []
    for version in versions:
        url = version["source_url"]
        role = _eligible_role(version["label"], url, roles.get(url))
        format_rank = format_preference.get(version["format"].lower())
        if role is not None and format_rank is not None:
            ranked.append((-_ROLE_RANK[role], format_rank, version))

    candidates = {}
    for _, _, version in sorted(ranked, key=lambda row: row[:2]):
        candidates.setdefault(version["source_url"], version)
    return list(candidates.values())


def best_cached_text(conn: sqlite3.Connection, bill_id: str, rows: list[sqlite3.Row]) -> sqlite3.Row | None:
    has_roles = conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'dc_cached_text_roles'").fetchone()
    if has_roles:
        # Read the cached bytes and both roles from the same SQLite snapshot.
        rows = conn.execute("""
            SELECT texts.version_label, texts.source_url, texts.text, texts.text_sha256,
                   texts.fetched_at, sources.role AS source_role, fetched.role AS fetched_role
              FROM bill_texts AS texts
              LEFT JOIN dc_document_roles AS sources
                ON sources.bill_id = texts.bill_id AND sources.source_url = texts.source_url
              LEFT JOIN dc_cached_text_roles AS fetched ON fetched.text_id = texts.id
             WHERE texts.bill_id = ?
            """, (bill_id,)).fetchall()

    ranked = []
    for row in rows:
        source_role = row["source_role"] if has_roles else None
        if source_role in _EXCLUDED:
            continue
        # A replacement URL in bill_versions does not alter fetched text's role.
        fetched_role = row["fetched_role"] if has_roles else None
        cached_role = _eligible_role(row["version_label"], row["source_url"], fetched_role or source_role)
        if cached_role is not None:
            ranked.append((_ROLE_RANK[cached_role], row["fetched_at"] or "", row))
    best = max(ranked, key=lambda row: row[:2], default=None)
    return best[2] if best else None
