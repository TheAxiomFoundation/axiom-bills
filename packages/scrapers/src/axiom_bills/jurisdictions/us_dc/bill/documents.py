"""D.C. LIMS document roles for download and cached-text selection."""
from __future__ import annotations

import sqlite3
from enum import StrEnum
from urllib.parse import urlsplit

import httpx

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
_TEXT_FORMAT_RANK = {fmt: rank for rank, fmt in enumerate(("html", "xml", "txt", "pdf"))}


def preferred_role(first: str, second: str) -> str:
    """Resolve the roles of two references to one URL in a LIMS response."""
    return max(first, second, key=lambda role: _ROLE_PRIORITY.get(role, 0))


def download_url(url: str) -> str:
    """Drop HTTP fragments while retaining the spelling of the source URL."""
    if url.lower().startswith(("http://", "https://")):
        return url.partition("#")[0]
    return url


def effective_source_url(url: str) -> str:
    """Key an HTTP download by its HTTPX URL and request target."""
    if not url.lower().startswith(("http://", "https://")):
        return url
    url = download_url(url)
    try:
        urlsplit(url)  # Use the same authority validation as RateLimitedClient.
        source = httpx.URL(url)
        if source.is_absolute_url:
            # Rebuild with the normalized scheme and the full request target.
            # raw_path supplies "/" and retains an explicitly empty query.
            return str(source.copy_with(raw_path=source.raw_path))
    except (ValueError, httpx.InvalidURL):
        pass
    return url


def effective_source_format(url: str, stored_format: str) -> str:
    """Recover PDFs saved as HTML by the older D.C. scraper."""
    if stored_format.lower() == "html" and url.lower().startswith(("http://", "https://")):
        try:
            if urlsplit(url).path.lower().endswith(".pdf"):
                return "pdf"
        except ValueError:
            pass
    return stored_format


def record_versions(conn: sqlite3.Connection, bill_id: str, versions: list[BillVersion]) -> list[BillVersion]:
    if not versions and not _has_table(conn, "dc_current_versions"):
        return []
    _ensure_storage(conn)

    current_urls = {effective_source_url(version.source_url) for version in versions}
    if current_urls != current_version_urls(conn, bill_id):
        # A new listing changes currency, while the fetch marker records verified text.
        conn.execute("DELETE FROM dc_current_versions WHERE bill_id = ?", (bill_id,))
        conn.executemany(
            "INSERT INTO dc_current_versions (bill_id, source_url) VALUES (?, ?)",
            ((bill_id, url) for url in current_urls),
        )
    if not versions:
        return []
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
        rank = _version_rank(version.label, effective_source_url(version.source_url), roles)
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
            rank = _version_rank(prior.label, effective_source_url(prior.source_url), roles)
            if rank:
                by_label[prior.label] = (rank, prior)

    representatives = [version for _, version in by_label.values()]
    representative_urls = {effective_source_url(v.source_url) for v in representatives}
    representative_urls.update(
        effective_source_url(v.source_url) for v in stored if v.label not in by_label
    )
    alternates: dict[str, BillVersion] = {}
    for version in [*stored, *versions]:
        url = effective_source_url(version.source_url)
        if url not in representative_urls and _version_rank(version.label, url, roles):
            alternates[url] = version
    if not alternates:
        return representatives

    # Refresh metadata under existing spellings so an old alias cannot take
    # priority over the updated label or format during download fallback.
    stored_aliases: dict[str, list[str]] = {}
    for row in _alternate_rows(conn, bill_id):
        source_url = row["source_url"]
        url = effective_source_url(source_url)
        if url in alternates:
            stored_aliases.setdefault(url, []).append(source_url)
    updates = []
    for url, version in alternates.items():
        source_urls = stored_aliases.get(url) or [download_url(version.source_url)]
        for source_url in source_urls:
            updates.append((bill_id, source_url, version.label, version.format))
    conn.executemany("""
        INSERT INTO dc_version_alternates (bill_id, source_url, label, format)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (bill_id, source_url) DO UPDATE SET label = excluded.label, format = excluded.format
        """, updates)
    return representatives


