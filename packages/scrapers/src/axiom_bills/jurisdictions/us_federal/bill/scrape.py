"""Federal bill scraper (Congress.gov API).

Docs: https://api.congress.gov/

Auth: free API key at https://api.congress.gov/sign-up/. The key goes in
the CONGRESS_API_KEY env var. Generous rate limits (5000/hour).

We pull bills + actions for the current Congress. Bill text versions are
recorded as references (URL + format) but not downloaded here — text
fetch is a separate pipeline stage that runs only on status-changing
events.
"""
from __future__ import annotations

import os
import re
import sys
import time
from datetime import UTC, datetime, time as day_time, timedelta, timezone
from typing import Callable, Iterator
from zoneinfo import ZoneInfo

import httpx

from axiom_bills._common.base import BillScraper, ScrapeFailed
from axiom_bills._common.models import (
    Bill,
    BillAction,
    BillVersion,
    Chamber,
    ScrapeResult,
    Session,
    Sponsor,
)
from axiom_bills._common.status import match_first

from .kind import classify as classify_kind
from .status import PATTERNS

API_ROOT = "https://api.congress.gov/v3"

# Bill type codes Congress.gov uses → our chamber. Joint resolutions are
# either-chamber but originate from one; for the prototype we collapse
# them into the originating chamber's bucket.
TYPE_CHAMBER: dict[str, Chamber] = {
    "hr": Chamber.LOWER,    # House bill
    "s":  Chamber.UPPER,    # Senate bill
    "hjres": Chamber.LOWER,
    "sjres": Chamber.UPPER,
    "hconres": Chamber.LOWER,
    "sconres": Chamber.UPPER,
    "hres": Chamber.LOWER,
    "sres": Chamber.UPPER,
}

# Display formatting: 'hr' + '1234' → 'H.R.1234'
TYPE_DISPLAY: dict[str, str] = {
    "hr": "H.R.", "s": "S.",
    "hjres": "H.J.Res.", "sjres": "S.J.Res.",
    "hconres": "H.Con.Res.", "sconres": "S.Con.Res.",
    "hres": "H.Res.", "sres": "S.Res.",
}

ET = ZoneInfo("America/New_York")
# How many missed bills an ordinary run retries, and until when, to stay inside the
# job's hour. A full refresh has five hours and tries them all.
MAX_RETRIES = 200
RETRY_MINUTES = 20
# After a long list they get this long all the same, or a busy day would stop them.
LEAST_RETRY_MINUTES = 5
# How far before the cursor to read bills listed with a time. Some reach the list late,
# and when the clocks go back, an update after the cursor can show an hour before it.
LIST_OVERLAP = timedelta(hours=2)
BILL_ID = re.compile(rf"({'|'.join(TYPE_CHAMBER)})/[1-9][0-9]{{0,4}}")


def _action_text_chamber(text: str) -> Chamber | None:
    lo = text.lower()
    if "house" in lo:
        return Chamber.LOWER
    if "senate" in lo:
        return Chamber.UPPER
    if "president" in lo:
        return Chamber.EXECUTIVE
    return None


def _parse_action_datetime(action: dict) -> datetime:
    """Congress.gov returns actionDate (always) and actionTime (sometimes)."""
    date_str = action["actionDate"]
    time_str = action.get("actionTime")
    if time_str:
        iso = f"{date_str}T{time_str}"
    else:
        iso = f"{date_str}T00:00:00"
    return datetime.fromisoformat(iso).replace(tzinfo=ET)


def _reason(error: Exception) -> str:
    """Why a request or a bill failed. Leaves out other errors' text, which can hold the API key."""
    if isinstance(error, httpx.HTTPStatusError):
        return f"HTTP {error.response.status_code}"
    return str(error) if isinstance(error, ScrapeFailed) else type(error).__name__


