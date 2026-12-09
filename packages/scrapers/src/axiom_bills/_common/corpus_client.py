"""Read axiom-corpus current_provisions from Supabase.

Anon access is granted via the `corpus` schema profile. We expose:

* `citation_to_path('26 USC 213(a)')` → 'us/statute/26/213/a'
* `fetch('26 USC 213')` → CorpusProvision dataclass, hits Supabase if not
  already cached locally, caches the result.

Caching matters: every bill detail view hits this for every cited
section, and the data only changes when axiom-corpus does a new release.
`fetch(..., force=True)` (Python-level only) busts the cache when
corpus ships a new version.
"""
from __future__ import annotations

import os
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import product

import httpx

from .citation_scope import has_invalid_subdivisions, is_session_law_note, normalize_citation
from .db import DEFAULT_DB, connect


class CorpusUnavailable(RuntimeError):
    """The corpus service errored (network/5xx/auth) — NOT a miss.

    Callers must not treat this as "not in corpus": recomputing diffs
    with every section marked not-in-corpus and syncing that up would
    erase good data. Failing the run loudly preserves the previous
    state instead.
    """


SUPABASE_URL = os.environ.get(
    "AXIOM_CORPUS_SUPABASE_URL",
    "https://swocpijqqahhuwtuahwc.supabase.co",
)
SUPABASE_KEY = os.environ.get(
    "AXIOM_CORPUS_SUPABASE_KEY",
    # Same anon key used by axiom-foundation.org. Read-only via the corpus
    # schema profile; safe to commit. Override via env if needed.
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6InN3b2NwaWpxcWFoaHV3dHVhaHdjIiwicm9sZSI6ImFub24iLCJpYXQiOjE3NzczMzU3NzcsImV4cCI6MjA5MjkxMTc3N30.spiF6Z6LLJmETL8eI0z_QbwgXce7J5CIqHTiXZ6K9Zk",
)


@dataclass
class CorpusProvision:
    citation_path: str
    citation: str
    jurisdiction: str
    doc_type: str
    heading: str | None
    body: str | None
    effective_date: str | None
    source_url: str | None
    has_rulespec: bool
    # True when this is the exact citation_path the bill targets; False
    # when we fell back to an ancestor (corpus didn't have the subsection).
    is_exact_match: bool = True
    # When this text came from the corpus (UTC, ISO 8601). For a row read
    # from the local cache that is the original fetch, not this run.
    fetched_at: str | None = None


# 'us/statute/26/213(a)(1)' is the canonical Axiom citation_path. Our
# extracted citation is '26 USC 213(a)(1)'. Map back and forth.
USC_CITATION_RE = re.compile(
    # Section identifier allows lowercase or uppercase letters (up to 3)
    # and an optional hyphenated suffix — corpus stores rows for
    # `2 USC 168a`, `42 USC 300hh-14`, etc. The amendment-block
    # parser produces these forms; the path normalizer must match.
    r"^(?P<title>\d+)\s+USC\s+"
    # Corpus renders the suffix separator as an en dash in places
    # ("1396u\u20131"), so accept the whole hyphen/dash family — a citation
    # we cannot parse here never reaches corpus at all.
    r"(?P<section>\d+[a-zA-Z]{0,3}(?:[-\u2010-\u2015]\d+[a-zA-Z]{0,3})?)"
    r"(?P<sub>(?:\([^)]+\))*)$"
)
CFR_CITATION_RE = re.compile(
    r"^(?P<title>\d+)\s+CFR\s+(?P<part>\d+)\.(?P<section>\d+[a-zA-Z]{0,3})"
    r"(?P<sub>(?:\([^)]+\))*)$"
)


def citation_to_path(citation: str) -> str | None:
    """Normalized citation → Axiom citation_path. Returns None if unmappable.

    Axiom corpus stores nested levels as separate path segments — each
    `(X)` in the citation becomes `/X` in the path. So
        '26 USC 213'         → 'us/statute/26/213'
        '26 USC 213(a)'      → 'us/statute/26/213/a'
        '26 USC 213(a)(1)'   → 'us/statute/26/213/a/1'
        '7 CFR 273.3(b)(2)'  → 'us/regulation/7/273/3/b/2'
    Earlier versions kept the parens inline, which never matched corpus.
    The corpus also splits a CFR part and section into two segments: no
    US regulation row carries a dotted 'part.section' segment.
    """
    if is_session_law_note(citation):
        # Only note paths use the stricter label grammar and marker aliases.
        if has_invalid_subdivisions(citation):
            return None
        citation = re.sub(r" note\s*(?=\(|$)", "(note)", normalize_citation(citation), count=1)
    m = USC_CITATION_RE.match(citation)
    if m:
        title = m.group("title")
        section = m.group("section")
        subs = re.findall(r"\(([^)]+)\)", m.group("sub") or "")
        parts = [title, section, *subs]
        return "us/statute/" + "/".join(parts)
    m = CFR_CITATION_RE.match(citation)
    if m:
        title = m.group("title")
        part = m.group("part")
        section = m.group("section")
        subs = re.findall(r"\(([^)]+)\)", m.group("sub") or "")
        head = f"us/regulation/{title}/{part}/{section}"
        return head + ("/" + "/".join(subs) if subs else "")
    return None


