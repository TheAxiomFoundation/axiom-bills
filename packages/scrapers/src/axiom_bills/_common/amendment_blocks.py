"""Structured amendment-block parser AND applier.

Replaces the citation-window scanner in ``amendments.py``. Federal bills
follow a consistent grammar:

    Section <X> of the <Act> (<title> U.S.C. <section>) is amended—
        (1) [in <scope-qualifier>,] by <verb> <operand1> [and <verb2> <operand2>];
        (2) by <verb> <operand>;
        ...
        (N) in <inner scope>—
                (A) by <verb> ...;
                (B) by <verb> ...;

The pipeline this module produces:

    bill_text → list[AmendmentBlock] → for each: corpus fetch → apply →
    diff. Each block is one amendment with one target; each Op inside
    knows its precise scope (block target + any narrowing prefix).

Design choices:

* Target-first: the parser does not extract citations from arbitrary
  bill prose. Citations come only from amendment block headers. This
  fixes the duplicate-tab bug (`16 USC 1533` + `16 USC 1533(a)` both
  showing up as separate sections for the same amendment) by
  construction.

* Scope-aware: "in paragraph (1), by striking X and inserting Y" emits
  an Op with target = block_target + (1), not just block_target. The
  applier then narrows its substring replacement to that paragraph's
  slice rather than the whole subsection.

* Verb kinds: strike-insert, strike, add-end, insert-after, amend-to-read,
  repeal, redesignate. Each is a concrete corpus-text manipulation.

* Failures are first-class. When we can't parse an amendment block (or
  a leaf operation inside one) we record it on the block's
  ``parse_warnings`` list with the raw text. The frontend surfaces
  these so a human reviewer can see what we missed instead of having
  the bill silently appear "no diff detected."
"""
from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field

from .citation_scope import (
    USC_ABBREVIATION_PATTERN,
    USC_NOTE_MARKER_PATTERN,
    USC_SECTION_PREFIX_PATTERN,
    is_ancestor,
    is_session_law_note,
    normalize_citation,
)
from .citations import SUBDIVISION_LABEL_PATTERN, USC_SECTION_PATTERN
from .corpus_client import _parent_paths, citation_to_path, corpus_path_aliases


# ────────────────────────────────────────────────────────────────────
#  Data model
# ────────────────────────────────────────────────────────────────────

OpKind = str  # 'strike-insert' | 'strike' | 'add-end' | 'insert-after'
              # | 'amend-to-read' | 'repeal' | 'redesignate' | 'unknown'


@dataclass
class Op:
    kind: OpKind
    target: str                     # normalized citation, e.g. '16 USC 1533(a)(1)'
    needle: str = ""
    payload: str = ""
    anchor: str = ""                # for insert-after: the text we insert after
    redesignate_to: str = ""        # for redesignate
    at_end: bool = False            # operand sits at the tail of the scope
    raw: str = ""                   # the verbatim bill substring this came from
    # How the applier established this op's scope. Set during apply, not
    # parse: 'corpus' = an exact corpus row addressed the target;
    # 'sliced' = we fell back to marker heuristics over prose;
    # 'block' = the op targets the exact fetched block. Consumers surface
    # 'sliced' so a heuristic scope is never mistaken for a verified one.
    scope_source: str = ""
    scope_path: str | None = None


@dataclass
class AmendmentBlock:
    target: str                     # base target citation
    operations: list[Op] = field(default_factory=list)
    raw: str = ""
    parse_warnings: list[str] = field(default_factory=list)


# ────────────────────────────────────────────────────────────────────
#  Lexer helpers — quotes
# ────────────────────────────────────────────────────────────────────

_OPEN_Q  = r"(?:``|[\"“])"
_CLOSE_Q = r"(?:''|[\"”])"
QUOTED = _OPEN_Q + r"(?P<q>.*?)" + _CLOSE_Q


def _take_quoted(s: str) -> tuple[str, int] | None:
    m = re.match(QUOTED, s, re.DOTALL)
    if m is None:
        return None
    return m.group("q"), m.end()


def _norm_ws(s: str) -> str:
    """Collapse all whitespace runs (including newlines + indents) to a
    single space, and strip. Used everywhere we need to match a quoted
    bill needle against corpus text — GPO bill quotes wrap at ~70 cols
    with 8-space indent, while corpus stores body text as one flowing
    line per subsection. Without normalization the substring search
    fails on real bills like the LIZARD Act.
    """
    return re.sub(r"\s+", " ", s).strip()


def _norm_index(haystack: str) -> tuple[str, list[int]]:
    """Whitespace-collapsed form of `haystack` plus a parallel index map.

    ``index_map[i]`` is the offset in the ORIGINAL string of the
    normalized character ``i``, so a match found in normalized space can
    be mapped back to real offsets.
    """
    norm_chars: list[str] = []
    index_map: list[int] = []
    prev_ws = True   # treat the start as if preceded by whitespace so we
                     # don't emit a leading space
    for i, ch in enumerate(haystack):
        if ch.isspace():
            if prev_ws:
                continue
            norm_chars.append(" ")
            index_map.append(i)
            prev_ws = True
        else:
            norm_chars.append(ch)
            index_map.append(i)
            prev_ws = False
    while norm_chars and norm_chars[-1] == " ":
        norm_chars.pop()
        index_map.pop()
    return "".join(norm_chars), index_map


def _is_word_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def _norm_spans(haystack: str, needle: str, *,
                bounded: bool = True) -> list[tuple[int, int]]:
    """All whitespace-tolerant occurrences of `needle`, as (start, end)
    offsets into the ORIGINAL `haystack`.

    With bounded=True (the default) an occurrence is skipped when it
    merely continues a word. Bills routinely strike bare function words
    — "by striking `and` at the end" — and an unbounded substring search
    matches the "and" inside "standard", silently rewriting "the
    standard deduction" as "the stard deduction". Only the sides where
    the needle itself begins or ends on a word character are
    constrained, so needles that start or end on punctuation (".",
    ", and", "(2)") still match as before.
    """
    if not needle:
        return []
    needle_norm = _norm_ws(needle)
    if not needle_norm:
        return []

    norm_text, index_map = _norm_index(haystack)
    width = len(needle_norm)
    spans: list[tuple[int, int]] = []
    pos = norm_text.find(needle_norm)
    while pos >= 0:
        stop = pos + width
        ok = True
        if bounded:
            if (_is_word_char(needle_norm[0]) and pos > 0
                    and _is_word_char(norm_text[pos - 1])):
                ok = False
            if (ok and _is_word_char(needle_norm[-1]) and stop < len(norm_text)
                    and _is_word_char(norm_text[stop])):
                ok = False
        if ok:
            spans.append((index_map[pos], index_map[stop - 1] + 1))
        pos = norm_text.find(needle_norm, pos + 1)
    return spans


def _norm_find(haystack: str, needle: str, *, bounded: bool = True) -> int:
    """Start offset of the first acceptable occurrence, or -1."""
    spans = _norm_spans(haystack, needle, bounded=bounded)
    return spans[0][0] if spans else -1


def _norm_replace(haystack: str, needle: str, payload: str, *,
                  bounded: bool = True) -> tuple[str, bool]:
    """Whitespace-tolerant, word-boundary-aware single replace.

    Returns (new_haystack, True) on success or (haystack, False) on miss.
    """
    spans = _norm_spans(haystack, needle, bounded=bounded)
    if not spans:
        return haystack, False
    start, end = spans[0]
    return haystack[:start] + payload + haystack[end:], True


def _replace_trailing(haystack: str, needle: str,
                      payload: str) -> tuple[str, bool]:
    """Replace `needle` where it sits at the very end of `haystack`.

    "by striking the period at the end and inserting ``, and''" names a
    position, not the first match — replacing the first "." in the scope
    rewrites the wrong sentence.
    """
    needle_norm = _norm_ws(needle)
    if not needle_norm:
        return haystack, False
    stripped = haystack.rstrip()
    if not stripped.endswith(needle_norm):
        return haystack, False
    tail = haystack[len(stripped):]
    return stripped[:len(stripped) - len(needle_norm)] + payload + tail, True


# A needle is "ambiguous" when it carries no distinguishing content — a
# short run of ordinary words. Striking such a needle from an unnarrowed
# scope that contains several of them is a coin flip, so we decline
# rather than guess. Needles carrying a number, dollar sign, or percent
# are specific enough that the first match is reliable.
_SPECIFIC_NEEDLE_RE = re.compile(r"[0-9$%]")


def _is_ambiguous_needle(needle: str) -> bool:
    norm = _norm_ws(needle)
    return len(norm) <= 12 and not _SPECIFIC_NEEDLE_RE.search(norm)


# ────────────────────────────────────────────────────────────────────
#  Citation utilities
# ────────────────────────────────────────────────────────────────────

