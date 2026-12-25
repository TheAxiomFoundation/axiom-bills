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
from bisect import bisect_right
from dataclasses import dataclass, field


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
    # 'block' = the op targets the block itself. Consumers surface
    # 'sliced' so a heuristic scope is never mistaken for a verified one.
    scope_source: str = ""
    # Why a person has to check what this op amends. Set by the parser;
    # an op that carries it is never applied (see _mark_for_review).
    scope_review: str = ""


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
# Section identifiers can carry hyphenated suffixes (300j-12, 285l-3,
# 300hh-14) common in Title 42 health-related statutes. The trailing
# optional " note" handles bills like "(42 U.S.C. 300j-12 note)" which
# point at a session-law note rather than the codified section.
_USC_PAREN_RE = re.compile(
    r"\(\s*(?P<title>\d{1,2})\s*U\.?\s*S\.?\s*C\.?\s*"
    r"(?:Sec\.?\s*|§\s*)?"   # optional "Sec." prefix as in "(6 U.S.C. Sec. 279)"
    r"(?P<sect>\d+[a-zA-Z]{0,3}(?:-\d+[a-zA-Z]{0,3})?)"
    r"(?P<sub>(?:\s*\([^)]+\))*)"
    r"(?:\s+note)?(?:\s+et\s+seq\.?)?\s*\)",
    re.IGNORECASE,
)

# "Section X of title N, United States Code, is amended" — direct USC
# reference without a parenthetical. Common when the bill amends a
# codified statute that has no popularly-named act (e.g. Title 5 civil
# service, Title 10 armed forces, Title 49 transportation).
_TITLE_USC_DIRECT_RE = re.compile(
    r"of\s+title\s+(?P<title>\d{1,2})\s*,\s*United\s+States\s+Code",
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


# A U.S.C. parenthetical supplies a title but does not name a Code.
_NAMED_CODE_RE = re.compile(
    r"\b(?:Internal\s+Revenue\s+Code|title\s+(?P<title>\d{1,2})"
    r"(?:\s*,\s*|\s+of\s+the\s+)United\s+States\s+Code)\b",
    re.IGNORECASE,
)
_SUCH_CODE_RE = re.compile(r"\bof\s+such\s+Code\b", re.IGNORECASE)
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
    r"(?:[^.\n]*?\((?P<title>\d{1,2})\s*U\.?\s*S\.?\s*C\.?[^)]*\))?"
    r"[^.\n]*?)"
    r"\s+is\s+amended\s+by\s+adding\s+at\s+the\s+end\s+the\s+following"
    r"\s+new\s+section\s*:",
    re.IGNORECASE | re.DOTALL,
)


def _resolve_target(header_text: str, section_with_subs: str,
                    context_title: str | None = None,
                    chain_title: str | None = None) -> str | None:
    """Resolve a block header to a normalized USC citation.

    Priority order:
      1. The USC parenthetical *closest to* "is amended" (rightmost).
      2. A "title N, United States Code" direct reference — bills
         amending uncodified titles (10, 40, 49, 54) often use this
         form instead of a parenthetical.
      3. An "of the <Act>" fallback mapping the act name to a title —
         only for acts in CODE_ALIGNED_ACTS. Any other mapped act
         leaves the target unresolved: its section numbers are not
         its Code section numbers.
      4. "of such title" uses the previous block title. "Of such Code"
         prefers the last named Code and falls back to that same title.
      5. A bill-level `context_title` (e.g. "Amendment of 1986 Code"
         establishes IRC for the whole bill), for headers that name
         no act.
    """
    matches = list(_USC_PAREN_RE.finditer(header_text))
    if matches:
        m = matches[-1]   # the parenthetical closest to "is amended"
        title = m.group("title")
        sect = m.group("sect")
        sub = _normalize_subscripts(m.group("sub") or "")
        return f"{title} USC {sect}{sub}"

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
_BLOCK_HEADER_RE = re.compile(
    r"(?P<header>"
    r"(?-i:Section|SECTION)\s+"
    r"(?P<sect>\d+[a-zA-Z]{0,3}(?:-\d+[a-zA-Z]{0,3})?(?:\([^)]+\))*)"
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
    + _LEVEL + r"\s+\((?P<l1>[^)]+)\)\s+of\s+"
    + r"(?:" + _LEVEL_LC + r"\s+\((?P<l2>[^)]+)\)\s+of\s+)?"
    + r"(?:" + _LEVEL_LC + r"\s+\((?P<l3>[^)]+)\)\s+of\s+)?"
    + r"(?-i:section|Section|SECTION)\s+"
    + r"(?P<sect>\d+[a-zA-Z]{0,3}(?:-\d+[a-zA-Z]{0,3})?(?:\([^)]+\))*)"
    # Same tempered gap as _BLOCK_HEADER_RE — never bridge a "Section N".
    + r"(?:(?!(?-i:Section|SECTION)\s+\d).){0,200}?"
    + r")"
    + r"\s+is\s+amended"
    + _SEP_RE,
    re.IGNORECASE | re.DOTALL,
)

