"""Which encoded files can a bill op actually affect?

Citations nest: '7 USC 2015' contains '7 USC 2015(d)(2)(A)'. Matching a
section citation against axiom_encodings by prefix (both directions)
finds every related file — but *related* is not *affected*, and treating
them the same fanned one add-end op against §2015 into nine no-content
variants (every statutes/7/2015/... child file).

The rule, per op:

* the file whose citation equals the op's target is affected;
* ancestor files (their citation contains the target) are affected —
  they encode the scope the op edits;
* descendant files (nested under the target) are affected only by
  MODIFYING ops (strike, strike-insert, amend-to-read, repeal,
  redesignate) — rewriting or striking the parent's text can reach the
  text a child file encodes. ADDITIVE ops (add-end, insert-after,
  insert-before) append new provisions and cannot change any existing
  child — new text lands in the encoder backlog instead.
"""
from __future__ import annotations

import re

from .citations import NUMBERED_SECTION_PATTERN, SUBDIVISION_LABEL_PATTERN, USC_SECTION_PATTERN


ADDITIVE_OP_KINDS = {"add-end", "insert-after", "insert-before"}
NOTE_EDIT_REVIEW_REASON = "note edits are review-only until note scope is grammar-proven"

# Consume repeated terminal dots in the same pass as the abbreviation.
USC_ABBREVIATION_PATTERN = r"U\.?\s*S\.?\s*C\.*"
USC_SECTION_PREFIX_PATTERN = r"(?:Sec\.?\s*)?"
_CFR_SPELLING = r"C\.?\s*F\.?\s*R\.*"
_CODE_PREFIX = re.compile(
    rf"^(\d+) *({USC_ABBREVIATION_PATTERN}|{_CFR_SPELLING})"
    rf"(?=$|[ .,;:]|{USC_SECTION_PREFIX_PATTERN}\d)",
    re.IGNORECASE,
)
_SUBDIVISIONS = rf"(?: *\( *{SUBDIVISION_LABEL_PATTERN} *\))*"
_NUMBERED_SECTION = {
    "USC": re.compile(
        rf"{USC_SECTION_PREFIX_PATTERN}({USC_SECTION_PATTERN})({_SUBDIVISIONS})",
        re.IGNORECASE,
    ),
    "CFR": re.compile(rf"((?:\d+\.)*{NUMBERED_SECTION_PATTERN})({_SUBDIVISIONS})"),
}
# The note qualifier can be a parenthetical that resembles a subsection.
USC_NOTE_MARKER_PATTERN = r"(?:\s*\(\s*note\s*\)|(?:\s*,\s*|\s+)note\b)"
_SESSION_LAW_NOTE = re.compile(
    rf"^\s*(?:(?P<title>\d+)\s*{USC_ABBREVIATION_PATTERN}|IRC\s*(?:section\s+)?)"
    rf"\s*{USC_SECTION_PREFIX_PATTERN}"
    rf"(?P<section>{USC_SECTION_PATTERN})"
    r"(?P<subdivisions>(?:\s*\((?!\s*note\s*\))[^)]+\))*)"
    rf"{USC_NOTE_MARKER_PATTERN}(?P<note_subdivisions>{_SUBDIVISIONS})",
    re.IGNORECASE,
)
# The Internal Revenue Code is codified verbatim as Title 26.
_IRC_SECTION = re.compile(r"^IRC +(?:section +)?(?=\d)", re.IGNORECASE)


def has_invalid_subdivisions(citation: str) -> bool:
    """Reject malformed parentheticals before lossy citation normalization.

    Section signs are permitted outside labels, but not inside them.
    Whitespace surrounding a label is formatting, not part of the label.
    """
    groups = list(re.finditer(r"\(([^()]*)\)", citation))
    if any(
        re.fullmatch(SUBDIVISION_LABEL_PATTERN, group[1].strip()) is None
        for group in groups
    ):
        return True
    remainder = re.sub(r"\([^()]*\)", "", citation)
    return "(" in remainder or ")" in remainder

# SQLite candidate searches use literal, case-sensitive boundaries. Check
# source identity in Python before accepting a candidate found by prefix.
RELATED_CITATIONS_SQL = """(
    citation = :target
    OR (citation <> '' AND (
        instr(:target, citation || '(') = 1 OR instr(:target, citation || '.') = 1
    ))
    OR (:target <> '' AND (
        instr(citation, :target || '(') = 1 OR instr(citation, :target || '.') = 1
    ))
)"""


def normalize_citation(citation: str) -> str:
    """Collapse citation format drift to the tracker's canonical form.

    rulespec-us files aren't uniform: rule sources appear as
    '20 U.S.C. 1070a(b)(5)', '26 USC 32(a)', 'IRC section 63(c)(5)',
    with or without '§'. Prefix comparisons silently fail across the
    drift, so every comparison boundary routes through here.
    """
    if not citation:
        return citation
    out = re.sub(r"\s+", " ", citation.replace("§", " ")).strip()
    note = _SESSION_LAW_NOTE.match(out)
    if note is not None:
        title = note["title"] or "26"
        labels = re.findall(r"\(([^)]+)\)", note["subdivisions"])
        subdivisions = "".join(f"({label.strip()})" for label in labels)
        note_subdivisions = note["note_subdivisions"].replace(" ", "")
        suffix = out[note.end():].strip()
        canonical_note = f"{title} USC {note['section']}{subdivisions} note{note_subdivisions}"
        if suffix and suffix not in (".", ",", ";", ":"):
            canonical_note += f" {suffix}"
        return canonical_note

    out = _IRC_SECTION.sub("26 USC ", out)
    prefix = _CODE_PREFIX.match(out)
    if prefix is None:
        return out

    title, spelling = prefix.groups()
    code = spelling.replace(".", "").replace(" ", "").upper()
    normalized = f"{title} {code}"
    suffix = out[prefix.end():]
    section_citation = suffix.lstrip()
    match = _NUMBERED_SECTION[code].match(section_citation)
    if match is not None:
        section, subdivisions = match.groups()
        normalized += f" {section}{subdivisions.replace(' ', '')}"
        suffix = section_citation[match.end():]
    if suffix.strip() in (".", ",", ";", ":"):
        suffix = ""
    return normalized + suffix