# Common federal act-name → USC title map. Inferred from the bill's
# "of the <Act>" phrasing when there's no explicit U.S.C. parenthetical.
# Expanded based on a drift survey across 800 federal bills; covers the
# top unresolved act names. House Rules and similar non-USC sources are
# intentionally absent — they can't be mapped to corpus.
ACT_TO_TITLE: dict[str, str] = {
    "internal revenue code":            "26",
    "social security act":              "42",
    "food and nutrition act":           "7",
    "affordable care act":              "42",
    "patient protection and affordable care act": "42",
    "endangered species act":           "16",
    "fair labor standards act":         "29",
    "americans with disabilities act":  "42",
    "public health service act":        "42",
    "higher education act":             "20",
    "immigration and nationality act":  "8",
    "tariff act":                       "19",
    "communications act":               "47",
    "housing and community development act": "42",
    "fair credit reporting act":        "15",
    "electronic fund transfer act":     "15",
    "energy independence and security act": "42",
    "infrastructure investment and jobs act": "23",
    "intermodal surface transportation efficiency act": "23",
    "rural electrification act":        "7",
    "civil rights act":                 "42",
    "protecting access to medicare act": "42",
    "water infrastructure improvements for the nation act": "33",
    "food security act":                "16",
    "farm security and rural investment act": "7",
}

# Acts whose section numbers are the Code section numbers of the mapped
# title, so "section 24 of the Internal Revenue Code" is 26 U.S.C. 24.
# Every other act in ACT_TO_TITLE is classified into its title section by
# section under different numbers: Social Security Act §223 is
# 42 U.S.C. 423 and §1837 is 42 U.S.C. 1395p; Food and Nutrition Act §5
# is 7 U.S.C. 2014. Reusing such an act's own section number cites a
# section that doesn't exist or an unrelated one (#117), so only these
# acts may turn an act section into a Code citation.
CODE_ALIGNED_ACTS: frozenset[str] = frozenset({"internal revenue code"})


def _act_key(act_text: str) -> str | None:
    """The ACT_TO_TITLE key an act name matches, or None."""
    act = re.sub(r"\s+", " ", act_text).lower().strip()
    for key in ACT_TO_TITLE:
        if key in act:
            return key
    return None

# "Section 1533(a) of the Endangered Species Act of 1973 (16 U.S.C. 1533(a)) is amended"
#
# Match the citation at the start of an outer parenthetical. Subdivision
# labels are single tokens. Read through any note marker before checking
# for an editorial trailer, since a comma can introduce either one.
_USC_SUBSCRIPT = rf"\s*\((?!\s*note\s*\))\s*{SUBDIVISION_LABEL_PATTERN}\s*\)"
_USC_TARGET_RE = re.compile(
    rf"\s*(?P<title>\d{{1,2}})\s*{USC_ABBREVIATION_PATTERN}[\s§]*"
    rf"{USC_SECTION_PREFIX_PATTERN}[\s§]*(?P<sect>{USC_SECTION_PATTERN})"
    rf"(?P<sub>(?:{_USC_SUBSCRIPT})*)"
    rf"(?P<note>{USC_NOTE_MARKER_PATTERN}(?:{_USC_SUBSCRIPT})*)?"
    r"(?:\s+et\s+seq\.?)?",
    re.IGNORECASE,
)
_CITATION_CONNECTOR = r"(?:(?:and/or|and|or|through|to|as\s+well\s+as)(?:\s+also)?\b|&)"
_ADDITIONAL_CITATION = (
    rf"§|\d+\s*{USC_ABBREVIATION_PATTERN}"
    rf"|{USC_SECTION_PATTERN}(?={USC_NOTE_MARKER_PATTERN}|\s*(?:$|[,;.()]|{_CITATION_CONNECTOR}))"
    r"|(?:sec(?:tions?)?\.?|subsections?|paragraphs?|subparagraphs?|"
    r"clauses?|subclauses?)\s*[\d(§]"
)
_COORDINATED_CITATION_RE = re.compile(
    rf"(?:{_CITATION_CONNECTOR}\s*)?(?:\(|{_ADDITIONAL_CITATION})",
    re.IGNORECASE,
)
_COORDINATED_OUTER_CITATION_RE = re.compile(
    rf"\s*(?:[,;]\s*(?:{_CITATION_CONNECTOR}\s*)?|{_CITATION_CONNECTOR}\s*)"
    rf"(?:{_USC_SUBSCRIPT}|(?:\(\s*)*(?:{_ADDITIONAL_CITATION}))",
    re.IGNORECASE,
)

# "Section X of title N, United States Code, is amended" — direct USC
# reference without a parenthetical. Common when the bill amends a
# codified statute that has no popularly-named act (e.g. Title 5 civil
# service, Title 10 armed forces, Title 49 transportation).
_USC_TITLE_REFERENCE = r"title\s+(?P<title>\d{1,2})\s*,\s*United\s+States\s+Code"
_TITLE_USC_DIRECT_RE = re.compile(
    rf"of\s+{_USC_TITLE_REFERENCE}",
    re.IGNORECASE,
)

# Fallback when there's no USC parenthetical or direct title reference:
# pull the act name. Tokens can be:
#   * Capitalized words ("Water", "Infrastructure")
#   * Initials with a trailing period ("M.", "S.") — for personal-name
#     acts like "James M. Inhofe National Defense Authorization Act"
#   * Lowercase connectors (for, of, the, and, in, on, to, a)
_ACT_RE = re.compile(
    r"\bof\s+the\s+(?P<act>"
    r"(?:[A-Z][a-zA-Z]*\.?"
        r"|(?:for|of|the|and|in|on|to|a)"
    r")(?:\s+(?:[A-Z][a-zA-Z]*\.?"
        r"|(?:for|of|the|and|in|on|to|a)"
    r"))*\s+(?:Act|Code))"
    r"(?:\s+of\s+\d{4})?"
    r"(?:\s+for\s+Fiscal\s+Year\s+\d{4})?",
)


def _normalize_subscripts(raw: str) -> str:
    """`(a) (1) (B)` → `(a)(1)(B)`."""
    if not raw:
        return ""
    return re.sub(r"\s*\(\s*", "(", re.sub(r"\s*\)\s*", ")", raw))


# A quoted needle or replacement can contain a literal unpaired paren.
_PAREN_OR_QUOTE_RE = re.compile(rf"{QUOTED}|[()]", re.DOTALL)


def _outer_parenthetical_spans(text: str) -> Iterator[tuple[int, int]]:
    """Yield offsets for each balanced, top-level parenthetical's contents."""
    depth = 0
    for token in _PAREN_OR_QUOTE_RE.finditer(text):
        if token[0] == "(":
            if depth == 0:
                start = token.end()
            depth += 1
        elif token[0] == ")" and depth:
            depth -= 1
            if depth == 0:
                yield start, token.start()


def _usc_header_citations(header: str) -> Iterator[tuple[re.Match[str], int]]:
    for start, end in _outer_parenthetical_spans(header):
        if match := _USC_TARGET_RE.match(header[start:end]):
            yield match, end


# "of such title" / "of such Code" — chain-reference to the previously-
# resolved title in the same bill. Common after the first block has
# established the title via a (T U.S.C. M) parenthetical.
_CHAIN_REF_RE = re.compile(
    r"of\s+such\s+(?:title|Code)",
    re.IGNORECASE,
)

# Patterns that identify references to non-USC document sets, so we can
# tag them honestly rather than reporting "unresolved citation".
_DC_CODE_RE = re.compile(r"D\.?C\.?\s+Official\s+Code", re.IGNORECASE)
_HOUSE_RULE_RE = re.compile(r"Rule\s+\w+\s+of\s+the\s+Rules\s+of\s+the\s+House", re.IGNORECASE)
_HOUSE_RESOLUTION_RE = re.compile(r"House\s+Resolution\s+\d+", re.IGNORECASE)
_PUBLIC_LAW_RE = re.compile(r"Public\s+Law\s+\d+[-–]\d+", re.IGNORECASE)


def _classify_non_usc(header_text: str, sect: str) -> str | None:
    """Pin a useful category onto an otherwise unresolved block.

    Returns a marker like `dccode:1-206.02` so downstream consumers
    show the right framing ("D.C. Code amendment — not diffable
    against axiom-corpus") rather than a generic parse failure.
    """
    if _DC_CODE_RE.search(header_text):
        m = re.search(r"sec\.\s*([\w\-.]+)", header_text, re.IGNORECASE)
        return f"dccode:{m.group(1)}" if m else "dccode:?"
    if _HOUSE_RULE_RE.search(header_text):
        return "houserule"
    if _HOUSE_RESOLUTION_RE.search(header_text):
        return "houseres"
    if _PUBLIC_LAW_RE.search(header_text):
        m = _PUBLIC_LAW_RE.search(header_text)
        return f"publiclaw:{m.group(0).replace('Public Law ', 'PL')}"
    # Bare "Section X is amended" with no context — we know there's a
    # section number but not its title. Mark as unscoped so the UI
    # can show it as "amends an unidentified federal section."
    if sect:
        return f"unscoped:{sect}"
    return None


# Whole-act amendments: "The <Act> is amended by adding at the end the
# following new section:". The bill is adding a brand-new section,
# nothing to diff against. Detect and mark.
_WHOLE_ACT_AMEND_RE = re.compile(
    r"(?P<header>"
    r"The\s+(?P<act>[A-Z][^.\n]{5,150}?(?:Act|Code))"
    rf"(?:[^.\n]*?\((?P<title>\d{{1,2}})\s*{USC_ABBREVIATION_PATTERN}[^)]*\))?"
    r"[^.\n]*?)"
    r"\s+is\s+amended\s+by\s+adding\s+at\s+the\s+end\s+the\s+following"
    r"\s+new\s+section\s*:",
    re.IGNORECASE | re.DOTALL,
)