# When the entire bill section is "by adding at the end of <Act> the
# following new section:" — rarer; we handle it but with lower priority.
# (Out of scope for Phase 1; surfaced as unparsed.)


# ────────────────────────────────────────────────────────────────────
#  Headers whose target needs a person's check
# ────────────────────────────────────────────────────────────────────

NOTE_REVIEW = "the amendment cites a note, not the section's own text"
CONTEXT_REVIEW = "the title comes from context that follows an amendment to a note"
LABEL_REVIEW = "the section number is followed by a malformed label"

_USC = r"U\.?\s*S\.?\s*C\.?"
_SECTION_NUMBER = r"\d+[a-zA-Z]{0,3}(?:[-–]\d+[a-zA-Z]{0,3})?"
_CITED_SECTION_RE = re.compile(
    rf"(?:\bsection\s+|{_USC}\s*(?:Sec\.?\s*|§+\s*)?){_SECTION_NUMBER}", re.IGNORECASE)
_LABEL_RE = re.compile(r"\d+[a-z]{0,2}|([a-z])\1{0,3}|[ivxlc]+", re.IGNORECASE)

# The word "note" anywhere in a header: "32 note", "32(Note)", "(statutory note)",
# "set out as a note after section 32". Not the marker of a side note, "<<NOTE:".
_NOTE_RE = re.compile(
    r"(?<!<<)(?<![a-z])notes?\b|(?<!\w)nt\b|\d[a-z]{0,3}notes?\b", re.IGNORECASE)
# Securities, and an Act named after them ("Treasury Note Act").
_OTHER_NOTE_RE = re.compile(
    r"\b(?i:promissory|treasury|demand|bank|mortgage|reserve|secured|unsecured|subordinated"
    r"|convertible)\s+(?i:notes?)\b|\bNotes?\s+(?:[A-Z][A-Za-z]*\s+){0,4}Act\b")
_DESCRIPTION_RE = re.compile(
    r"\(\s*(?:relating\s+to|as\s+(?:so\s+)?(?:amended|added|redesignated))\s", re.IGNORECASE)
_AS_NOTE_RE = re.compile(r"\bas\s+a\s+(?:\w+\s+)?note\b", re.IGNORECASE)
# Side notes and page marks, which the printed law sets into the text anywhere.
_MARGIN = r"<<NOTE:.*?>>|\[\[Page[^\]]*\]\]"
_MARGIN_RE = re.compile(_MARGIN, re.DOTALL)
_PARENTHESES_RE = re.compile(r"\([^()]*\)")

_AMENDED_RE = re.compile(
    r"\b(?:is|are)\s+(?:(?:further|hereby|each)\s+)*(?:amended|repealed)\b", re.IGNORECASE)
_SENTENCE_BREAK_RE = re.compile(
    r"[.;](?:--|—|(?=\s))(?!\s+(?:Pub|\d+\s+(?:Stat|U\.?\s*S)))|\n\s*\n")
_ENUMERATOR_RE = re.compile(rf"\s*(?:(?:\(\w{{1,5}}\)|{_MARGIN})\s*)+", re.DOTALL)
_CITATION_RE = re.compile(
    rf"(?:\b(?:section|chapter|title|part|Law)|{_USC})\s*§*\s*\d|\d[a-z]{{0,3}}\s*\(?notes?\b",
    re.IGNORECASE)


def _mask(text: str, pattern: re.Pattern) -> str:
    """`text` with each match blanked out, every offset and line break kept."""
    return pattern.sub(lambda m: re.sub(r"[^\n]", " ", m.group()), text)


def _without_parentheses(text: str) -> str:
    """`text` with every closed pair blanked out, inner pairs too."""
    while (masked := _mask(text, _PARENTHESES_RE)) != text:
        text = masked
    return text


def _sentence_before(text: str, end: int) -> str:
    """The part of the sentence that comes before `end`, without its "(a)" and
    side notes. A period or semicolon inside parentheses ends no sentence, nor
    do the blank lines around a page mark."""
    window = text[max(0, end - 300):end]
    masked = _without_parentheses(re.sub(
        rf"\s*(?:{_MARGIN})\s*", lambda m: " " + "x" * (len(m.group()) - 1), window,
        flags=re.DOTALL))
    start = max((m.end() for m in _SENTENCE_BREAK_RE.finditer(masked)), default=0)
    lead = _ENUMERATOR_RE.match(window, start)
    return window[lead.end() if lead else start:]


