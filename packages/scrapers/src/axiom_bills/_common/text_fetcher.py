"""Download bill_versions and store text for citation extraction.

Format handling:
  * html / xml → strip tags via selectolax, retain text
  * txt        → keep verbatim
  * pdf        → extracted via pypdf. Layout-derived text is noisier
                 than HTML, but for PDF-only sources (several states,
                 the occasional federal version) noisy text beats no
                 text: citations and amendment headers still parse.

We keep one row per (bill, version_label). Re-fetching updates the row
in place when the SHA changes, or when a D.C. edition changes sources.
A D.C. fallback with the same label preserves preferred cached text,
including a verified edition of the same role.
"""
from __future__ import annotations

import hashlib
import io
import uuid

from selectolax.parser import HTMLParser

from axiom_bills.jurisdictions.us_dc.bill import documents as dc_documents

from .db import DEFAULT_DB, connect
from .http import RateLimitedClient
from .version_rank import stage_rank


def _to_text(format_: str, body: bytes) -> str | None:
    fmt = format_.lower()
    if fmt in ("html", "xml"):
        try:
            tree = HTMLParser(body.decode("utf-8", errors="replace"))
        except Exception:  # noqa: BLE001 - A parser failure makes the edition unusable.
            return None
        text = tree.text(separator=" ").strip()
        return text or None
    if fmt == "txt":
        return body.decode("utf-8", errors="replace")
    if fmt == "pdf":
        try:
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(body))
            pages = [page.extract_text() or "" for page in reader.pages]
        except Exception:  # noqa: BLE001
            # Encrypted/corrupt/scanned-image PDFs — nothing to extract.
            return None
        text = "\n".join(pages).strip()
        return text or None
    return None


def fetch_for_jurisdiction(
    jurisdiction: str,
    *,
    limit: int | None = None,
    prefer_format: tuple[str, ...] = ("html", "xml", "txt", "pdf"),
    db_path: str = DEFAULT_DB,
) -> dict[str, int]:
    # `unreadable_format` counts the skipped bills that have versions, but none in
    # a format we read. D.C. works out formats its own way, so its count stays 0.
    counts = {
        "bills_seen": 0, "versions_seen": 0, "fetched": 0, "skipped": 0,
        "unreadable_format": 0,
    }
    http = RateLimitedClient(min_interval_per_host=0.3)
    is_dc = jurisdiction == "us-dc"
    try_fallbacks = is_dc or jurisdiction == "us"
    fmt_pref = {fmt: i for i, fmt in enumerate(prefer_format)}

    try:
        with connect(db_path) as conn:
            # Pick one preferred version per bill so we don't pull all 8
            # textVersions × 4 formats per bill on first pass.
            bills = conn.execute(
                "SELECT id, chamber FROM bills WHERE jurisdiction = ?",
                (jurisdiction,),
            ).fetchall()

            for bill in bills:
                if limit is not None and counts["fetched"] >= limit:
                    break
                counts["bills_seen"] += 1
                bill_id = bill["id"]
                version_order = "ORDER BY rowid" if is_dc else ""
                versions = conn.execute(
                    f"""
                    SELECT label, source_url, format
                      FROM bill_versions
                     WHERE bill_id = ?
                     {version_order}
                    """,
                    (bill_id,),
                ).fetchall()
                if is_dc:
                    versions.extend(dc_documents.alternate_versions(conn, bill_id, versions))
                if not versions:
                    continue
                counts["versions_seen"] += len(versions)

                roles = dc_documents.source_roles(conn, bill_id) if is_dc else {}
                if is_dc:
                    current_urls = dc_documents.current_version_urls(conn, bill_id)
                    last_fetch = dc_documents.last_fetched_version(conn, bill_id, roles)
                    candidates = dc_documents.fetch_candidates(
                        versions, roles, fmt_pref, current_urls, last_fetch
                    )
                else:
                    candidates = sorted(
                        (v for v in versions if v["format"].lower() in fmt_pref),
                        key=lambda v: (
                            -stage_rank(
                                v["label"],
                                jurisdiction=jurisdiction,
                                origin_chamber=bill["chamber"],
                            ),
                            fmt_pref[v["format"].lower()],
                        ),
                    )
                    if not candidates:
                        counts["unreadable_format"] += 1
                if not try_fallbacks:
                    candidates = candidates[:1]
                for chosen in candidates:
                    source_url = chosen["source_url"]
                    source_format = chosen["format"]
                    if is_dc:
                        source_format = dc_documents.effective_source_format(
                            dc_documents.effective_source_url(source_url), source_format
                        )
                        source_url = dc_documents.download_url(source_url)
                    try:
                        response = http.get(source_url)
                    except Exception:  # noqa: BLE001, S112 - Download failures are counted per bill.
                        continue
                    try:
                        if response.status_code != 200:
                            continue
                        text = _to_text(source_format, response.content)
                    except Exception:
                        if not try_fallbacks:
                            raise
                        continue
                    if text:
                        break
                else:
                    counts["skipped"] += 1
                    continue

                counts["fetched"] += 1
                sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
                existing = conn.execute(
                    "SELECT id, text_sha256, source_url, format FROM bill_texts"
                    " WHERE bill_id = ? AND version_label = ?",
                    (bill_id, chosen["label"]),
                ).fetchone()
                if existing:
                    if is_dc and dc_documents.keep_cached_text(
                        conn, existing, chosen, roles, current_urls, last_fetch,
                    ):
                        continue
                    text_id = existing["id"]
                    source_changed = is_dc and (
                        existing["source_url"] != source_url
                        or existing["format"] != source_format
                    )
                    if existing["text_sha256"] != sha or source_changed:
                        conn.execute(
                            """
                            UPDATE bill_texts
                               SET source_url = ?, format = ?, text = ?,
                                   text_sha256 = ?, fetched_at = datetime('now')
                             WHERE id = ?
                            """,
                            (
                                source_url, source_format,
                                text, sha, text_id,
                            ),
                        )
                else:
                    text_id = uuid.uuid4().hex
                    conn.execute(
                        """
                        INSERT INTO bill_texts
                          (id, bill_id, version_label, source_url, format,
                           text, text_sha256)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            text_id, bill_id, chosen["label"],
                            source_url, source_format, text, sha,
                        ),
                    )
                if is_dc:
                    dc_documents.record_text_fetch(conn, bill_id, text_id, chosen, roles, last_fetch)
    finally:
        http.close()

    return counts