def _row_to_provision(row: sqlite3.Row | dict) -> CorpusProvision:
    return CorpusProvision(
        citation_path=row["citation_path"],
        citation=row["citation"] if "citation" in row.keys() else "",
        jurisdiction=row["jurisdiction"],
        doc_type=row["doc_type"],
        heading=row["heading"],
        body=row["body"],
        effective_date=row["effective_date"],
        source_url=row["source_url"],
        has_rulespec=bool(row["has_rulespec"]),
        fetched_at=_iso_utc(
            row["fetched_at"] if "fetched_at" in row.keys() else None),
    )


def _iso_utc(stamp: str | None) -> str | None:
    """SQLite's `datetime('now')` ('2026-07-02 13:58:48', UTC) as ISO 8601."""
    if not stamp:
        return None
    if "T" in stamp:
        return stamp
    return stamp.replace(" ", "T") + "+00:00"


def _cached(citation_path: str, db_path: str = DEFAULT_DB) -> CorpusProvision | None:
    aliases = corpus_path_aliases(citation_path)
    placeholders = ", ".join("?" for _ in aliases)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            f"""SELECT * FROM corpus_provisions WHERE citation_path IN ({placeholders})
                ORDER BY citation_path != ?, citation_path LIMIT 1""",
            (*aliases, citation_path),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    return _row_to_provision(row)


_RETRY_STATUS = {408, 429, 500, 502, 503, 504}


def _fetch_supabase(citation_path: str) -> CorpusProvision | None:
    """Hit the `current_provisions` view in the corpus schema.

    Returns None only for a genuine miss (empty result). Transient
    failures are retried with backoff; a request that still fails —
    or any non-retriable error status — raises CorpusUnavailable so
    the caller aborts instead of misreading an outage as "not in
    corpus".
    """
    url = f"{SUPABASE_URL}/rest/v1/current_provisions"
    aliases = corpus_path_aliases(citation_path)
    path_filter = f"eq.{citation_path}" if len(aliases) == 1 else f"in.({','.join(aliases)})"
    params = {
        "citation_path": path_filter,
        "select": "citation_path,jurisdiction,doc_type,heading,body,effective_date,source_url,has_rulespec",
    }
    headers = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Accept-Profile": "corpus",
    }
    attempts = 3
    response = None
    for attempt in range(attempts):
        try:
            response = httpx.get(url, params=params, headers=headers, timeout=10.0)
        except httpx.RequestError as exc:
            if attempt == attempts - 1:
                raise CorpusUnavailable(
                    f"corpus request failed for {citation_path}: {exc}"
                ) from exc
            time.sleep(1.5 * (2 ** attempt))
            continue
        if response.status_code in _RETRY_STATUS and attempt < attempts - 1:
            time.sleep(1.5 * (2 ** attempt))
            continue
        break
    if response is None or response.status_code != 200:
        raise CorpusUnavailable(
            f"corpus returned {response.status_code if response else '?'} "
            f"for {citation_path}: {(response.text[:200] if response else '')}"
        )
    rows = response.json()
    if not rows:
        return None
    row = rows[0] if len(aliases) == 1 else min(
        rows, key=lambda r: (r["citation_path"] != citation_path, r["citation_path"])
    )
    return CorpusProvision(
        citation_path=row["citation_path"],
        citation="",   # filled in by caller before caching
        jurisdiction=row["jurisdiction"],
        doc_type=row["doc_type"],
        heading=row.get("heading"),
        body=row.get("body"),
        effective_date=row.get("effective_date"),
        source_url=row.get("source_url"),
        has_rulespec=bool(row.get("has_rulespec")),
    )


def _statute_note_index(segments: list[str]) -> int | None:
    if segments[:2] != ["us", "statute"]:
        return None
    return next((i for i in range(4, len(segments)) if segments[i].lower() == "note"), None)


_NOTE_MARKER_CASES = tuple("".join(letters) for letters in product("Nn", "Oo", "Tt", "Ee"))


def corpus_path_aliases(path: str) -> tuple[str, ...]:
    """List the exact path and aliases that vary only the statute note marker."""
    segments = path.split("/")
    note_index = _statute_note_index(segments)
    if note_index is None:
        return (path,)
    marker = segments[note_index]
    return (path, *(
        "/".join((*segments[:note_index], spelling, *segments[note_index + 1:]))
        for spelling in _NOTE_MARKER_CASES if spelling != marker
    ))


def is_corpus_note_path(path: str) -> bool:
    """Whether a path explicitly identifies a session-law document."""
    return path.startswith("us/session-law/") or _statute_note_index(path.split("/")) is not None