def _target_citation(header: str) -> re.Match | None:
    """The citation _resolve_target reads the target from, in its order."""
    return ([*_USC_PAREN_RE.finditer(header)] or [None])[-1] \
        or _TITLE_USC_DIRECT_RE.search(header) or _ACT_RE.search(header)


def _without_descriptions(text: str, read: re.Match | None = None) -> str:
    """`text` with descriptions blanked out: "(relating to notes under section
    103(b))", "(as amended by section 3 of the Foo Act (26 U.S.C. 24 note))".

    One that holds `read`, the citation the target comes from, stays, and so
    does one that says "set out as a note". What follows a semicolon in one stays
    too: "(as amended by section 3; 26 U.S.C. 32 note)".
    """
    for opening in reversed([*_DESCRIPTION_RE.finditer(text)]):
        start = opening.start()
        end = re.search(r"[;)]", _without_parentheses(text[start + 1:]))
        if end is not None:
            stop = start + 1 + end.end()
            if not (read and start < read.start() < stop
                    or _AS_NOTE_RE.search(text, start, stop)):
                text = text[:start] + " " * (stop - start) + text[stop:]
    return text


def _cites_note(text: str, read: re.Match | None = None) -> bool:
    """Does `text` speak of a note, outside its descriptions?"""
    return _NOTE_RE.search(
        _mask(_without_descriptions(text, read), _OTHER_NOTE_RE)) is not None


def _has_malformed_label(header: str, lead: str = "") -> bool:
    """Is a section number followed by "()", "[a]", an unclosed "(a", two labels
    in one pair of parentheses, "(a b)", or a stray ")"?

    `lead` is the sentence before the header. A stray ")" is harmless right after
    the complete U.S.C. citation the target comes from, and where the whole
    header stands in parentheses that open the sentence."""
    read = _target_citation(header)
    depth = 0
    for at, char in enumerate(header):
        depth += {"(": 1, ")": -1}.get(char, 0)
        if depth < 0:
            after_citation = (
                read is not None and read.re is _USC_PAREN_RE and read.end() <= at
                and not header[read.end():at].strip()
                and "(" not in _without_parentheses(lead))
            around_header = lead.strip() == "(" and not header[at + 1:].strip()
            if not (after_citation or around_header):
                return True
            depth = 0
    for cited in _CITED_SECTION_RE.finditer(header):
        rest = header[cited.end():]
        while (opening := re.match(r"\s*\(", rest)):
            depth, end = 1, opening.end()
            while depth and end < len(rest):
                depth += {"(": 1, ")": -1}.get(rest[end], 0)
                end += 1
            if depth:
                return True
            words = re.split(r"[\s,;]+", rest[opening.end():end - 1].strip())
            labels = [w for w in words if w.lower() not in ("and", "or", "through", "to")]
            if words == [""] or (len(words) > 1 and all(map(_LABEL_RE.fullmatch, labels))):
                return True
            rest = rest[end:]
        # "[a]", but not a page mark in the middle of the header.
        if re.match(r"\s*\[(?!\[Page[^\]]*\]\]\s*(?:$|[^\s(]))", rest):
            return True
    return False


# The bill's own clause: "whenever in this title an amendment or repeal is
# expressed in terms of an amendment to, or repeal of, a section or other
# provision, the reference shall be considered to be made to a section or other
# provision of the Internal Revenue Code of 1986." It isn't read when it has an
# exception, other than "as otherwise expressly provided", in its own words or
# later in its section.
_CLAUSE_START = (
    r"\bwhenever\s+in\s+this\s+(?P<level>[a-z]+),?\s+an\s+amendment\b[^.;()]{0,120}?"
    r"\ba\s+section\b[^.;()]{0,40}?\bthe\s+reference\s+shall\s+be\s+considered\s+to\s+be"
    r"\s+made\s+to\s+(?:a|that)\s+section(?:\s+or\s+other\s+provision)?\s+of\s+(?:the\s+|(?=title\s+\d))")
_CLAUSE_RE = re.compile(
    _CLAUSE_START + r"Internal\s+Revenue\s+Code(?:\s+of\s+1986)?\.", re.IGNORECASE)