def _resolve_target(header_text: str, section_with_subs: str,
                    context_title: str | None = None,
                    chain_title: str | None = None,
                    *, leading_subdivisions: str = "", warnings: list[str]) -> str | None:
    """Resolve a block header to a normalized USC citation.

    Priority order:
      1. The outer parenthetical starting with a USC citation closest to
         "is amended" (rightmost).
      2. A "title N, United States Code" direct reference — bills
         amending uncodified titles (10, 40, 49, 54) often use this
         form instead of a parenthetical.
      3. An "of the <Act>" fallback mapping the act name to a title —
         only for acts in CODE_ALIGNED_ACTS. Any other mapped act
         leaves the target unresolved: its section numbers are not
         its Code section numbers.
      4. "of such title" / "of such Code" → use `chain_title`, the
         title resolved by the most recent previous block in the bill.
      5. A bill-level `context_title` (e.g. "Amendment of 1986 Code"
         establishes IRC for the whole bill), for headers that name
         no act.
    """
    _, opening, labels = section_with_subs.partition("(")
    header_subdivisions = opening + labels
    if not re.fullmatch(rf"(?:\({SUBDIVISION_LABEL_PATTERN}\))*", header_subdivisions):
        warnings.append("malformed subdivision in amendment header")
        return f"unresolved:{section_with_subs}"

    # The header regex can leave an unterminated subdivision candidate
    # in its free-text gap. Never resolve a broader target from that gap.
    depth = 0
    for token in _PAREN_OR_QUOTE_RE.finditer(header_text):
        if token[0] == "(":
            depth += 1
        elif token[0] == ")":
            depth -= 1
            if depth < 0:
                break
    if depth != 0:
        warnings.append("malformed subdivision in amendment header")
        return f"unresolved:{section_with_subs}"

    citation = None
    for m, end in _usc_header_citations(header_text):
        trailer = m.string[m.end():].strip()
        if _COORDINATED_OUTER_CITATION_RE.match(header_text, end + 1) or (
            trailer.startswith((",", ";"))
            and _COORDINATED_CITATION_RE.match(trailer[1:].lstrip())
        ):
            warnings.append("coordinated citations in amendment header")
            return f"unresolved:{section_with_subs}"
        if trailer not in ("", ".") and not trailer.startswith((",", ";")):
            warnings.append("unparsed text after USC citation in amendment header")
            return f"unresolved:{section_with_subs}"
        citation = m, end

    if citation:
        m, end = citation
        target = f"{m['title']} USC {m['sect']}{_normalize_subscripts(m['sub'])}"
        if not m["note"]:
            return target

        if _HEADER_SUBDIVISION_RE.match(header_text, end + 1):
            warnings.append("unresolved subdivision after USC note citation in amendment header")
            return f"unresolved:{section_with_subs}"

        note_target = normalize_citation(target + m["note"])
        note_subdivisions = note_target.partition(" note")[2]
        if not header_subdivisions or note_subdivisions == header_subdivisions:
            return note_target

        # The USC subdivisions before `note` address its anchor. Session-law
        # subdivisions named on the section need an explicit matching path.
        # A leading qualifier can supply the path when it is the only scope.
        if (
            note_subdivisions
            or header_subdivisions != leading_subdivisions
            or not re.fullmatch(rf"(?:{_USC_SUBSCRIPT})+", leading_subdivisions)
        ):
            return f"unresolved:{section_with_subs}"
        return note_target + leading_subdivisions

    m = _TITLE_USC_DIRECT_RE.search(header_text)
    if m:
        return f"{m.group('title')} USC {section_with_subs}"

    m = _ACT_RE.search(header_text)
    if m:
        # _act_key normalizes whitespace — GPO line wraps inject
        # newlines into the captured act name.
        key = _act_key(m.group("act"))
        if key is not None:
            if key in CODE_ALIGNED_ACTS:
                return f"{ACT_TO_TITLE[key]} USC {section_with_subs}"
            # A known act whose numbering differs from the Code's. With
            # no section-level classification table, any Code section we
            # built from its section number would be a guess (#117).
            return None

    if chain_title and _CHAIN_REF_RE.search(header_text):
        return f"{chain_title} USC {section_with_subs}"

    # The header names an Act we couldn't place (e.g. "Section 1 of the
    # Act of July 31, 1947" with an et-seq parenthetical we also missed,
    # or "Section 1837 of such Act"). Falling through to the bill-level
    # context title fabricated confident wrong citations ("26 USC 1",
    # "42 USC 1837") — worse than admitting the target is unresolved. A
    # context title only ever comes from a Code-aligned act, and the
    # only one is a Code, so no "such Act" reference can resolve by it.
    if re.search(r"\bAct\b", header_text):
        return None

    if context_title:
        return f"{context_title} USC {section_with_subs}"
    return None


# Bills often establish a single act context at the top — H.R.7024
# has a "(b) Amendment of 1986 Code" subsection saying "the reference
# shall be considered to be made to ... the Internal Revenue Code of
# 1986." Subsequent "Section X is amended" headers inherit that
# title. Detect such context and carry it forward.

_IRC_CONTEXT_RE = re.compile(
    r"(?:Amendment\s+of\s+(?:1986\s+Code|the\s+Internal\s+Revenue\s+Code)"
    r"|Internal\s+Revenue\s+Code\s+of\s+1986)",
    re.IGNORECASE,
)

_ACT_CONTEXT_RE = re.compile(
    r"(?:amendment(?:s)?\s+to\s+|amending\s+|amend(?:ment)?\s+of\s+)"
    r"(?:the\s+)?(?P<act>internal\s+revenue\s+code|social\s+security\s+act"
    r"|food\s+and\s+nutrition\s+act|endangered\s+species\s+act)",
    re.IGNORECASE,
)

_TITLE_USC_CONTEXT_RE = re.compile(rf"\b{_USC_TITLE_REFERENCE}\b", re.IGNORECASE)


def _scan_post_note_title(text: str) -> str | None:
    """Find a unique explicit title introduced since the note header."""
    prose = re.sub(QUOTED, "", text, flags=re.DOTALL)
    titles = {m["title"] for m in _TITLE_USC_CONTEXT_RE.finditer(prose)}
    if _IRC_CONTEXT_RE.search(prose):
        titles.add("26")
    return titles.pop() if len(titles) == 1 else None


def _scan_context_title(text_before_block: str,
                        full_text: str | None = None) -> str | None:
    """Find a context-establishing phrase. Prefer pre-block matches but
    fall back to anything in the whole bill — many short bills say
    "of such Code" in their first amendment block without having
    introduced the code first, but mention it later (or in the bill's
    long title at the very top).

    An act context whose numbering differs from the Code's (Social
    Security Act, Food and Nutrition Act, ...) establishes no title:
    "Section 1837" in a Social Security Act bill is not 42 U.S.C. 1837
    (#117).
    """
    def _aligned_title(act_text: str) -> str | None:
        key = _act_key(act_text)
        return ACT_TO_TITLE[key] if key in CODE_ALIGNED_ACTS else None

    # First try the pre-block prose (most specific).
    if _IRC_CONTEXT_RE.search(text_before_block):
        return "26"
    matches = list(_ACT_CONTEXT_RE.finditer(text_before_block))
    if matches:
        return _aligned_title(matches[-1].group("act"))

    # Fall back to scanning the full bill for any code/act mention.
    if full_text is not None:
        if _IRC_CONTEXT_RE.search(full_text):
            return "26"
        matches = list(_ACT_CONTEXT_RE.finditer(full_text))
        if matches:
            return _aligned_title(matches[0].group("act"))
    return None


def _narrow_target(base: str, scope_kind: str | None, scope_label: str | None) -> str:
    """Append a scope qualifier to a base citation.

    base="26 USC 213(a)", scope_kind="paragraph", scope_label="1"
        → "26 USC 213(a)(1)"
    """
    if scope_label is None:
        return base
    return f"{base}({scope_label})"


# ────────────────────────────────────────────────────────────────────
#  Block-header detection
# ────────────────────────────────────────────────────────────────────

# Matches the start of an amendment block. Captures:
#   sect    — the section identifier as written ("1533", "1533(a)", "213")
#   header  — the entire pre-"is amended" prefix, for target resolution
#
# `Section`/`SECTION` is case-sensitive: real amendment headers begin
# with capital S. Lowercase "section X" inside purpose-sentence prose
# should be ignored — otherwise the regex's `.{0,200}?` lazy match
# happily swallows up to the next real amendment header and lands the
# wrong USC parenthetical as the target.

_SEP_RE = (
    r"(?P<sep>"
    r"\s*(?:—|--)"
    r"|\s+to\s+read\s+as\s+follows\s*:"
    r"|\s+(?=by\b)"
    r")"
)