def _parent_paths(path: str) -> list[str]:
    """Generate ancestor citation_paths to fall back to.

    `us/statute/26/3121/a/1` → ['us/statute/26/3121/a', 'us/statute/26/3121'].
    The corpus often stores text at the section level only; a bill citing
    a deeper sub-element still wants the surrounding section's body.

    The walk stops at the section, never above it. A statute section is
    the 4th segment (`us/statute/<title>/<section>`); a regulation section
    is the 5th (`us/regulation/<title>/<part>/<section>`), so a CFR
    citation never falls back to its whole part. For a statute note, the
    /note segment is the document root.
    """
    segments = path.split("/")
    floor = 5 if len(segments) > 1 and segments[1] == "regulation" else 4
    note_index = _statute_note_index(segments)
    if note_index is not None:
        floor = note_index + 1
    if len(segments) <= floor:
        return []
    out: list[str] = []
    for i in range(len(segments) - 1, floor - 1, -1):
        out.append("/".join(segments[:i]))
    return out


def is_exact_provision(citation: str, provision: CorpusProvision) -> bool:
    """Require path-level proof for note rows."""
    if not is_session_law_note(citation):
        return provision.is_exact_match and not is_corpus_note_path(provision.citation_path)
    path = citation_to_path(citation)
    return bool(path and provision.is_exact_match
                and provision.citation_path in corpus_path_aliases(path))


def is_compatible_provision(citation: str, provision: CorpusProvision) -> bool:
    """Keep a note row within its requested document boundary."""
    if not is_session_law_note(citation):
        return not is_corpus_note_path(provision.citation_path)
    path = citation_to_path(citation)
    return bool(path and any(
        provision.citation_path in corpus_path_aliases(candidate)
        for candidate in (path, *_parent_paths(path))
    ))


def corpus_path_matches_note(citation: str, path: str) -> bool:
    """Validate the corpus path associated with a stored note citation."""
    if not is_session_law_note(citation):
        return False
    note_path = citation_to_path(citation)
    if note_path is None:
        return False
    if path.startswith("us/session-law/"):
        # These paths name the session law directly. The stored citation
        # supplies the association with its codified location.
        return True
    segments = path.split("/")
    note_index = _statute_note_index(segments)
    if note_index is None:
        return False
    segments[note_index] = "note"
    return "/".join(segments) in [note_path, *_parent_paths(note_path)]


# In-process negative cache: citation_paths corpus has told us it
# doesn't have this run. Misses aren't stored in SQLite (a corpus
# release could add them), but within one run every bill citing the
# same absent section re-asked — hundreds of pointless requests.
_MISS_CACHE: set[str] = set()


def fetch(citation: str, *, force: bool = False,
          db_path: str = DEFAULT_DB) -> CorpusProvision | None:
    """Fetch a corpus provision for a normalized citation; cache on hit.

    Falls back to ancestor citation_paths when the exact one isn't in
    corpus — corpus often stores body text at section granularity even
    when our bill cites a subsection. Raises CorpusUnavailable when the
    service is erroring (never conflated with a miss).
    """
    path = citation_to_path(citation)
    if path is None:
        return None

    candidates = [path, *_parent_paths(path)]
    for try_path in candidates:
        is_exact = try_path == path
        if not force:
            if try_path in _MISS_CACHE:
                continue
            cached = _cached(try_path, db_path=db_path)
            if cached is not None:
                cached.is_exact_match = is_exact
                return cached
        fresh = _fetch_supabase(try_path)
        if fresh is None:
            _MISS_CACHE.add(try_path)
            continue
        if (is_corpus_note_path(try_path) or is_corpus_note_path(fresh.citation_path)
                ) and fresh.citation_path not in corpus_path_aliases(try_path):
            raise CorpusUnavailable(f"corpus returned an unrelated path for {try_path}")
        fresh.citation = citation
        fresh.is_exact_match = is_exact
        # One clock for the returned object and the cache row: stamping
        # the row with SQLite's datetime('now') could land on the other
        # side of midnight and give the same text two dates.
        fresh.fetched_at = datetime.now(timezone.utc).isoformat(
            timespec="seconds")
        with connect(db_path) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO corpus_provisions
                  (citation_path, citation, jurisdiction, doc_type, heading,
                   body, effective_date, source_url, has_rulespec, fetched_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fresh.citation_path,
                    fresh.citation,
                    fresh.jurisdiction,
                    fresh.doc_type,
                    fresh.heading,
                    fresh.body,
                    fresh.effective_date,
                    fresh.source_url,
                    1 if fresh.has_rulespec else 0,
                    fresh.fetched_at,
                ),
            )
        return fresh
    return None


def fetch_for_bill_citations(bill_id: str, db_path: str = DEFAULT_DB) -> list[CorpusProvision]:
    """Fetch all corpus provisions for a bill's citations."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT DISTINCT citation FROM bill_citations WHERE bill_id = ?",
            (bill_id,),
        ).fetchall()
    finally:
        conn.close()
    out: list[CorpusProvision] = []
    for row in rows:
        prov = fetch(row["citation"], db_path=db_path)
        if prov is not None:
            out.append(prov)
    return out