class FederalScraper(BillScraper):
    jurisdiction = "us"
    source_name = "Congress.gov"
    # Congress.gov allows 5,000 requests/hour. 0.2s (18,000/hr) blew
    # through that in ~17 minutes on a full refresh, after which the API
    # stalls connections until the window resets — the run bled out on
    # ReadTimeouts. 0.75s ≈ 4,800/hr stays inside the budget for runs of
    # any length.
    min_interval_per_host = 0.75

    def __init__(self, *, congress: int | None = None, limit: int | None = None,
                 bill_ids: list[str] | None = None,
                 since: datetime | None = None) -> None:
        super().__init__(limit=limit)
        api_key = os.environ.get("CONGRESS_API_KEY")
        if not api_key:
            raise RuntimeError(
                "CONGRESS_API_KEY not set. Get a free key at "
                "https://api.congress.gov/sign-up/"
            )
        self.api_key = api_key
        self.congress = congress or _current_congress()
        # When set, scrape only these specific bills instead of paginating
        # the recent-updates feed. Each id is "<type>/<number>" e.g.
        # "hr/7024". Useful for targeted backfills like pulling a known
        # tax bill into the index.
        self.bill_ids = bill_ids
        self.since = since
        # Bills whose listed date doesn't show that they changed after the cursor. An
        # earlier run may have read them as they are now.
        self.maybe_unchanged: set[str] = set()
        self.pending: list[str] = []  # bills earlier runs missed, longest wait first
        # Remembers the bills this run misses. Without it, the first one ends the run.
        self.save_misses: Callable[[list[str]], None] | None = None
        self.fetched: list[str] = []

    def session(self) -> Session:
        return Session(
            name=f"{_ordinal(self.congress)} Congress",
            is_current=self.congress == _current_congress(),
        )

    def scrape(self) -> ScrapeResult:
        """Bulk-mode entrypoint (used by tests and one-shot backfills).

        Routine refreshes should iterate `bills_iter()` and commit per bill
        so a crash mid-scrape doesn't lose everything.
        """
        return ScrapeResult(
            jurisdiction=self.jurisdiction,
            session=self.session(),
            bills=list(self.bills_iter()),
        )

    def bills_iter(self) -> Iterator[Bill]:
        """Yield bills one at a time. Progress goes to stderr.

        Internal pagination breaks early on the since-cursor so refresh
        runs don't traverse the entire Congress every time.

        Raises ScrapeFailed at the first bill it can't read, unless save_misses is
        set: going on would move the cursor past that bill.
        """
        started = time.monotonic()
        if self.bill_ids:
            bill_ids = [bill_id.strip().lower() for bill_id in self.bill_ids]
        else:
            bill_ids = self._list_bill_ids()
            if self.limit is None:
                # Read it all first: saving only the newest would move the cursor past the rest.
                bill_ids = list(bill_ids)

        relisted: list[str] = []
        if self.pending:
            # Both Congress spellings can supply the same miss. Keep its oldest place.
            self.pending = list(dict.fromkeys(self.pending))
            # Missed bills come last. Those that have changed go first. One that may not have
            # is listed all day, so it waits its turn.
            listed = dict.fromkeys(b for b in bill_ids if b in self.pending)
            changed = [b for b in listed if b not in self.maybe_unchanged]
            bill_ids = [b for b in bill_ids if b not in self.pending] + changed + self.pending
            relisted = changed + [b for b in self.pending if b in listed and b not in changed]

        count, retries, seen, missed, retry_until = 0, 0, set(), [], 0.0
        for bill_id in bill_ids:
            if bill_id in seen:
                continue
            if self.since is not None and bill_id in self.pending:
                now = time.monotonic()
                if not retries:
                    retry_until = max(started + RETRY_MINUTES * 60, now + LEAST_RETRY_MINUTES * 60)
                if retries >= MAX_RETRIES or now >= retry_until:
                    break
                retries += 1
            seen.add(bill_id)
            problem = None if BILL_ID.fullmatch(bill_id) else f"{bill_id!r}: not an id like hr/7024"
            try:
                full = None if problem else self._fetch_bill(bill_id)
            except Exception as error:
                problem = f"{bill_id}: {_reason(error)}"
            if problem:
                if self.save_misses is None:
                    raise ScrapeFailed(f"Couldn't read {problem}")
                print(f"  missed {problem}", file=sys.stderr, flush=True)
                missed.append(bill_id)
                continue
            self.fetched.append(bill_id)
            count += 1
            print(f"  [{count}] {full.number}", file=sys.stderr, flush=True)
            yield full
            if self.limit is not None and not self.bill_ids and count >= self.limit:
                return

        if self.save_misses:
            # A bill listed again but not tried may have a new update to miss. In this order,
            # those that failed again are retried last.
            self.save_misses([*(b for b in relisted if b not in seen), *missed])

    def _get(self, url: str, **params) -> dict:
        """One JSON reply. A failure's message has its status and never the API key."""
        params = {"api_key": self.api_key, "format": "json", **params}
        try:
            response = self.http.get(url, params=params)
        except httpx.HTTPError as error:
            raise ScrapeFailed(_reason(error)) from None
        if not response.is_success:
            raise ScrapeFailed(f"HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError:
            raise ScrapeFailed("a reply that isn't JSON") from None
        return payload if isinstance(payload, dict) else {}

    def _list_bill_ids(self) -> Iterator[str]:
        for place, stub, uncertain in self._list_bills():
            if not (isinstance(stub, dict) and stub.get("type") and stub.get("number")):
                raise ScrapeFailed(f"The bill list has no bill type or number at {place}")
            bill_id = f"{stub['type']}/{stub['number']}".lower()
            if uncertain:
                self.maybe_unchanged.add(bill_id)
            yield bill_id

    def _list_bills(self):
        """Filter each page by elapsed time before deciding whether to request another."""
        cursor = self.since.replace(tzinfo=ET, fold=0).astimezone(UTC) if self.since else None
        past_window = False
        out_of_order = False
        offset = 0
        page_size = 250
        while True:
            url = f"{API_ROOT}/bill/{self.congress}"
            try:
                payload = self._get(url, limit=page_size, offset=offset, sort="updateDate desc")
            except ScrapeFailed as error:
                raise ScrapeFailed(f"Couldn't read the bill list: {error}") from None
            stubs = payload.get("bills")
            if not isinstance(stubs, list):
                raise ScrapeFailed("The bill list reply has no list of bills")
            if not stubs:
                return
            for position, stub in enumerate(stubs, start=1):
                updated = stub.get("updateDate") if isinstance(stub, dict) else None
                uncertain = False
                if cursor and updated:
                    earliest, latest = _parse_update_date(updated)
                    age = cursor - latest
                    if age > LIST_OVERLAP:
                        if _past_list_window(cursor, latest):
                            past_window = True
                        continue
                    uncertain = earliest <= cursor
                if past_window:
                    # A newer entry followed the cutoff. Don't trust later pages to be sorted.
                    out_of_order = True
                yield f"page {offset // page_size + 1}, position {position}", stub, uncertain
            if past_window and not out_of_order:
                return
            offset += page_size
            if self.limit is not None and offset >= self.limit:
                return
            if not payload.get("pagination", {}).get("next"):
                return

    def _fetch_bill(self, bill_id: str) -> Bill:
        bill_type, _, number = bill_id.partition("/")
        chamber = TYPE_CHAMBER[bill_type]

        url = f"{API_ROOT}/bill/{self.congress}/{bill_type}/{number}"
        detail = self._get(url)
        if "bill" not in detail:
            raise ScrapeFailed("no bill in the reply")
        body = detail["bill"]
        got = tuple(str(body.get(key)).lower() for key in ("congress", "type", "number"))
        if got != (str(self.congress), bill_type, number):
            raise ScrapeFailed("the reply is for another bill, or names none")

        actions = list(self._fetch_actions(bill_type, number))
        versions = list(self._fetch_text_versions(bill_type, number))

        sponsors = [
            Sponsor(
                name=s.get("fullName") or s.get("name") or "Unknown",
                role="primary",
                party=s.get("party"),
                # Congress.gov returns district as an int; coerce to str.
                district=str(s.get("district") or s.get("state") or "") or None,
            )
            for s in body.get("sponsors", [])
        ]

        title = body.get("title")
        return Bill(
            jurisdiction=self.jurisdiction,
            session_name=f"{_ordinal(self.congress)} Congress",
            chamber=chamber,
            number=f"{TYPE_DISPLAY[bill_type]}{number}",
            title=title,
            summary=_first_summary(body),
            subjects=_subjects(body),
            sponsors=sponsors,
            source_url=f"https://www.congress.gov/bill/{_ordinal(self.congress)}-congress/"
                       f"{_url_slug(bill_type)}/{number}",
            actions=actions,
            versions=versions,
            kind=classify_kind(title),
        )

    def _fetch_actions(self, bill_type: str, number: int):
        url = f"{API_ROOT}/bill/{self.congress}/{bill_type}/{number}/actions"
        try:
            payload = self._get(url, limit=250)
        except ScrapeFailed as error:
            raise ScrapeFailed(f"its actions: {error}") from None
        if not isinstance(payload.get("actions"), list):
            raise ScrapeFailed("no list of actions in the reply")
        for action in payload["actions"]:
            text = action.get("text", "").strip()
            if not text:
                continue
            yield BillAction(
                occurred_at=_parse_action_datetime(action),
                chamber=_action_text_chamber(text),
                action_text=text,
                normalized_status=match_first(text, PATTERNS),
            )

    def _fetch_text_versions(self, bill_type: str, number: int):
        url = f"{API_ROOT}/bill/{self.congress}/{bill_type}/{number}/text"
        try:
            payload = self.http.get_json(
                url, params={"api_key": self.api_key, "format": "json"}
            )
        except Exception:
            return
        for version in payload.get("textVersions", []):
            label = (version.get("type") or "Unknown").strip().lower().replace(" ", "-")
            for fmt in version.get("formats", []):
                normalized = _normalize_format(fmt.get("type", ""))
                yield BillVersion(
                    label=f"{label}-{normalized}",
                    source_url=fmt["url"],
                    format=normalized,
                )


def _normalize_format(raw: str) -> str:
    """Congress.gov format names → our short keys.

    'Formatted Text' → 'html', 'Formatted XML' → 'xml', etc. Keeps the
    text-fetcher's prefer_format ordering ('html', 'xml', 'txt') working
    without it having to know about Congress.gov-specific labels.
    """
    lower = (raw or "").strip().lower()
    if lower in ("formatted text", "html"):
        return "html"
    if lower in ("formatted xml", "xml", "united states legislative markup"):
        return "xml"
    if lower in ("pdf",):
        return "pdf"
    if lower in ("text", "txt", "plain text"):
        return "txt"
    return lower or "unknown"


def _first_summary(body: dict) -> str | None:
    summaries = body.get("summaries", {})
    if isinstance(summaries, dict):
        items = summaries.get("summary") or summaries.get("count")
    else:
        items = summaries
    if isinstance(items, list) and items:
        return items[0].get("text")
    return None


def _subjects(body: dict) -> list[str]:
    raw = body.get("subjects", {})
    if isinstance(raw, dict):
        legislative = raw.get("legislativeSubjects", []) or []
        policy = raw.get("policyArea", {})
        names = [s.get("name") for s in legislative if s.get("name")]
        if isinstance(policy, dict) and policy.get("name"):
            names.append(policy["name"])
        return names
    return []


def _url_slug(bill_type: str) -> str:
    return {
        "hr": "house-bill",
        "s": "senate-bill",
        "hjres": "house-joint-resolution",
        "sjres": "senate-joint-resolution",
        "hconres": "house-concurrent-resolution",
        "sconres": "senate-concurrent-resolution",
        "hres": "house-resolution",
        "sres": "senate-resolution",
    }.get(bill_type, bill_type)


def _past_list_window(cursor: datetime, latest: datetime) -> bool:
    """Leave a day of slack, even if the list mixes times and plain days."""
    if cursor - latest <= LIST_OVERLAP + timedelta(days=1):
        return False
    # A lower written time can have a -12 offset, or be a whole Washington day.
    # Either can still qualify after an early +14 timestamp.
    west = latest.replace(tzinfo=timezone(timedelta(hours=-12)))
    day = max(latest.date(), latest.astimezone(UTC).date())
    day_end = datetime.combine(day, day_time.max, tzinfo=ET)
    return cursor - max(west, day_end) > LIST_OVERLAP


def _parse_update_date(s: str) -> tuple[datetime, datetime]:
    """Earliest and latest possible instants. Midnight may stand for a whole Washington day."""
    written = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if written.time() == day_time.min:
        start = written.replace(tzinfo=ET)
        return start, datetime.combine(start.date(), day_time.max, tzinfo=ET)
    if written.tzinfo:
        return written, written
    # An hour comes twice in November, and a time without an offset can mean either.
    both = [written.replace(tzinfo=ET, fold=fold).astimezone(UTC) for fold in (0, 1)]
    return min(both), max(both)


def _current_congress() -> int:
    """The Congress sitting now.

    Congresses are biennial starting 1789. The Nth begins at noon in Washington
    on January 3 of 1789 + 2*(N-1): the 119th runs 2025-01-03 → 2027-01-03.
    """
    now = datetime.now(ET)
    year = now.year - ((now.month, now.day, now.hour) < (1, 3, 12))
    return (year - 1789) // 2 + 1


def _ordinal(value: int) -> str:
    suffix = "th" if 10 <= value % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(value % 10, "th")
    return f"{value}{suffix}"