_NAMED_CLAUSE_RE = re.compile(
    _CLAUSE_START + r"(?P<law>[^.;()]{0,150}?\b(?:Act|Code)(?:\s+of\s+\d{4})?)"
    r"(?:\s*\([^()]*\))?\.", re.IGNORECASE)
_TAX_CODE_NAMES = {
    "internal revenue code", "internal revenue code of 1954", "internal revenue code of 1986",
    "1986 code", "code", "title 26, united states code",
    "title 26 of the united states code"}
# "(b) Credit.--" or "(b)(1) Section 24", not "(i) in subsection (a)--" or a wrapped
# "(b) of this section".
_SUBSECTION_RE = re.compile(
    r"(?:^[ \t]*|(?<=\.)[ \t]+)\((?P<label>[a-z]{1,2})\)(?:\s*\(1\)(?:\s*\(A\))?)?\s+(?=[A-Z])", re.MULTILINE)
_CLAUSE_LEAD_RE = re.compile(
    r"\s*(?:(?:except\s+as|unless)\s+otherwise\s+(?:(?:expressly|specifically)\s+)?"
    r"(?:provided|stated|specified)(?:\s+in\s+this\s+[a-z]+)?,\s*)?", re.IGNORECASE)
_EXCEPTION_RE = re.compile(
    r"\b(?:preceding|previous|foregoing)\s+sentence\b"
    r"|\b(?:this\s+(?:sub)?section|(?:subsection|paragraph)\s+\(\w\))\s+(?:shall|does)\s+not\b",
    re.IGNORECASE)
# A sentence that may say which law such references mean.
_ANY_CLAUSE_RE = re.compile(
    r"\b(?:in|by)\s+(?:this|titles?|subtitles?|parts?|sections?)\b[^.]{0,300}?"
    r"\breferences?\b[^.]{0,250}?\b(?:Act|Code|title\s+\d)"
    r"|\breferences?\s+in\s+this\s+[a-z]+\b[^.]{0,250}?\b(?:Act|Code|title\s+\d)"
    r"|\bamendments?\s+(?:made\s+)?(?:in|by)\s+this\s+[a-z]+\s+(?:is|are|shall\s+be)\s+"
    r"(?:(?:considered|deemed|treated)\s+(?:as\s+|to\s+be\s+)?)?(?:made\s+|amendments?\s+)?to\b",
    re.IGNORECASE)
# Another law than the Internal Revenue Code, or an exception.
_OTHER_LAW_RE = re.compile(
    r"(?<!this\s)\bAct\b|(?<!Internal\sRevenue\s)(?<!the\s)(?<!the\s``)\bCode\b|\btitle\s\d"
    r"|\bnot\b|\bother\sthan\b|\bexcept\s(?!as\sotherwise)", re.IGNORECASE)
# The headings that end each level. Bills nest chapters and parts either way.
_ENDS = {
    "division": "division", "title": "division title", "subtitle": "division title subtitle",
    "chapter": "division title subtitle chapter part",
    "subchapter": "division title subtitle chapter subchapter part",
    "part": "division title subtitle chapter subchapter part",
    "subpart": "division title subtitle chapter subchapter part subpart",
    "section": "division title subtitle chapter subchapter part subpart section",
}
_HEADING_RE = re.compile(
    r"^[ \t]*(?:(?P<level>" + "|".join(f"{w.upper()}|{w.title()}" for w in _ENDS if w != "section")
    + r")[ \t]+(?:[A-Z]+|\d+[A-Z]?)\b(?!\s+of\b|,)|(?P<section>SECTION|SEC\.|Sec\.)[ \t]+\d)",
    re.MULTILINE)


def _in_quotation(text: str, at: int) -> bool:
    """Is `at` in text the bill quotes? Only the last paragraph of a quotation
    closes it, so an opening mark after the last closing one tells."""
    return (max(text.rfind("``", 0, at), text.rfind("“", 0, at))
            > max(text.rfind("''", 0, at), text.rfind("”", 0, at)))


def _names_only_the_code(text: str, at: int) -> bool:
    """Does the sentence around `at` name the Internal Revenue Code and no other law?"""
    end = re.search(r"\.(?:\s|$)", _without_parentheses(text[at:at + 700]))
    sentence = _sentence_before(text, at) + text[at:at + (end.start() if end else 700)]
    sentence = re.sub(r"\s+", " ", sentence)
    return "internal revenue code" in sentence.lower() and not _OTHER_LAW_RE.search(sentence)