def is_session_law_note(citation: str) -> bool:
    """Whether a raw or normalized USC citation names a note."""
    return _SESSION_LAW_NOTE.match(citation.replace("§", " ")) is not None


def is_ancestor(ancestor: str, descendant: str) -> bool:
    """True if `descendant` is strictly nested inside `ancestor`.

    The SQL candidate lookup uses this boundary in both directions and also
    accepts exact matches. Compare canonical citations here.

    '26 USC 32' is an ancestor of '26 USC 32(a)(1)';
    '7 CFR 273' of '7 CFR 273.3'; '26 USC 32 note' of '26 USC 32 note(1)'.
    """
    if not ancestor or not descendant or ancestor == descendant:
        return False
    return descendant.startswith((ancestor + "(", ancestor + ".")) and (
        is_session_law_note(ancestor) == is_session_law_note(descendant)
    )


def related_citations(first: str, second: str) -> bool:
    """Whether canonical citations name the same source or a containing scope."""
    return first == second or is_ancestor(first, second) or is_ancestor(second, first)


def op_affects_encoding(encoding_citation: str, op_target: str,
                        op_kind: str) -> bool:
    """Can this op change what `encoding_citation`'s file encodes?

    Inputs are normalized here — this is the single choke point every
    scope decision flows through, so format drift ('20 U.S.C. 1070a')
    can never silently fail a comparison even if a caller passes a raw
    string.
    """
    encoding_citation = normalize_citation(encoding_citation)
    op_target = normalize_citation(op_target)
    if not encoding_citation or not op_target:
        return False
    if encoding_citation == op_target:
        return True
    # File encodes a scope containing the target: any edit inside it
    # (including appended text) is this file's business.
    if is_ancestor(encoding_citation, op_target):
        return True
    # File is nested under the target: only ops that rewrite or strike
    # existing text can reach it. Appending new text cannot.
    if is_ancestor(op_target, encoding_citation):
        return op_kind not in ADDITIVE_OP_KINDS
    return False


_USC_DOTTED = re.compile(r"\bU\.\s*S\.\s*C\.")
_CFR_DOTTED = re.compile(r"\bC\.\s*F\.\s*R\.")
# 'IRC section 63(c)(5)' / 'IRC § 24(h)' — the Internal Revenue Code is
# codified verbatim as Title 26, so this act-name form maps exactly.
_INDEXED_IRC_SECTION = re.compile(r"\bIRC\s+(?:section\s+|§\s*)?(?=\d)")


def normalize_indexed_citation(citation: str) -> str:
    """Collapse citation format drift to the tracker's canonical form.

    rulespec-us files aren't uniform: rule sources appear as
    '20 U.S.C. 1070a(b)(5)', '26 USC 32(a)', 'IRC section 63(c)(5)',
    with or without '§'. Prefix comparisons silently fail across the
    drift, so every comparison boundary routes through here.
    """
    if not citation:
        return citation
    out = _USC_DOTTED.sub("USC", citation)
    out = _CFR_DOTTED.sub("CFR", out)
    out = _INDEXED_IRC_SECTION.sub("26 USC ", out)
    out = out.replace("§", " ")
    return re.sub(r"\s+", " ", out).strip()


def is_indexed_ancestor(ancestor: str, descendant: str) -> bool:
    """True if `descendant` is strictly nested inside `ancestor`.

    Mirrors the SQL predicate used to find candidates:
    '26 USC 32' is an ancestor of '26 USC 32(a)(1)';
    '7 CFR 273' of '7 CFR 273.3'.
    """
    if not ancestor or not descendant or ancestor == descendant:
        return False
    return descendant.startswith((ancestor + "(", ancestor + "."))


def op_affects_indexed_encoding(encoding_citation: str, op_target: str,
                        op_kind: str) -> bool:
    """Can this op change what `encoding_citation`'s file encodes?

    Inputs are normalized here — this is the single choke point every
    scope decision flows through, so format drift ('20 U.S.C. 1070a')
    can never silently fail a comparison even if a caller passes a raw
    string.
    """
    if not encoding_citation or not op_target:
        return False
    encoding_citation = normalize_indexed_citation(encoding_citation)
    op_target = normalize_indexed_citation(op_target)
    if encoding_citation == op_target:
        return True
    # File encodes a scope containing the target: any edit inside it
    # (including appended text) is this file's business.
    if is_indexed_ancestor(encoding_citation, op_target):
        return True
    # File is nested under the target: only ops that rewrite or strike
    # existing text can reach it. Appending new text cannot.
    if is_indexed_ancestor(op_target, encoding_citation):
        return op_kind not in ADDITIVE_OP_KINDS
    return False