def _ensure_storage(conn: sqlite3.Connection) -> None:
    # Add missing D.C. tables in the transaction that first needs them.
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
    conn.execute("""
        CREATE TABLE IF NOT EXISTS dc_current_versions (
            bill_id TEXT NOT NULL REFERENCES bills(id) ON DELETE CASCADE,
            source_url TEXT NOT NULL,
            PRIMARY KEY (bill_id, source_url)
        )
        """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS dc_latest_text_fetches (
            bill_id TEXT PRIMARY KEY REFERENCES bills(id) ON DELETE CASCADE,
            text_id TEXT NOT NULL REFERENCES bill_texts(id) ON DELETE CASCADE
        )
        """)


def _persistent_role(first: str, second: str) -> str:
    # preferred_role resolves aliases within one listing. Once that listing
    # identifies a URL as an attachment or Register notice, the exclusion sticks.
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


def current_version_urls(conn: sqlite3.Connection, bill_id: str) -> set[str]:
    if not _has_table(conn, "dc_current_versions"):
        return set()
    return {
        effective_source_url(url) for (url,) in conn.execute(
            "SELECT source_url FROM dc_current_versions WHERE bill_id = ?", (bill_id,)
        )
    }


def _alternate_rows(conn: sqlite3.Connection, bill_id: str) -> sqlite3.Cursor:
    return conn.execute(
        "SELECT label, source_url, format FROM dc_version_alternates WHERE bill_id = ? ORDER BY rowid",
        (bill_id,),
    )


def alternate_versions(
    conn: sqlite3.Connection, bill_id: str, versions: list[sqlite3.Row]
) -> list[sqlite3.Row]:
    if not _has_table(conn, "dc_version_alternates"):
        return []
    known = {effective_source_url(row["source_url"]) for row in versions}
    return [
        row for row in _alternate_rows(conn, bill_id)
        if effective_source_url(row["source_url"]) not in known
    ]


def record_text_fetch(
    conn: sqlite3.Connection, bill_id: str, text_id: str, version: sqlite3.Row,
    roles: dict[str, str], last_fetch: tuple[str, int] | None,
) -> None:
    """Record the download's role and point the marker at the preferred text."""
    url = effective_source_url(version["source_url"])
    role = _eligible_role(version["label"], url, roles.get(url))
    if role is None:
        return
    if not _has_table(conn, "dc_latest_text_fetches"):
        _ensure_storage(conn)
    conn.execute("""
        INSERT INTO dc_cached_text_roles (text_id, role) VALUES (?, ?)
        ON CONFLICT (text_id) DO UPDATE SET role = excluded.role
        """, (text_id, role))
    preferred = _best_cached_text(conn, bill_id, new_text_id=text_id, last_fetch=last_fetch)
    if preferred is not None:
        conn.execute("""
            INSERT INTO dc_latest_text_fetches (bill_id, text_id) VALUES (?, ?)
            ON CONFLICT (bill_id) DO UPDATE SET text_id = excluded.text_id
            WHERE dc_latest_text_fetches.text_id <> excluded.text_id
            """, (bill_id, preferred["id"]))


def _eligible_role(label: str, url: str, role: str | None) -> str | None:
    if role is not None:
        return role if role in _ROLE_RANK else None

    # Rows written before role tracking can still identify editions by the
    # official LIMS download directory. Free-form edition titles cannot do so.
    try:
        source = urlsplit(url)
    except ValueError:
        return None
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
    role = _eligible_role(label, url, roles.get(url))
    return _ROLE_RANK[role] if role is not None else 0


def _selection_order(
    rank: int, current: bool, last_fetched: bool, format_rank: int,
) -> tuple[int, bool, bool, int]:
    return -rank, not current, not last_fetched, format_rank


def last_fetched_version(
    conn: sqlite3.Connection, bill_id: str, roles: dict[str, str],
) -> tuple[str, int] | None:
    """Return the marked cached source and its verified role rank if eligible."""
    if not _has_table(conn, "dc_latest_text_fetches"):
        return None
    row = conn.execute("""
        SELECT texts.version_label, texts.source_url, texts.format, fetched.role
          FROM dc_latest_text_fetches AS latest
          JOIN bill_texts AS texts ON texts.id = latest.text_id AND texts.bill_id = latest.bill_id
          LEFT JOIN dc_cached_text_roles AS fetched ON fetched.text_id = texts.id
         WHERE latest.bill_id = ?
        """, (bill_id,)).fetchone()
    if row is None:
        return None
    url = effective_source_url(row["source_url"])
    rank = _cached_rank(row["version_label"], url, row["format"], roles, row["role"])
    return (url, rank) if rank else None


def fetch_candidates(
    versions: list[sqlite3.Row],
    roles: dict[str, str],
    format_preference: dict[str, int],
    current_urls: set[str],
    last_fetch: tuple[str, int] | None,
) -> list[sqlite3.Row]:
    ranked = []
    for version in versions:
        url = effective_source_url(version["source_url"])
        rank = _version_rank(version["label"], url, roles)
        fmt = effective_source_format(url, version["format"]).lower()
        format_rank = format_preference.get(fmt)
        if rank and fmt in _TEXT_FORMAT_RANK and format_rank is not None:
            order = _selection_order(rank, url in current_urls, (url, rank) == last_fetch, format_rank)
            ranked.append((order, url, version))

    candidates = {}
    for _, url, version in sorted(ranked, key=lambda row: row[0]):
        candidates.setdefault(url, version)
    return list(candidates.values())


def _cached_rank(
    label: str, url: str, stored_format: str, roles: dict[str, str], fetched_role: str | None
) -> int:
    if roles.get(url) in _EXCLUDED or stored_format.lower() not in _TEXT_FORMAT_RANK:
        return 0
    # A corrected download format cannot validate bytes already extracted as HTML.
    if effective_source_format(url, stored_format) != stored_format:
        return 0
    # Current positive metadata applies to a download. Legacy bytes can
    # only retain the role inferred from the URL and label saved with them.
    role = _eligible_role(label, url, fetched_role)
    return _ROLE_RANK[role] if role is not None else 0


def keep_cached_text(
    conn: sqlite3.Connection, cached: sqlite3.Row, version: sqlite3.Row,
    roles: dict[str, str], current_urls: set[str], last_fetch: tuple[str, int] | None,
) -> bool:
    """Keep the stronger of two downloads competing for one cache label."""
    cached_url = effective_source_url(cached["source_url"])
    new_url = effective_source_url(version["source_url"])
    if cached_url == new_url:
        return False
    fetched_role = None
    if _has_table(conn, "dc_cached_text_roles"):
        row = conn.execute(
            "SELECT role FROM dc_cached_text_roles WHERE text_id = ?", (cached["id"],)
        ).fetchone()
        if row is not None:
            fetched_role = row["role"]
    label = version["label"]
    cached_rank = _cached_rank(label, cached_url, cached["format"], roles, fetched_role)
    new_rank = _version_rank(label, new_url, roles)
    # Protect the marked source in a shared label before the write can replace its bytes.
    cached_order = _selection_order(
        cached_rank, cached_url in current_urls, (cached_url, cached_rank) == last_fetch, 0,
    )
    new_order = _selection_order(
        new_rank, new_url in current_urls, (new_url, new_rank) == last_fetch, 0,
    )
    return cached_order < new_order


def best_cached_text(conn: sqlite3.Connection, bill_id: str) -> sqlite3.Row | None:
    """Select the D.C. text to read from current and historical SQLite rows."""
    if conn.in_transaction:
        return _best_cached_text(conn, bill_id)
    # Read metadata and text from the same snapshot while a scraper can write.
    conn.execute("BEGIN")
    try:
        return _best_cached_text(conn, bill_id)
    finally:
        conn.execute("ROLLBACK")


def _best_cached_text(
    conn: sqlite3.Connection, bill_id: str, *,
    new_text_id: str | None = None, last_fetch: tuple[str, int] | None = None,
) -> sqlite3.Row | None:
    roles = source_roles(conn, bill_id)
    current_urls = current_version_urls(conn, bill_id)
    last_fetch_id = None
    if _has_table(conn, "dc_latest_text_fetches"):
        marker = conn.execute(
            "SELECT text_id FROM dc_latest_text_fetches WHERE bill_id = ?", (bill_id,)
        ).fetchone()
        if marker is not None:
            last_fetch_id = marker["text_id"]
    role_column = "NULL"
    role_join = ""
    if _has_table(conn, "dc_cached_text_roles"):
        role_column = "fetched.role"
        role_join = "LEFT JOIN dc_cached_text_roles AS fetched ON fetched.text_id = texts.id"
    text_columns = ", texts.text, texts.text_sha256, texts.fetched_at" if new_text_id is None else ""
    rows = conn.execute(f"""
        SELECT texts.id, texts.version_label, texts.source_url, texts.format{text_columns},
               {role_column} AS fetched_role
          FROM bill_texts AS texts
          {role_join}
         WHERE texts.bill_id = ?
         ORDER BY texts.rowid
        """, (bill_id,))

    ranked = []
    for row in rows:
        url = effective_source_url(row["source_url"])
        rank = _cached_rank(row["version_label"], url, row["format"], roles, row["fetched_role"])
        if rank:
            fresh = row["id"] == new_text_id
            # A verified source can refresh through a different display label.
            marked = row["id"] == last_fetch_id or (fresh and (url, rank) == last_fetch)
            format_rank = -1 if fresh else _TEXT_FORMAT_RANK[row["format"].lower()]
            order = _selection_order(rank, url in current_urls, marked, format_rank)
            ranked.append((order, row))
    best = min(ranked, key=lambda row: row[0], default=None)
    return best[1] if best else None