def _headings(text: str) -> tuple[list[tuple[int, str]], list[tuple[int, str]]]:
    """Each heading's place and level: all of them, and those outside the table
    of contents with the nearest to the end first."""
    found = [(m.start(), (m["level"] or "section").lower(), m["section"])
             for m in _HEADING_RE.finditer(text)]
    # In the table of contents a "Sec. 1." line comes next, not "SEC. 1.".
    body, section_line = [], None
    for at, level, section in reversed(found):
        section_line = section or section_line
        if section_line != "Sec.":
            body.append((at, level))
    return [(at, level) for at, level, _ in found], body


def _has_exception(text: str, headings: list[tuple[int, str]], start: int) -> bool:
    """Does the clause at `start`, or what follows it in its section, make an exception?"""
    until = min((at for at, _ in headings if at > start), default=len(text))
    return (not _CLAUSE_LEAD_RE.fullmatch(_sentence_before(text, start))
            or any(not _in_quotation(text, m.start())
                   for m in _EXCEPTION_RE.finditer(text, start, until)))


# Which clause decides where two cover a header: the one for the smaller part.
_CLAUSE_RANK = {level: rank for rank, level in enumerate(
    ("act", "division", "title", "subtitle", "chapter", "subchapter", "part", "subpart",
     "section", "subsection"))}


def _subsection_end(text: str, since: int, start: int, after: int, end: int) -> int:
    """Where the subsection that holds the clause at `start` ends.

    That is at the letter after its own, because an item "(i)" can look like a
    subsection. When that letter doesn't come, the first label ends it.
    """
    labels = [m for m in _SUBSECTION_RE.finditer(text, since, end)
              if not _in_quotation(text, m.start())]
    own = [m["label"] for m in labels if m.start() < start]
    later = [m for m in labels if m.start() >= after]
    following = [m for m in later if own and len(own[-1]) == 1
                 and m["label"] == chr(ord(own[-1]) + 1)]
    return next((m.start() for m in following or later), end)


def _law_clauses(bill_text: str) -> list[tuple[int, int, float, str]]:
    """Where each clause of the bill says which law a bare "Section 24" is of:
    start, end, rank and law.

    "This Act" inside a title or division means that part first. After it the
    clause goes on, but gives way to any other.
    """
    text = _mask(bill_text, _MARGIN_RE)
    headings, body = _headings(text)
    clauses = []
    for clause in _NAMED_CLAUSE_RE.finditer(text):
        start, law, level = clause.start(), _norm_ws(clause["law"]), clause["level"].lower()
        since = max((at for at, _ in headings if at < start), default=0)
        if (level not in _CLAUSE_RANK or _in_quotation(text, start)
                or text.count('"', since, start) % 2
                or law.lower() in _TAX_CODE_NAMES and _has_exception(text, headings, start)):
            continue
        rank = _CLAUSE_RANK[level]
        if level == "act":
            level = next((name for at, name in body if at < start and name in ("title", "division")
                          and not _in_quotation(text, at)), "act")
            rank = max(0, _CLAUSE_RANK[level] - 0.5)  # "this title" is smaller
        ends = _ENDS.get("section" if level == "subsection" else level, "").split()
        end = next((at for at, name in headings
                    if at > start and name in ends and not _in_quotation(text, at)), len(text))
        if level == "subsection":
            end = _subsection_end(text, since, start, clause.end(), end)
        clauses.append((clause.end(), end, rank, law))
        if clause["level"].lower() == "act":
            clauses.append((end, len(text), -1, law))
    return clauses


def _other_laws_at(clauses: list[tuple[int, int, float, str]], at: int) -> list[str]:
    """The laws that a bare section number at `at` can be of, or none when the
    bill gives it to the tax code or to no law."""
    covering = [(rank, law) for start, end, rank, law in clauses if start <= at < end]
    first = max((rank for rank, _ in covering), default=0)
    laws = [law for rank, law in covering if rank == first]
    if first < 0:
        laws = laws[-1:]
    if all(law.lower() in _TAX_CODE_NAMES for law in laws):
        return []
    return list(dict.fromkeys(laws))