# Bare "Section X" header. Section identifier matches plain digits
# with optional trailing letter and optional hyphenated suffix
# (`300j-12`-style). Up to 3 trailing letters cover Title 42 health
# statutes like `300hh-14`.
# Read raw subdivision candidates, including malformed labels with spaces.
# Explicit citations and editorial phrases have their own syntax.
_HEADER_SUBDIVISION = (
    rf"\s*\((?!\s*(?:\d{{1,2}}\s*{USC_ABBREVIATION_PATTERN}|relating\s+to\b|see\s+))[^)]*\)"
)
_HEADER_SUBDIVISION_RE = re.compile(_HEADER_SUBDIVISION, re.IGNORECASE)
_HEADER_SECTION = rf"{USC_SECTION_PATTERN}(?:{_HEADER_SUBDIVISION})*"
_BLOCK_HEADER_RE = re.compile(
    r"(?P<header>"
    r"(?-i:Section|SECTION)\s+"
    rf"(?P<sect>{_HEADER_SECTION})"
    # Tempered gap: must not bridge across another "Section N" start.
    # Without this, the bill's own enumerator ("SECTION 1. EXTENSION OF
    # ...") swallowed the real header ("Section 48(c)(1)(E) of the
    # Internal Revenue Code ... is amended") and the block was
    # attributed to section 1 of whatever title context resolved.
    r"(?:(?!(?-i:Section|SECTION)\s+\d).){0,200}?"
    r")"
    r"\s+is\s+amended"
    + _SEP_RE,
    re.IGNORECASE | re.DOTALL,
)

# Prefixed header: "Subsection (X) of section Y", or
# "Paragraph (P) of subsection (S) of section Y", etc. Captures up to
# two levels of "of <level> (X)" prefix before the section keyword.
_LEVEL = r"(?-i:Subsection|Paragraph|Subparagraph|Clause|Subclause)"
_LEVEL_LC = r"(?-i:subsection|paragraph|subparagraph|clause|subclause)"

_PREFIXED_BLOCK_HEADER_RE = re.compile(
    r"(?P<header>"
    + _LEVEL + r"\s+\((?P<l1>[^)]*)\)\s+of\s+"
    + r"(?:" + _LEVEL_LC + r"\s+\((?P<l2>[^)]*)\)\s+of\s+)?"
    + r"(?:" + _LEVEL_LC + r"\s+\((?P<l3>[^)]*)\)\s+of\s+)?"
    + r"(?-i:section|Section|SECTION)\s+"
    + rf"(?P<sect>{_HEADER_SECTION})"
    # Same tempered gap as _BLOCK_HEADER_RE — never bridge a "Section N".
    + r"(?:(?!(?-i:Section|SECTION)\s+\d).){0,200}?"
    + r")"
    + r"\s+is\s+amended"
    + _SEP_RE,
    re.IGNORECASE | re.DOTALL,
)


_HEADER_BOUNDARY_RE = re.compile(
    r"\b(?-i:section|Section|SECTION)\s+\d|\bis\s+amended\b",
    re.IGNORECASE,
)


def _header_search_text(text: str) -> str:
    """Hide nested header keywords while preserving offsets into the bill."""
    chars = list(text)
    for start, end in _outer_parenthetical_spans(text):
        for match in _HEADER_BOUNDARY_RE.finditer(text, start, end):
            chars[match.start()] = " "
    return "".join(chars)


# When the entire bill section is "by adding at the end of <Act> the
# following new section:" — rarer; we handle it but with lower priority.
# (Out of scope for Phase 1; surfaced as unparsed.)


# ────────────────────────────────────────────────────────────────────
#  Verb-phrase patterns inside a numbered item
# ────────────────────────────────────────────────────────────────────

_STRIKE_INSERT_RE = re.compile(
    r"by\s+striking\s+" + QUOTED.replace("?P<q>", "?P<needle>")
    + r"\s+and\s+inserting(?:\s+in\s+lieu\s+thereof)?\s+"
    + QUOTED.replace("?P<q>", "?P<payload>"),
    re.IGNORECASE | re.DOTALL,
)

_STRIKE_RE = re.compile(
    r"by\s+striking\s+" + QUOTED.replace("?P<q>", "?P<needle>")
    + r"(?!\s+and\s+inserting)",
    re.IGNORECASE | re.DOTALL,
)

_ADD_END_RE = re.compile(
    # "at the end" with optional "the" — bills sometimes write "at end".
    r"by\s+adding\s+at\s+(?:the\s+)?end(?:\s+of\s+(?P<addend_scope>[^,]+?))?"
    r"\s+(?:the\s+following[^:]*:\s*)?"
    + QUOTED.replace("?P<q>", "?P<payload>"),
    re.IGNORECASE | re.DOTALL,
)

_INSERT_AFTER_RE = re.compile(
    r"by\s+inserting\s+after\s+" + QUOTED.replace("?P<q>", "?P<anchor>")
    + r"\s+the\s+following(?:\s+new[^:]*)?:\s*"
    + QUOTED.replace("?P<q>", "?P<payload>"),
    re.IGNORECASE | re.DOTALL,
)

# Payload-first variant: "by inserting ``X'' after ``Y''" — common when
# the insertion is a brief inline string rather than a multi-paragraph
# block.
_INSERT_AFTER_FLIPPED_RE = re.compile(
    r"by\s+inserting\s+"
    + QUOTED.replace("?P<q>", "?P<payload>")
    + r"\s+after\s+"
    + QUOTED.replace("?P<q>", "?P<anchor>"),
    re.IGNORECASE | re.DOTALL,
)

# Structural insert-after: anchor is a marker like "subsection (b)"
# instead of a quoted phrase. Common pattern for adding new
# subsections/paragraphs/subparagraphs in sequence.
_INSERT_AFTER_STRUCT_RE = re.compile(
    r"by\s+inserting\s+after\s+"
    r"(?P<anchor_level>subsection|paragraph|subparagraph|clause|subclause)\s+"
    r"\((?P<anchor_label>[^)]+)\)"
    r"\s+the\s+following(?:\s+new[^:]*)?:\s*"
    + QUOTED.replace("?P<q>", "?P<payload>"),
    re.IGNORECASE | re.DOTALL,
)

# "by inserting ``X'' before ``Y''" — the before-anchor sibling of
# insert-after. Common when adding a qualifier to a list.
_INSERT_BEFORE_RE = re.compile(
    r"by\s+inserting\s+"
    + QUOTED.replace("?P<q>", "?P<payload>")
    + r"\s+before\s+"
    + QUOTED.replace("?P<q>", "?P<anchor>"),
    re.IGNORECASE | re.DOTALL,
)

# "by striking the period at the end [of paragraph (N)] and inserting"
# — replaces trailing punctuation. The optional "of paragraph (N)"
# narrows the op target.
_STRIKE_PERIOD_INSERT_RE = re.compile(
    r"by\s+striking\s+the\s+period"
    r"(?P<at_end>\s+at\s+the\s+end)?"
    r"(?:\s+of\s+(?P<scope_level>subsection|paragraph|subparagraph|clause|subclause)"
    r"\s+\((?P<scope_label>[^)]+)\))?"
    r"\s+and\s+inserting\s+"
    + QUOTED.replace("?P<q>", "?P<payload>"),
    re.IGNORECASE | re.DOTALL,
)

# "by inserting before the period at the end [of paragraph (N)] ``X''"
# — adds text just before trailing punctuation, with optional scope.
_INSERT_BEFORE_PUNCT_RE = re.compile(
    r"by\s+inserting\s+before\s+the\s+(?P<punct>period|semicolon|comma)"
    r"(?P<at_end>\s+at\s+the\s+end)?"
    r"(?:\s+of\s+(?P<scope_level>subsection|paragraph|subparagraph|clause|subclause)"
    r"\s+\((?P<scope_label>[^)]+)\))?"
    r"\s+"
    + QUOTED.replace("?P<q>", "?P<payload>"),
    re.IGNORECASE | re.DOTALL,
)

# "by adding ``and'' at the end" / "by adding ``or'' at the end" — adds
# a literal conjunction. Treated as add-end with the quoted payload.
_ADD_LITERAL_END_RE = re.compile(
    r"by\s+adding\s+"
    + QUOTED.replace("?P<q>", "?P<payload>")
    + r"\s+at\s+the\s+end",
    re.IGNORECASE | re.DOTALL,
)

# Multi-element structural strike: "by striking clauses (ii), (iii),
# and (iv)" or "by striking paragraphs (3) and (4)". Each element is a
# separate repeal of (label) at the same level.
_STRIKE_MULTI_STRUCT_RE = re.compile(
    r"by\s+striking\s+"
    r"(?P<level>subsections?|paragraphs?|subparagraphs?|clauses?|subclauses?)\s+"
    r"(?P<labels>\([^)]+\)(?:\s*(?:,|and|or|,\s*and)\s*\([^)]+\))+)",
    re.IGNORECASE,
)

_AMEND_TO_READ_RE = re.compile(
    r"by\s+amending\s+(?P<scope>[a-z][a-z ]+\([^)]+\)(?:\([^)]+\))*)"
    r"\s+to\s+read\s+as\s+follows\s*:\s*"
    + QUOTED.replace("?P<q>", "?P<payload>"),
    re.IGNORECASE | re.DOTALL,
)

_REPEAL_RE = re.compile(
    r"by\s+repealing\s+(?P<scope>[a-z][a-z ]+\([^)]+\)(?:\([^)]+\))*)",
    re.IGNORECASE,
)

_REDESIGNATE_RE = re.compile(
    r"by\s+redesignating\s+(?P<from>[a-z][a-z ]+\([^)]+\)(?:\([^)]+\))*)"
    r"\s+as\s+(?P<to>[a-z][a-z ]+\([^)]+\)(?:\([^)]+\))*)",
    re.IGNORECASE,
)

# "by striking paragraph (7)" / "by striking subsection (b)" — strikes a
# whole structural element rather than a literal text. Treated as a
# repeal of that scope.
_STRIKE_STRUCTURAL_RE = re.compile(
    r"by\s+striking\s+"
    r"(?P<level>subsection|paragraph|subparagraph|clause|subclause)\s+"
    r"\((?P<label>[^)]+)\)",
    re.IGNORECASE,
)

# Scope qualifier prefix: "in paragraph (1)," / "in subsection (b)," etc.
_SCOPE_PREFIX_RE = re.compile(
    r"^\s*in\s+(?P<level>subsection|paragraph|subparagraph|clause|subclause)\s+"
    r"\((?P<label>[^)]+)\)\s*,?\s*",
    re.IGNORECASE,
)

# Non-scoping prefixes we just skip past without changing target:
#   "in the heading, by striking X" — the strike applies to the heading
#     text of the block's target; functionally just strikes the phrase
#   "in the matter preceding paragraph (N), by ..." — same: the strike
#     applies to the intro prose before paragraph (N)
# We treat both as "no narrowing" — the verbatim phrase match still
# locates the text correctly via _norm_find substring search.
_NON_NARROWING_PREFIX_RE = re.compile(
    r"^\s*in\s+the\s+(?:heading|matter\s+preceding[^,]*)\s*,?\s*",
    re.IGNORECASE,
)

# Trailing scope qualifier: "by striking ``and'' at the end of paragraph
# (6)" / "by striking ``X'' in clause (ii)". Drafters put the narrowing
# scope either BEFORE the verb ("in paragraph (6), by striking ...",
# handled by _SCOPE_PREFIX_RE) or AFTER the operand. Only the leading
# form used to be peeled, so the trailing form left the op pointed at
# the whole subsection — and the applier then searched the entire
# section for the needle.
_TRAILING_SCOPE_RE = re.compile(
    r"^(?P<at_end>\s+at\s+the\s+end)?"
    r"\s+(?:of|in)\s+"
    r"(?P<level>subsection|paragraph|subparagraph|clause|subclause)\s+"
    r"\((?P<label>[^)]+)\)"
    r"(?P<chain>(?:\s*\([^)]+\))*)",
    re.IGNORECASE,
)

# "at the end" with no scope after it — tells us the operand is at the
# tail of the current scope even though the scope doesn't narrow.
_BARE_AT_END_RE = re.compile(r"^\s+at\s+the\s+end\b(?!\s+of\s+)", re.IGNORECASE)


def _peel_trailing_scope(rest: str, target: str) -> tuple[str, bool, int]:
    """Read a scope qualifier trailing a verb phrase.

    `rest` is the bill text immediately following the matched verb.
    Returns (narrowed_target, at_end, chars_consumed).
    """
    m = _TRAILING_SCOPE_RE.match(rest)
    if m:
        narrowed = _narrow_target(target, m.group("level"),
                                  m.group("label").strip())
        chain = _normalize_subscripts(m.group("chain") or "")
        return narrowed + chain, bool(m.group("at_end")), m.end()
    m = _BARE_AT_END_RE.match(rest)
    if m:
        return target, True, m.end()
    return target, False, 0


_LEVEL_TO_DEPTH = {
    "subsection":   0,
    "paragraph":    1,
    "subparagraph": 2,
    "clause":       3,
    "subclause":    4,
}


# ────────────────────────────────────────────────────────────────────
#  Numbered-item splitting
# ────────────────────────────────────────────────────────────────────

# Numbered items inside a block use `(N)` markers at the start of a
# line (after indentation). We split on the FIRST matched indentation
# only — deeper indents belong to nested items inside the current one.
_NUMBERED_ITEM_START_RE = re.compile(
    r"(?m)^(?P<indent>[ \t]*)\((?P<num>\d+|[A-Z])\)\s+",
)


def _split_numbered_items(body: str) -> list[str]:
    """Return the textual content of each `(N)` item at the FIRST
    matched indentation level.

    Federal bills nest items by indentation:
        (1) in subsection (b)--
            (A) by striking X and inserting Y;
            (B) by adding Z at the end.

    At the (1) block level, (A) and (B) are nested children, not
    siblings of (1). Splitting on every `(N)` marker without regard
    to indentation produces three top-level items when there should
    be one. We pick the first match's indent as the canonical
    block-level indent and only emit items that share it.
    """
    matches = list(_NUMBERED_ITEM_START_RE.finditer(body))
    if not matches:
        return []
    first_indent = len(matches[0].group("indent"))
    top_level = [m for m in matches if len(m.group("indent")) == first_indent]
    items = []
    for i, m in enumerate(top_level):
        start = m.end()
        end = top_level[i + 1].start() if i + 1 < len(top_level) else len(body)
        items.append(body[start:end].strip())
    return items


# ────────────────────────────────────────────────────────────────────
#  Item parsing
# ────────────────────────────────────────────────────────────────────

def _peel_scope(item_text: str, base_target: str) -> tuple[str, str]:
    """Pull off any leading "in <level> (X)," scope qualifier.

    Also peels non-narrowing prefixes like "in the heading," or "in the
    matter preceding paragraph (N)," which don't change the target —
    the verb's phrase match locates the right text on its own.
    """
    m = _SCOPE_PREFIX_RE.match(item_text)
    if m:
        label = m.group("label").strip()
        narrowed = _narrow_target(base_target, m.group("level"), label)
        return narrowed, item_text[m.end():]
    m = _NON_NARROWING_PREFIX_RE.match(item_text)
    if m:
        return base_target, item_text[m.end():]
    return base_target, item_text


def _parse_verbs(text: str, target: str, *, warnings: list[str]) -> list[Op]:
    """Parse one or more verb phrases out of a leaf item.

    Multiple verbs can be chained with "and": "by striking X and
    inserting Y and by adding at the end Z".
    """
    ops: list[Op] = []
    cursor = 0
    raw_full = text
    progressed = True
    safety = 0
    while progressed and cursor < len(text) and safety < 12:
        safety += 1
        progressed = False
        sub = text[cursor:]

        m = _STRIKE_INSERT_RE.search(sub)
        if m and m.start() < 8:
            op_target, at_end, eaten = _peel_trailing_scope(sub[m.end():], target)
            ops.append(Op(
                kind="strike-insert",
                target=op_target,
                needle=m.group("needle"),
                payload=m.group("payload"),
                at_end=at_end,
                raw=sub[m.start():m.end() + eaten],
            ))
            cursor += m.end() + eaten
            progressed = True
            continue

        m = _ADD_END_RE.search(sub)
        if m and m.start() < 8:
            ops.append(Op(
                kind="add-end",
                target=target,
                payload=m.group("payload"),
                raw=m.group(0),
            ))
            cursor += m.end()
            progressed = True
            continue

        m = _INSERT_AFTER_RE.search(sub)
        if m and m.start() < 8:
            ops.append(Op(
                kind="insert-after",
                target=target,
                anchor=m.group("anchor"),
                payload=m.group("payload"),
                raw=m.group(0),
            ))
            cursor += m.end()
            progressed = True
            continue

        m = _INSERT_AFTER_FLIPPED_RE.search(sub)
        if m and m.start() < 8:
            ops.append(Op(
                kind="insert-after",
                target=target,
                anchor=m.group("anchor"),
                payload=m.group("payload"),
                raw=m.group(0),
            ))
            cursor += m.end()
            progressed = True
            continue

        m = _INSERT_BEFORE_RE.search(sub)
        if m and m.start() < 8:
            # Insert payload before anchor = strike `anchor` and insert
            # `payload + anchor` so the diff shows the addition.
            ops.append(Op(
                kind="strike-insert",
                target=target,
                needle=m.group("anchor"),
                payload=m.group("payload") + " " + m.group("anchor"),
                raw=m.group(0),
            ))
            cursor += m.end()
            progressed = True
            continue

        m = _INSERT_AFTER_STRUCT_RE.search(sub)
        if m and m.start() < 8:
            # The anchor is a structural marker — use the literal "(X)"
            # text as the anchor for substring search. Body text
            # typically contains "(X) ...heading..." matching that.
            ops.append(Op(
                kind="insert-after",
                target=target,
                anchor=f"({m.group('anchor_label')})",
                payload=m.group("payload"),
                raw=m.group(0),
            ))
            cursor += m.end()
            progressed = True
            continue

        m = _STRIKE_PERIOD_INSERT_RE.search(sub)
        if m and m.start() < 8:
            # Narrow target via optional "of paragraph (N)" qualifier.
            op_target = target
            if m.group("scope_label"):
                op_target = _narrow_target(target, None, m.group("scope_label"))
            ops.append(Op(
                kind="strike-insert",
                target=op_target,
                needle=".",
                payload=m.group("payload"),
                at_end=bool(m.group("at_end")),
                raw=m.group(0),
            ))
            cursor += m.end()
            progressed = True
            continue

        m = _INSERT_BEFORE_PUNCT_RE.search(sub)
        if m and m.start() < 8:
            punct = m.group("punct").lower()
            anchor_char = {"period": ".", "semicolon": ";", "comma": ","}[punct]
            op_target = target
            if m.group("scope_label"):
                op_target = _narrow_target(target, None, m.group("scope_label"))
            ops.append(Op(
                kind="strike-insert",
                target=op_target,
                needle=anchor_char,
                payload=m.group("payload") + anchor_char,
                at_end=bool(m.group("at_end")),
                raw=m.group(0),
            ))
            cursor += m.end()
            progressed = True
            continue

        m = _ADD_LITERAL_END_RE.search(sub)
        if m and m.start() < 8:
            ops.append(Op(
                kind="add-end",
                target=target,
                payload=m.group("payload"),
                raw=m.group(0),
            ))
            cursor += m.end()
            progressed = True
            continue

        m = _STRIKE_MULTI_STRUCT_RE.search(sub)
        if m and m.start() < 8:
            labels = re.findall(r"\(([^)]+)\)", m.group("labels"))
            for label in labels:
                ops.append(Op(
                    kind="repeal",
                    target=_narrow_target(target, None, label),
                    raw=m.group(0),
                ))
            cursor += m.end()
            progressed = True
            continue

        m = _AMEND_TO_READ_RE.search(sub)
        if m and m.start() < 8:
            scope_label = m.group("scope")
            # Resolve the scope phrase to a citation suffix.
            sub_m = re.search(r"\(([^)]+)\)", scope_label)
            sub_t = target
            if sub_m:
                sub_t = _narrow_target(target, None, sub_m.group(1))
            ops.append(Op(
                kind="amend-to-read",
                target=sub_t,
                payload=m.group("payload"),
                raw=m.group(0),
            ))
            cursor += m.end()
            progressed = True
            continue

        m = _STRIKE_STRUCTURAL_RE.search(sub)
        if m and m.start() < 8:
            label = m.group("label")
            ops.append(Op(
                kind="repeal",
                target=_narrow_target(target, None, label),
                raw=m.group(0),
            ))
            cursor += m.end()
            progressed = True
            continue

        m = _STRIKE_RE.search(sub)
        if m and m.start() < 8:
            op_target, at_end, eaten = _peel_trailing_scope(sub[m.end():], target)
            ops.append(Op(
                kind="strike",
                target=op_target,
                needle=m.group("needle"),
                at_end=at_end,
                raw=sub[m.start():m.end() + eaten],
            ))
            cursor += m.end() + eaten
            progressed = True
            continue

        m = _REPEAL_RE.search(sub)
        if m and m.start() < 8:
            scope_label = m.group("scope")
            sub_m = re.search(r"\(([^)]+)\)", scope_label)
            sub_t = _narrow_target(target, None, sub_m.group(1)) if sub_m else target
            ops.append(Op(kind="repeal", target=sub_t, raw=m.group(0)))
            cursor += m.end()
            progressed = True
            continue

        m = _REDESIGNATE_RE.search(sub)
        if m and m.start() < 8:
            from_m = re.search(r"\(([^)]+)\)", m.group("from"))
            to_m = re.search(r"\(([^)]+)\)", m.group("to"))
            from_label = from_m.group(1) if from_m else m.group("from")
            to_label = to_m.group(1) if to_m else m.group("to")
            ops.append(Op(
                kind="redesignate",
                target=_narrow_target(target, None, from_label),
                redesignate_to=to_label,
                raw=m.group(0),
            ))
            cursor += m.end()
            progressed = True
            continue

        # Skip past " and " between verbs.
        skip = re.match(r"\s*(?:;|,)?\s*and\s+", sub, re.IGNORECASE)
        if skip:
            cursor += skip.end()
            progressed = True
            continue
        skip = re.match(r"\s*(?:;|,|\.)\s*", sub)
        if skip and skip.end() > 0:
            cursor += skip.end()
            progressed = True
            continue

    if not ops:
        warnings.append(raw_full[:200])
    return ops