def _settled_by_clause(bill_text: str) -> list[tuple[int, int]]:
    """Where the bill's own clause says that a bare "Section 24" is the Code's.

    From the clause to the next heading of the level it names, or of a higher
    one, or to a sentence that may give such references another meaning. A
    clause settles nothing when it stands in quoted text, or when the text
    doesn't show the headings that open its level and its section: then the end
    can't be seen either.
    """
    text = _mask(bill_text, _MARGIN_RE)
    headings, body = _headings(text)
    other_clauses = [m.start() for m in _ANY_CLAUSE_RE.finditer(text)
                     if not _in_quotation(text, m.start())
                     and not _names_only_the_code(text, m.start())]

    settled = []
    for clause in _CLAUSE_RE.finditer(text):
        start, level = clause.start(), clause["level"].lower()
        above = [name for at, name in body if at < start]  # the nearest one first
        if level == "act":
            # The whole bill, or the one title or division the clause stands in.
            level = next((name for name in above if name in ("title", "division")), "act")
        if level != "act":
            above = above[:above.index(level) + 1] if level in above else []
        since = max((at for at, _ in body if at < start), default=0)
        if ("section" not in above or _in_quotation(text, start) or '"' in text[since:start]
                or _has_exception(text, headings, start)):
            continue
        ends = [at for at, name in headings
                if at > start and name in _ENDS.get(level, "").split()]
        ends += [at for at in other_clauses if at > start]
        settled.append((clause.end(), min(ends, default=len(text))))
    return settled


# What may follow the section number of a header that relies on the clause: more
# labels, and ", as amended by section 5 of Public Law 115-97,". Anything else can
# name another law ("of Public Law 115-97") or a longer number ("1400Z- 1(b)").
_BARE_RE = re.compile(
    r"(?:\s*\(\w{1,5}\))*"
    r"(?:\s*,?\s*(?:and\s+)?as\s+(?:so\s+)?(?:amended|added|redesignated)"
    r"(?:\s+by(?:\s+(?:(?:sub)?(?:section|paragraph|clause)s?|of|and|Public\s+Law"
    r"|\d[\w-]*(?:\(\w{1,5}\))*|(?:\(\w{1,5}\))+))+)?)*\s*,?\s*", re.IGNORECASE)


def _is_bare(header: re.Match) -> bool:
    """Does the header name nothing but the section, so that the clause covers it?"""
    rest = header["header"][header.end("sect") - header.start("header"):]
    return _BARE_RE.fullmatch(_without_descriptions(_mask(rest, _MARGIN_RE))) is not None


def _mark_for_review(bill_text: str, headers: list, blocks: list[AmendmentBlock],
                     clause_reviews: dict[int, str]) -> None:
    """Mark every op of a block whose header leaves its target in doubt.

    Marks only: each op keeps its target, verb, payload and place (#120).
    `headers` holds the _gather_headers pair behind each block.
    """
    starts = [m.start() for m, _ in headers]
    texts = [m.group("header") for m, _ in headers]
    leads = [_sentence_before(bill_text, start) for start in starts]
    notes = {i for i, text in enumerate(texts)
             if _cites_note(text, _target_citation(text))
             # "set out as a note under Section 32 of title 26"
             or re.search(r"\bnotes?\s+(?:[a-z]+\s+(?:\(\w+\)\s+)?){1,5}$", leads[i])}
    # Also the ones _gather_headers doesn't take, such as "is repealed".
    amended = [m.start() for m in _AMENDED_RE.finditer(bill_text)
               if _cites_note(sentence := _sentence_before(bill_text, m.start()))
               and _CITATION_RE.search(sentence)]
    first_note = min([*amended, *(starts[i] for i in notes)], default=len(bill_text))
    settled = _settled_by_clause(bill_text) if first_note < max(starts, default=0) else []

    # Titles taken from context. "Of such title" is in doubt when the header it
    # follows is, both in the bill's order and in the order the parser reads
    # them, prefixed headers first. A header with its own title settles it.
    # Any other context is a mention of the Code, in doubt after a note unless
    # the bill's own clause covers the header.
    doubtful = set(notes)
    for order in (sorted(range(len(headers)), key=starts.__getitem__), range(len(headers))):
        in_text, before, last = not isinstance(order, range), 0, None
        for i in order:
            if " USC " not in blocks[i].target and i not in notes:
                continue
            if i not in notes and _resolve_target(texts[i], headers[i][1]) is None:
                if not _CHAIN_REF_RE.search(texts[i]):
                    in_doubt = starts[i] > first_note and not (
                        any(start <= starts[i] < end for start, end in settled)
                        and _is_bare(headers[i][0]))
                else:
                    in_doubt = last in doubtful or (
                        in_text and any(before <= at < starts[i] for at in amended))
                if in_doubt:
                    doubtful.add(i)
            before, last = starts[i], i

    for i, block in enumerate(blocks):
        # Keep the law visible even without parsed ops or with a prior note hold.
        if i in clause_reviews:
            block.parse_warnings.append(clause_reviews[i])
        reason = (NOTE_REVIEW if i in notes else CONTEXT_REVIEW if i in doubtful
                  else clause_reviews[i] if i in clause_reviews
                  else LABEL_REVIEW if _has_malformed_label(texts[i], leads[i]) else "")
        for op in block.operations:
            op.scope_review = reason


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


def _gather_headers(bill_text: str):
    """Yield (match, target_section_with_subs) for every block header in
    bill_text, from both bare ("Section X is amended") and prefixed
    ("Subsection (Y) of section X is amended") patterns.

    Also emits "whole-act amendment" pseudo-blocks for cases like
    "The Public Health Service Act is amended by adding at the end the
    following new section:" — these are flagged for the UI but won't
    have a corpus row to diff against (the act, as a whole, isn't a
    corpus citation; only its sections are).
    """
    seen_starts: set[int] = set()

    for m in _WHOLE_ACT_AMEND_RE.finditer(bill_text):
        # Synthesize a section identifier from the act and (optional) title.
        title = m.group("title")
        if title:
            sect = f"wholeact-title{title}"
        else:
            sect = "wholeact"
        yield m, sect
        seen_starts.add(m.start())

    # Prefixed first — its match starts BEFORE the bare "Section" keyword,
    # so by registering its position we suppress the bare regex's overlap.
    for m in _PREFIXED_BLOCK_HEADER_RE.finditer(bill_text):
        sect = _normalize_subscripts(m.group("sect"))
        # Append subscripts in the order: section + l3 + l2 + l1.
        # English nesting reads deepest-first; in the citation, the
        # deepest level lands LAST.
        for level in (m.group("l3"), m.group("l2"), m.group("l1")):
            if level:
                sect = sect + f"({level})"
        yield m, sect
        seen_starts.add(m.start())
        # Also record the inner "Section X" position so the bare regex
        # doesn't double-emit. Find the actual "section" keyword inside.
        inner = re.search(r"(?-i:section|Section|SECTION)\s+\d", m.group(0))
        if inner:
            seen_starts.add(m.start() + inner.start())

    for m in _BLOCK_HEADER_RE.finditer(bill_text):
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
        yield m, _normalize_subscripts(m.group("sect"))


def parse_bill_amendments(bill_text: str) -> list[AmendmentBlock]:
    """Top-level parser: return one AmendmentBlock per "Section X is amended" header."""
    if not bill_text:
        return []
    blocks: list[AmendmentBlock] = []
    chain_title: str | None = None
    # Prefixed headers are parsed first, so look up names by source position.
    codes = [(m.end(), m["title"] or ACT_TO_TITLE["internal revenue code"])
             for m in _NAMED_CODE_RE.finditer(bill_text)]
    headers = list(_gather_headers(bill_text))
    clauses = _law_clauses(bill_text)
    clause_reviews = {}
    for i, (m, sect) in enumerate(headers):
        header = m.group("header")
        # Whole-act blocks short-circuit target resolution: they don't
        # touch a specific section, so there's no corpus row to look up.
        if sect.startswith("wholeact"):
            blocks.append(AmendmentBlock(
                target=f"wholeact:{sect.replace('wholeact-', '').replace('wholeact','?')}",
                raw=bill_text[m.start():_find_block_end(bill_text, m.end())],
                parse_warnings=[],
            ))
            continue
        laws = _other_laws_at(clauses, m.start())
        context_title = _scan_context_title(bill_text[:m.start()], bill_text)
        reference_title = chain_title
        if _SUCH_CODE_RE.search(header):
            pos = bisect_right(codes, m.start(), key=lambda code: code[0])
            if pos:
                reference_title = codes[pos - 1][1]
        from_mention = (
            _resolve_target(header, sect, context_title, reference_title)
            and not _resolve_target(header, sect, None, reference_title)
            and not re.search(r"\bCode\b", header))
        if laws and (_is_bare(m) or from_mention):
            # The header names no law itself, so an earlier mention doesn't settle it.
            target = f"unscoped:{sect}"
            clause_reviews[i] = "the bill assigns bare section references to " + " and ".join(
                law if law.lower().startswith("title ") else f"the {law}" for law in laws)
            if context_title:
                chain_title = None  # "Such Code" after it isn't an earlier header's title.
        else:
            target = _resolve_target(header, sect, context_title, reference_title)
            if target and not target.startswith("unresolved"):
                mt = re.match(r"(\d+)\s+USC\b", target)
                if mt:
                    chain_title = mt.group(1)
            else:
                target = _classify_non_usc(header, sect) or target
        if target is None:
            # Couldn't resolve the citation. Record as a fully-unparsed block.
            blocks.append(AmendmentBlock(
                target=f"unresolved:{sect}",
                raw=bill_text[m.start():_find_block_end(bill_text, m.end())],
                parse_warnings=["could not resolve citation from header"],
            ))
            continue

        end = _find_block_end(bill_text, m.end())
        body = bill_text[m.end():end]
        warnings: list[str] = []

        # If the header itself says "is amended to read as follows: ___",
        # the whole block is a single amend-to-read op.
        atr = _AMEND_TO_READ_RE.search(bill_text[m.start():end])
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
    _mark_for_review(bill_text, headers, blocks, clause_reviews)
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