def _parse_item(item_text: str, base_target: str,
                warnings: list[str]) -> list[Op]:
    """Parse a single `(N)` item, recursing into nested sub-items if present."""
    narrowed_target, rest = _peel_scope(item_text, base_target)

    # If the item ends with a colon/dash followed by sub-items (A)/(B)/...,
    # recurse. Otherwise treat as a leaf and parse verbs directly.
    nested_starts = list(_NUMBERED_ITEM_START_RE.finditer(rest))
    if nested_starts and nested_starts[0].group("num").isalpha():
        # Recursive: the prefix before sub-items might itself be a scope
        # qualifier we just peeled, or it might be empty (when the
        # outer item is just a wrapper). Parse each sub-item with the
        # narrowed target.
        ops: list[Op] = []
        for sub_item in _split_numbered_items(rest):
            ops.extend(_parse_item(sub_item, narrowed_target, warnings))
        return ops
    return _parse_verbs(rest, narrowed_target, warnings=warnings)


# ────────────────────────────────────────────────────────────────────
#  Block parsing
# ────────────────────────────────────────────────────────────────────

def _find_block_end(text: str, start: int) -> int:
    """Return the offset where this amendment block ends.

    Block ends at the next "Section X ... is amended" header, the next
    "SEC. N." top-level bill-section marker, or end of text.
    """
    # Section header for a new amendment block
    next_hdr = _BLOCK_HEADER_RE.search(text, start)
    # Top-level bill section header
    next_sec = re.search(r"\n\s*SEC(?:TION)?\.\s+\d+\.", text[start:])
    candidates = []
    if next_hdr:
        candidates.append(next_hdr.start())
    if next_sec:
        candidates.append(start + next_sec.start())
    if not candidates:
        return len(text)
    return min(candidates)


def _gather_headers(bill_text: str, search_text: str):
    """Yield (match, section_with_subs, leading_subdivisions) for every header in
    bill_text, from both bare ("Section X is amended") and prefixed
    ("Subsection (Y) of section X is amended") patterns.

    Also emits "whole-act amendment" pseudo-blocks for cases like
    "The Public Health Service Act is amended by adding at the end the
    following new section:" — these are flagged for the UI but won't
    have a corpus row to diff against (the act, as a whole, isn't a
    corpus citation; only its sections are).
    """
    seen_starts: set[int] = set()

    for m in _WHOLE_ACT_AMEND_RE.finditer(search_text):
        # Synthesize a section identifier from the act and (optional) title.
        title = m.group("title")
        if title:
            sect = f"wholeact-title{title}"
        else:
            sect = "wholeact"
        yield m, sect, ""
        seen_starts.add(m.start())

    # Prefixed first — its match starts BEFORE the bare "Section" keyword,
    # so by registering its position we suppress the bare regex's overlap.
    for m in _PREFIXED_BLOCK_HEADER_RE.finditer(search_text):
        sect = _normalize_subscripts(bill_text[m.start("sect"):m.end("sect")])
        # Append subscripts in the order: section + l3 + l2 + l1.
        # English nesting reads deepest-first; in the citation, the
        # deepest level lands LAST.
        leading_subdivisions = ""
        for level in ("l3", "l2", "l1"):
            start, end = m.span(level)
            if start >= 0:
                leading_subdivisions += f"({bill_text[start:end].strip()})"
        yield m, sect + leading_subdivisions, leading_subdivisions
        seen_starts.add(m.start())
        # Also record the inner "Section X" position so the bare regex
        # doesn't double-emit. Find the actual "section" keyword inside.
        inner = re.search(r"(?-i:section|Section|SECTION)\s+\d", m.group(0))
        if inner:
            seen_starts.add(m.start() + inner.start())

    for m in _BLOCK_HEADER_RE.finditer(search_text):
        if m.start() in seen_starts:
            continue
        # Check if this bare match is inside a prefixed match we've
        # already emitted — if the start is within 80 chars after a
        # seen start, skip it.
        if any(0 < (m.start() - s) < 80 for s in seen_starts):
            continue
        # Skip if inside a whole-act amendment region.
        if any(0 < (m.start() - s) < 300 for s in seen_starts):
            continue
        yield m, _normalize_subscripts(bill_text[m.start("sect"):m.end("sect")]), ""