def _corpus_span(target: str, body: str,
                 resolve_scope) -> tuple[int, int] | None:
    """Locate `target`'s scope in `body` using corpus as the authority.

    axiom-corpus stores subsections and paragraphs as their own rows
    (`us/statute/26/63/b/6`), so the exact text of the scope is a fact we
    can look up rather than a structure we have to re-derive from prose
    with marker heuristics. We fetch that row and find its body inside
    the block text.

    The match must be unique: corpus text appearing twice in the parent
    means we cannot say which copy the amendment means.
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
    spans = _norm_spans(body, scope_text, bounded=False)
    if len(spans) != 1:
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
             resolve_scope=None, body_is_exact: bool = True) -> tuple[str, bool, str]:
    """Apply a single Op to ``body`` (the text covering ``block_target``).

    Returns (new_body, applied, note). `note` carries a short reason
    when applied=False so the UI can show "couldn't apply this op
    because needle not found" rather than dropping silently.

    Scope is established corpus-first. `resolve_scope(citation) -> str |
    None` returns the body of the EXACT corpus row for a citation (never
    an ancestor); corpus stores subsections and paragraphs as addressable
    rows, so for those levels the scope is a lookup rather than a guess.
    Marker-heuristic slicing remains the fallback for subparagraph and
    deeper, where corpus has no row — those ops are tagged
    ``scope_source='sliced'`` so nothing downstream mistakes a heuristic
    scope for a verified one.

    `body_is_exact` says whether `body` really is `block_target`'s text.
    When corpus only had an ancestor, an op we can't scope must NOT be
    applied against the whole ancestor: that is how an edit aimed at
    subsection (b) lands in subsection (a).
    """
    if op.scope_review:
        return body, False, op.scope_review

    sub_offsets: tuple[int, int] | None = None
    work_text = body
    scope_unresolved = False

    if op.target != block_target:
        span = _corpus_span(op.target, body, resolve_scope)
        if span is not None:
            op.scope_source = "corpus"
            work_text, sub_offsets = body[span[0]:span[1]], span
        else:
            sliced = _slice_for(op.target, body)
            if sliced is not None:
                op.scope_source = "sliced"
                work_text, sub_offsets = sliced
            elif op.kind not in ("strike-insert", "strike"):
                return body, False, (
                    f"couldn't locate {op.target} within {block_target}"
                )
            else:
                # Neither corpus nor the slicer could delimit the scope.
                # Fall back to the whole block, but demand a UNIQUE
                # boundary-safe match: a needle occurring exactly once is
                # in the named scope whether or not we could bound it.
                op.scope_source = "unscoped"
                scope_unresolved = True
    else:
        op.scope_source = "block" if body_is_exact else "ancestor"
        if not body_is_exact:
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


def apply_block(block: AmendmentBlock, corpus_body: str,
                slice_for_target, *, resolve_scope=None,
                body_is_exact: bool = True) -> AppliedBlock:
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
    block_scope_exact = body_is_exact
    if body_is_exact:
        block_slice = corpus_body
    else:
        span = _corpus_span(block.target, corpus_body, resolve_scope)
        if span is not None:
            block_slice = corpus_body[span[0]:span[1]]
            block_scope_exact = True
        else:
            sliced = slice_for_target(corpus_body, block.target)
            if sliced and sliced[0]:
                block_slice = sliced[0]
                block_scope_exact = True
                out.notes.append(
                    f"scope for {block.target} came from marker heuristics, "
                    f"not a corpus row"
                )
            else:
                # No corpus row and no locatable slice: `corpus_body` is
                # a wider section than the bill targets. Ops run against
                # it only under the unique-match rule in apply_op.
                block_slice = corpus_body
                out.notes.append(
                    f"corpus has no row for {block.target}; showing the "
                    f"enclosing section"
                )
    out.before_text = block_slice

    current = block_slice
    for op in block.operations:
        new_current, ok, note = apply_op(
            op, current, block.target,
            resolve_scope=resolve_scope, body_is_exact=block_scope_exact)
        if ok:
            out.applied.append(op)
            current = new_current
        else:
            out.unapplied.append((op, note))
            out.notes.append(note)

    out.after_text = current
    return out