def parse_bill_amendments(bill_text: str) -> list[AmendmentBlock]:
    """Top-level parser: return one AmendmentBlock per "Section X is amended" header."""
    if not bill_text:
        return []
    blocks: list[AmendmentBlock] = []
    chain_title: str | None = None
    note_header_end: int | None = None
    search_text = _header_search_text(bill_text)
    for m, sect, leading_subdivisions in _gather_headers(bill_text, search_text):
        header = bill_text[m.start("header"):m.end("header")]
        # Whole-act blocks short-circuit target resolution: they don't
        # touch a specific section, so there's no corpus row to look up.
        if sect.startswith("wholeact"):
            blocks.append(AmendmentBlock(
                target=f"wholeact:{sect.replace('wholeact-', '').replace('wholeact','?')}",
                raw=bill_text[m.start():_find_block_end(search_text, m.end())],
                parse_warnings=[],
            ))
            continue
        chain_context_start = note_header_end if _CHAIN_REF_RE.search(header) else None
        if chain_context_start is not None:
            context_title = _scan_post_note_title(bill_text[chain_context_start:m.start()])
        else:
            context_title = _scan_context_title(bill_text[:m.start()], bill_text)
        warnings: list[str] = []
        target = _resolve_target(header, sect,
                                 context_title=context_title,
                                 chain_title=chain_title,
                                 leading_subdivisions=leading_subdivisions,
                                 warnings=warnings)
        if target is None:
            if chain_context_start is not None:
                warnings.append("could not resolve title reference after session-law note amendment")
            else:
                target = _classify_non_usc(header, sect)
        unresolved = target is None or target.startswith("unresolved:")
        is_note = target is not None and is_session_law_note(target)
        # An explicit note citation can interrupt the chain even when its
        # subdivision could not be resolved.
        if is_note or (unresolved and any(citation["note"] for citation, _ in _usc_header_citations(header))):
            chain_title = None
            note_header_end = m.end()
        elif target and (mt := re.match(r"(\d+)\s+USC\b", target)):
            chain_title = mt.group(1)
            note_header_end = None

        if unresolved:
            # Couldn't resolve the citation. Record as a fully-unparsed block.
            blocks.append(AmendmentBlock(
                target=target or f"unresolved:{sect}",
                raw=bill_text[m.start():_find_block_end(search_text, m.end())],
                parse_warnings=warnings or ["could not resolve citation from header"],
            ))
            continue
        end = _find_block_end(search_text, m.end())
        body = bill_text[m.end():end]

        # If the header itself says "is amended to read as follows: ___",
        # the whole block is a single amend-to-read op.
        if "to read as follows" in m.group(0).lower():
            quoted = _take_quoted(body.lstrip(": \n"))
            if quoted:
                payload, _ = quoted
                blocks.append(AmendmentBlock(
                    target=target,
                    operations=[Op(kind="amend-to-read", target=target,
                                   payload=payload, raw=body[:200])],
                    raw=bill_text[m.start():end],
                ))
                continue
            warnings.append("amend-to-read without parseable payload")

        ops: list[Op] = []
        body_stripped = body.lstrip()
        # If the body starts with "by <verb>", the entire block is a
        # single-verb amendment. Don't split on numbered items —
        # quoted payloads contain `(1)`, `(2)` markers that would
        # otherwise be mistaken for block-level items.
        if re.match(r"by\s+(striking|adding|inserting|amending|repealing|redesignating)",
                    body_stripped, re.IGNORECASE):
            ops.extend(_parse_verbs(body, target, warnings=warnings))
        else:
            items = _split_numbered_items(body)
            if items:
                for it in items:
                    ops.extend(_parse_item(it, target, warnings))
            else:
                ops.extend(_parse_verbs(body, target, warnings=warnings))

        blocks.append(AmendmentBlock(
            target=target,
            operations=ops,
            raw=bill_text[m.start():end],
            parse_warnings=warnings,
        ))
    return blocks


# ────────────────────────────────────────────────────────────────────
#  Applier — scope-aware substring manipulation on corpus text
# ────────────────────────────────────────────────────────────────────

# Imported lazily from .amendments so we don't get a cycle if someone
# imports just this module.
def _slice_for(target: str, body: str) -> tuple[str, tuple[int, int]] | None:
    from .amendments import slice_subsection
    sl, off = slice_subsection(body, target)
    if sl and off:
        return sl, off
    return None


_NOTE_LABEL = rf"\([ \t]*{SUBDIVISION_LABEL_PATTERN}[ \t]*\)"
_NOTE_LABEL_RE = re.compile(_NOTE_LABEL)
_NEXT_NOTE_BOUNDARY_RE = re.compile(rf"[ \t]*\r?\n(?:[ \t]*\r?\n)*{_NOTE_LABEL}")


def _note_span_has_boundary(body: str, span: tuple[int, int],
                            target_path: str | None, enclosing_path: str | None) -> bool:
    """Corroborate an exact row with a literal label chain on its own line."""
    if not target_path or not enclosing_path or not target_path.startswith(enclosing_path + "/"):
        return False
    labels = target_path[len(enclosing_path) + 1:].split("/")
    label_patterns = [rf"\([ \t]*{re.escape(label)}[ \t]*\)[ \t]*" for label in labels]
    prefix = "".join(label_patterns[:-1])
    boundary = re.compile(rf"{prefix}(?P<label>{label_patterns[-1]})")
    start, end = span
    line_start = body.rfind("\n", 0, start) + 1
    match = boundary.match(body, line_start)
    if not match or start not in (match.start("label"), match.end()):
        return False
    # A marker inside the matched row could close its scope. Establish
    # the end via an explicit boundary too, without inferring hierarchy.
    if end <= match.end() or _NOTE_LABEL_RE.search(body, match.end(), end):
        return False
    return not body[end:].strip() or _NEXT_NOTE_BOUNDARY_RE.match(body, end) is not None


def _corpus_span(target: str, body: str, resolve_scope, *,
                 enclosing_path: str | None = None) -> tuple[int, int] | None:
    """Locate `target`'s scope in `body` using corpus as the authority.

    axiom-corpus stores subsections and paragraphs as their own rows
    (`us/statute/26/63/b/6`), so the exact text of the scope is a fact we
    can look up rather than a structure we have to re-derive from prose
    with marker heuristics. We fetch that row and find its body inside
    the block text.

    The match must be unique: corpus text appearing twice in the parent
    means we cannot say which copy the amendment means. In a note, the
    enclosing revision must also place the matched text at its own label.
    """
    if resolve_scope is None:
        return None
    try:
        scope_text = resolve_scope(target)
    except Exception:
        # A corpus outage must not silently downgrade every op to the
        # heuristic path — but it also must not crash the run. The
        # caller's own corpus fetch raises CorpusUnavailable first in
        # practice; this is belt-and-braces.
        return None
    if not scope_text or not scope_text.strip():
        return None
    note_target = is_session_law_note(target)
    spans = _norm_spans(body, scope_text, bounded=note_target)
    if len(spans) != 1:
        return None
    if note_target and not _note_span_has_boundary(body, spans[0], citation_to_path(target), enclosing_path):
        return None
    return spans[0]


def _resolve_strike(op: Op, work_text: str, payload: str, *,
                    require_unique: bool = False) -> tuple[str | None, str]:
    """Locate an op's needle in `work_text` and substitute `payload`.

    Returns (new_text, "") on success or (None, reason) when we decline.
    Declining is the honest outcome: the caller records the op as
    unapplied and the UI falls back to the bill text, whereas a wrong
    match silently corrupts the "current law, as amended" rendering
    that reconciliation verdicts are drawn from.
    """
    shown = _norm_ws(op.needle)[:60]

    if op.at_end and not require_unique:
        # "at the end" names a position. Prefer a true trailing match;
        # otherwise take the LAST occurrence, never the first.
        new_work, ok = _replace_trailing(work_text, op.needle, payload)
        if ok:
            return new_work, ""
        spans = _norm_spans(work_text, op.needle)
        if not spans:
            return None, f"needle not found at end of {op.target}: {shown!r}"
        start, end = spans[-1]
        return work_text[:start] + payload + work_text[end:], ""

    spans = _norm_spans(work_text, op.needle)
    if not spans:
        return None, f"needle not found: {shown!r}"
    if require_unique and len(spans) > 1:
        return None, (
            f"couldn't isolate {op.target}, and {shown!r} occurs "
            f"{len(spans)} times in the surrounding text"
        )
    if len(spans) > 1 and _is_ambiguous_needle(op.needle):
        return None, (
            f"ambiguous needle {shown!r}: {len(spans)} matches in "
            f"{op.target} and the bill did not narrow the scope"
        )
    start, end = spans[0]
    return work_text[:start] + payload + work_text[end:], ""


def apply_op(op: Op, body: str, block_target: str, *,
             resolve_scope=None, body_is_exact: bool = True,
             block_scope_source: str = "block",
             body_scope_path: str | None = None,
             note_locations: dict[str, tuple[int, int]] | None = None,
             ) -> tuple[str, bool, str]:
    """Apply a single Op to ``body`` (the text covering ``block_target``).

    Returns (new_body, applied, note). `note` carries a short reason
    when applied=False so the UI can show "couldn't apply this op
    because needle not found" rather than dropping silently.

    Scope is established corpus-first. `resolve_scope(citation) -> str |
    None` returns the body of the EXACT corpus row for a citation (never
    an ancestor); corpus stores subsections and paragraphs as addressable
    rows, so for those levels the scope is a lookup rather than a guess.
    Marker-heuristic slicing remains the fallback for codified subdivisions
    where corpus has no row — those ops are tagged
    ``scope_source='sliced'`` so nothing downstream mistakes a heuristic
    scope for a verified one.

    `body_is_exact` says whether `body` really is `block_target`'s text.
    When corpus only had an ancestor, an op we can't scope must NOT be
    applied against the whole ancestor: that is how an edit aimed at
    subsection (b) lands in subsection (a).
    """
    sub_offsets: tuple[int, int] | None = None
    work_text = body
    scope_unresolved = False
    op.scope_source = ""
    op.scope_path = None
    target_path = citation_to_path(op.target)
    block_path = citation_to_path(block_target)
    note_target = is_session_law_note(op.target)
    note_block = is_session_law_note(block_target)
    if note_target or note_block:
        # A note operation cannot borrow proof from its codified anchor,
        # another note or a sibling scope.
        if not (note_target and note_block and target_path and block_path
                and (target_path == block_path
                     or is_ancestor(normalize_citation(block_target),
                                    normalize_citation(op.target)))):
            return body, False, f"cannot establish note scope for {op.target}"
        if body_scope_path is not None and not any(
            body_scope_path in corpus_path_aliases(path)
            for path in (block_path, *_parent_paths(block_path))
        ):
            return body, False, f"incompatible corpus path for {block_target}"

    same_target = op.target == block_target or (
        note_target and target_path == block_path
    )
    if not same_target:
        if note_target and note_locations is not None:
            # Established in the original corpus body before any edit.
            # Never search mutated text for the old corpus row anew.
            span = note_locations.get(target_path)
        else:
            enclosing_path = None
            if note_target and body_is_exact and block_scope_source in ("block", "corpus") and (
                body_scope_path is None or body_scope_path in corpus_path_aliases(block_path)
            ):
                enclosing_path = block_path
            span = _corpus_span(op.target, body, resolve_scope, enclosing_path=enclosing_path)
        if span is not None:
            op.scope_source = "corpus"
            op.scope_path = target_path
            work_text, sub_offsets = body[span[0]:span[1]], span
        else:
            # Grammar-proven note slicing is deferred. A unique needle in
            # unverified enclosing prose is not proof of note scope.
            sliced = None if note_target else _slice_for(op.target, body)
            if sliced is not None:
                op.scope_source = "sliced"
                work_text, sub_offsets = sliced
            elif is_session_law_note(op.target) or op.kind not in ("strike-insert", "strike"):
                return body, False, (
                    f"couldn't locate {op.target} within {block_target}"
                )
            else:
                # Retain the unique-needle fallback for codified strikes.
                op.scope_source = "unscoped"
                scope_unresolved = True
    else:
        op.scope_source = block_scope_source if body_is_exact else "ancestor"
        if note_target and body_scope_path is not None and (
            body_scope_path not in corpus_path_aliases(target_path)
        ):
            return body, False, f"cannot establish exact corpus path for {op.target}"
        if not body_is_exact or (
            note_target and block_scope_source not in ("block", "corpus")
        ):
            # `body` is a wider section corpus fell back to, and neither
            # corpus nor the slicer could find this block's own text
            # inside it. A unique match is NOT enough here: the one
            # occurrence may sit in a sibling subsection the bill never
            # mentioned, and we have no way to tell. Decline.
            return body, False, (
                f"corpus has no row for {block_target} and its text could "
                f"not be located in the enclosing section — refusing to "
                f"apply {op.kind} against a scope we cannot delimit"
            )
        if block_scope_source in ("block", "corpus"):
            op.scope_path = body_scope_path or block_path

    if op.kind in ("strike-insert", "strike"):
        payload = op.payload if op.kind == "strike-insert" else ""
        new_work, note = _resolve_strike(op, work_text, payload,
                                         require_unique=scope_unresolved)
        if new_work is None:
            return body, False, note
    elif op.kind == "add-end":
        new_work = work_text.rstrip() + "\n\n" + op.payload
    elif op.kind == "insert-after":
        # whitespace-tolerant anchor find, then insert payload right after.
        start = _norm_find(work_text, op.anchor)
        if start < 0:
            return body, False, (
                f"insert-after anchor not found: {_norm_ws(op.anchor)[:60]!r}"
            )
        # Find end of the anchor by re-running the replace machinery
        # against a sentinel.
        sentinel = "\x00ANCHOR\x00"
        replaced, _ = _norm_replace(work_text, op.anchor, sentinel)
        new_work = replaced.replace(sentinel, op.anchor + " " + op.payload)
    elif op.kind == "amend-to-read":
        new_work = op.payload
    elif op.kind == "repeal":
        new_work = "[REPEALED]"
    elif op.kind == "redesignate":
        # Redesignation rewrites the marker label in place. We don't
        # currently rewrite the body — record as applied=False with a
        # note so the user knows the bill renumbered something but the
        # diff text doesn't reflect that yet.
        return body, False, (
            f"redesignate {op.target} → ({op.redesignate_to}) — "
            f"recognized but not yet applied"
        )
    else:
        return body, False, f"unknown op kind: {op.kind}"

    if sub_offsets is None:
        return new_work, True, ""
    start, end = sub_offsets
    return body[:start] + new_work + body[end:], True, ""


@dataclass
class AppliedBlock:
    target: str
    block: AmendmentBlock
    before_text: str | None
    after_text: str | None
    applied: list[Op] = field(default_factory=list)
    unapplied: list[tuple[Op, str]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    block_scope_source: str = "ancestor"
    block_scope_path: str | None = None


def apply_block(block: AmendmentBlock, corpus_body: str,
                slice_for_target, *, resolve_scope=None,
                body_is_exact: bool = True,
                body_scope_path: str | None = None) -> AppliedBlock:
    """Apply an AmendmentBlock to a corpus body.

    `slice_for_target` is injected so this module doesn't import
    `amendments.py` directly (avoids cycles in some call paths). Caller
    passes a function `(body, citation) -> (slice_text, (start, end))`.

    `resolve_scope(citation) -> str | None` should return the body of the
    EXACT corpus row for that citation (None when corpus has no such
    row). Supplying it lets the applier address subsections and
    paragraphs by corpus path instead of re-deriving them from prose.

    `body_is_exact` tells the applier whether `corpus_body` is genuinely
    `block.target`'s text or an ancestor corpus fell back to. See
    `apply_op` — the distinction decides whether an unscoped op may be
    applied at all.
    """
    out = AppliedBlock(
        target=block.target,
        block=block,
        before_text=None,
        after_text=None,
    )

    # Narrow to the block's own target. When corpus already handed us
    # that exact row there is nothing to narrow; otherwise try corpus
    # for the row, then the marker heuristics.
    block_path = citation_to_path(block.target)
    note_block = is_session_law_note(block.target)
    if note_block and body_scope_path is not None and (
        not block_path or not any(
            body_scope_path in corpus_path_aliases(path)
            for path in (block_path, *_parent_paths(block_path))
        )
    ):
        out.before_text = out.after_text = corpus_body
        warning = f"incompatible corpus path for {block.target}; refusing note edits"
        out.notes.append(warning)
        for op in block.operations:
            op.scope_source = ""
            op.scope_path = None
            out.unapplied.append((op, warning))
        return out
    if note_block and body_is_exact and (
        not block_path or (body_scope_path is not None
                           and body_scope_path not in corpus_path_aliases(block_path))
    ):
        body_is_exact = False
    block_scope_source = "block" if body_is_exact else "ancestor"
    block_scope_path = (body_scope_path or block_path) if body_is_exact else None
    if body_is_exact:
        block_slice = corpus_body
    else:
        enclosing_path = None
        if note_block and block_path and body_scope_path is not None:
            enclosing_path = next((
                path for path in _parent_paths(block_path)
                if body_scope_path in corpus_path_aliases(path)
            ), None)
        span = _corpus_span(block.target, corpus_body, resolve_scope, enclosing_path=enclosing_path)
        if span is not None:
            block_slice = corpus_body[span[0]:span[1]]
            block_scope_source = "corpus"
            block_scope_path = block_path
        else:
            sliced = None if note_block else slice_for_target(corpus_body, block.target)
            if sliced and sliced[0]:
                block_slice = sliced[0]
                block_scope_source = "sliced"
                out.notes.append(
                    f"scope for {block.target} came from marker heuristics, "
                    f"not a corpus row"
                )
            else:
                # Show the enclosing text and let apply_op establish
                # whether it can locate the target scope.
                block_slice = corpus_body
                if note_block:
                    out.notes.append(f"couldn't locate {block.target} at its boundary in the enclosing note")
                else:
                    out.notes.append(
                        f"corpus has no row for {block.target}; showing the "
                        f"enclosing section"
                    )
    out.before_text = block_slice
    out.block_scope_source = block_scope_source
    out.block_scope_path = block_scope_path

    # Locate every note child against the original text, before edits.
    # A second edit to the same child must use the updated interval even
    # if its original text no longer appears (or now appears elsewhere).
    note_locations: dict[str, tuple[int, int]] = {}
    if note_block and block_scope_path:
        for op in block.operations:
            path = citation_to_path(op.target)
            if (path and path != block_path and path not in note_locations
                    and is_ancestor(normalize_citation(block.target),
                                    normalize_citation(op.target))):
                span = _corpus_span(op.target, block_slice, resolve_scope, enclosing_path=block_path)
                if span is not None:
                    note_locations[path] = span
        # Contradictory sibling rows cannot establish exact locations.
        conflicting = set()
        for path, (start, end) in note_locations.items():
            for other, (other_start, other_end) in note_locations.items():
                if (path != other and start < other_end and other_start < end
                        and not (other.startswith(path + "/") and
                                 start <= other_start <= other_end <= end)
                        and not (path.startswith(other + "/") and
                                 other_start <= start <= end <= other_end)):
                    conflicting.update((path, other))
        for path in conflicting:
            note_locations.pop(path)

    current = block_slice
    for op in block.operations:
        new_current, ok, note = apply_op(
            op, current, block.target,
            resolve_scope=resolve_scope, body_is_exact=block_scope_source != "ancestor",
            block_scope_source=block_scope_source,
            body_scope_path=block_scope_path, note_locations=note_locations,
        )
        if ok:
            out.applied.append(op)
            if note_block:
                path = citation_to_path(op.target)
                start, end = note_locations.get(path, (0, len(current)))
                if new_current != current:
                    delta = len(new_current) - len(current)
                    for other, (lo, hi) in list(note_locations.items()):
                        if other == path:
                            note_locations[other] = (lo, hi + delta)
                        elif hi <= start:
                            continue
                        elif lo >= end:
                            note_locations[other] = (lo + delta, hi + delta)
                        elif (path and path.startswith(other + "/")
                              and lo <= start <= end <= hi):
                            note_locations[other] = (lo, hi + delta)
                        else:
                            # An edit to an enclosing scope may replace a
                            # child. Do not reuse that child's old location.
                            del note_locations[other]
            current = new_current
        else:
            out.unapplied.append((op, note))
            out.notes.append(note)

    out.after_text = current
    return out
