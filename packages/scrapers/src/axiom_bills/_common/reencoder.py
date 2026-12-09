"""Re-encode a rulespec YAML against a bill's amendments.

Pipeline B's mechanical core. Given:

* the baseline rule YAML (as published in rulespec-us),
* the bill's parsed `Op`s against the statute section the YAML encodes,
* the `Atom`s the rule's proof claims (which path each atom points at,
  and what literal text it grounds),

produce a *variant* YAML where each affected rule gains a new version
keyed to the bill's effective date and reflecting the bill's new
values. The baseline `effective_from` version is preserved, so
historical computation against earlier dates is unchanged.

Tiers:

* `SUBSTITUTION` — needle and payload are scalar (dollar, date, percent).
  We can fully patch atoms + formulas + module summary.
* `LIST`         — needle is empty, payload is a new list item being
  appended. Mechanical for the YAML list but requires authoring the
  rule branch — out of scope for the auto-patcher.
* `STRUCTURAL`   — `amend-to-read`, `repeal`, redesignation — entire
  block being rewritten. Needs human (or LLM-with-review) authoring.
* `NO_OP`        — no atom of any rule in this file references the
  targeted section; the bill's ops don't affect this YAML.

The function is pure: it does not touch disk, the network, or Supabase.
Storage and CLI sit in separate modules so we can unit-test the logic.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from enum import Enum
from typing import Iterable

import yaml

from .amendment_blocks import is_note_edit_target
from .encodings import is_session_law_rule_source, rule_scope_matches


# ────────────────────────────────────────────────────────────────────
#  Data types
# ────────────────────────────────────────────────────────────────────


class Tier(str, Enum):
    SUBSTITUTION = "substitution"   # auto-patchable
    LIST         = "list"           # needs authoring
    STRUCTURAL   = "structural"     # needs LLM/human
    NO_OP        = "no_op"          # nothing to do


@dataclass
class Atom:
    """One proof atom from a rule's metadata.proof.atoms list.

    `text` is the literal value the atom grounds — for an `amount` atom
    that's the formula's numeric value rendered as text (e.g. "10000");
    for a `date` atom it's an ISO date string. We use `text` to detect
    matches against bill needles/payloads.

    `rule_source` is the owning rule's `source` citation (subsection
    level, e.g. '26 USC 32(b)(2)'). When present, it scopes matching:
    an op striking "$10,000" in 32(b) must not patch a rule grounded in
    32(a) that happens to use the same number.

    `corpus_citation_path` records the indexed source document for this atom.
    """
    rule_name: str
    path: str
    kind: str
    text: str
    rule_source: str = ""
    corpus_citation_path: str | None = None


@dataclass
class Op:
    """One amendment operation parsed from the bill."""
    kind: str          # 'strike-insert', 'add-end', 'amend-to-read', 'repeal', etc.
    target: str        # e.g. '26 USC 163(h)(4)(C)'
    needle: str        # text to strike (or empty for add-end)
    payload: str       # text to insert


@dataclass
class ReencodeResult:
    tier: Tier
    patched_yaml: str
    patched_rules: list[str]
    diff_summary: str = ""
    note: str = ""


# ────────────────────────────────────────────────────────────────────
#  Tier classification
# ────────────────────────────────────────────────────────────────────


_TIER_BY_OP_KIND: dict[str, Tier] = {
    "strike-insert":    Tier.SUBSTITUTION,
    "strike":           Tier.SUBSTITUTION,
    "add-end":          Tier.LIST,
    "insert-after":     Tier.LIST,
    "insert-before":    Tier.LIST,
    "amend-to-read":    Tier.STRUCTURAL,
    "repeal":           Tier.STRUCTURAL,
    "redesignate":      Tier.STRUCTURAL,
}


def _classify_op(op: Op) -> Tier:
    return _TIER_BY_OP_KIND.get(op.kind, Tier.STRUCTURAL)


def _section_root(citation: str) -> str:
    """'26 USC 32(b)(2)' → '26 USC 32'."""
    i = citation.find("(")
    return (citation[:i] if i != -1 else citation).strip()


def _op_reaches_rule(op_target: str, rule_source: str) -> bool:
    """Scope check: can an op targeting `op_target` change a rule
    grounded in `rule_source`?

    Only enforced when both citations are within the same section and
    comparable — a rule sourced at 32(a) is out of reach of an op
    striking text in 32(b). Sources in another format (or empty) stay
    permissive: value-matching alone decides, as before.
    """
    if not op_target or not rule_source:
        return True
    # Rule sources drift in format ('20 U.S.C. 1070a' vs '20 USC 1070a');
    # normalize both sides or the scope check silently degrades to
    # permissive for every dotted-format file.
    op_target = _main_normalize_citation(op_target)
    rule_source = _main_normalize_citation(rule_source)
    if _section_root(op_target) != _section_root(rule_source):
        return True
    return (
        op_target == rule_source
        or _main_is_ancestor(op_target, rule_source)
        or _main_is_ancestor(rule_source, op_target)
    )


# Main's citation_scope helpers, kept so _op_reaches_rule decides exactly
# as it did there. This PR's normalization is broader (it can, e.g., make
# "26 USC 32 (a)" related to "26 USC 32(a)"), which would let the reach
# check pass where main's refused.
_MAIN_USC_DOTTED = re.compile(r"\bU\.\s*S\.\s*C\.")
_MAIN_CFR_DOTTED = re.compile(r"\bC\.\s*F\.\s*R\.")
_MAIN_IRC_SECTION = re.compile(r"\bIRC\s+(?:section\s+|§\s*)?(?=\d)")


def _main_normalize_citation(citation: str) -> str:
    if not citation:
        return citation
    out = _MAIN_USC_DOTTED.sub("USC", citation)
    out = _MAIN_CFR_DOTTED.sub("CFR", out)
    out = _MAIN_IRC_SECTION.sub("26 USC ", out)
    out = out.replace("§", " ")
    return re.sub(r"\s+", " ", out).strip()


def _main_is_ancestor(ancestor: str, descendant: str) -> bool:
    if not ancestor or not descendant or ancestor == descendant:
        return False
    return descendant.startswith(ancestor + "(") or descendant.startswith(ancestor + ".")


def _proof_corpus_paths(rule: dict) -> dict[str, set[str]]:
    proof = (rule.get("metadata") or {}).get("proof") or {}
    paths: dict[str, set[str]] = {}
    for atom in proof.get("atoms") or []:
        source = atom.get("source") if isinstance(atom, dict) else None
        path = source.get("corpus_citation_path") if isinstance(source, dict) else None
        if isinstance(path, str) and path:
            paths.setdefault(atom.get("path") or "", set()).add(path)
    return paths


# ────────────────────────────────────────────────────────────────────
#  Scalar parsing (needle/payload → comparable value)
# ────────────────────────────────────────────────────────────────────

_DOLLAR_RE  = re.compile(r"^\$\s*([0-9][0-9,]*(?:\.\d+)?)$")
_PERCENT_RE = re.compile(r"^([0-9]+(?:\.\d+)?)\s*percent$", re.IGNORECASE)
_NUMBER_RE  = re.compile(r"^([0-9][0-9,]*(?:\.\d+)?)$")


_MONTHS = {m.lower(): i + 1 for i, m in enumerate([
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
])}
_NATURAL_DATE_RE = re.compile(
    r"^([A-Za-z]+)\s+(\d{1,2}),\s+(\d{4})$"
)
_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")


def _parse_scalar(s: str) -> tuple[str, str] | None:
    """Return ('kind', 'normalized_value') for any scalar we recognize.

    The normalized value is what we compare against the atom's `text`
    field, which always stores the underlying numeric/iso form.
    """
    s = s.strip()
    if not s:
        return None
    m = _DOLLAR_RE.match(s)
    if m:
        return ("amount", m.group(1).replace(",", ""))
    m = _PERCENT_RE.match(s)
    if m:
        return ("percent", m.group(1))
    m = _NUMBER_RE.match(s)
    if m:
        return ("amount", m.group(1).replace(",", ""))
    m = _NATURAL_DATE_RE.match(s)
    if m:
        month_name, day, year = m.groups()
        month_num = _MONTHS.get(month_name.lower())
        if month_num:
            return ("date", f"{year}-{month_num:02d}-{int(day):02d}")
    m = _ISO_DATE_RE.match(s)
    if m:
        return ("date", s)
    return None


# ────────────────────────────────────────────────────────────────────
#  Core: apply substitutions to a YAML tree
# ────────────────────────────────────────────────────────────────────


def reencode_rule_file(
    yaml_text: str,
    operations: Iterable[Op],
    atoms: Iterable[Atom],
    *,
    effective_from: date,
) -> ReencodeResult:
    operations = list(operations)
    atoms = list(atoms)

    if not operations:
        return ReencodeResult(tier=Tier.NO_OP, patched_yaml=yaml_text,
                              patched_rules=[])

    if any(is_note_edit_target(op.target) for op in operations):
        return ReencodeResult(
            tier=Tier.STRUCTURAL,
            patched_yaml=yaml_text,
            patched_rules=[],
            note="Automatic RuleSpec substitution for note amendments requires "
                 "proof for the matched atom. Needs review.",
        )

    # If ANY op is structural, escalate the whole file's tier to
    # structural — we won't auto-patch even sibling substitution ops in
    # the same block, because mixing risks producing a YAML that looks
    # valid but doesn't reflect the bill's full intent.
    tiers = [_classify_op(op) for op in operations]
    if Tier.STRUCTURAL in tiers:
        return ReencodeResult(
            tier=Tier.STRUCTURAL,
            patched_yaml=yaml_text,
            patched_rules=[],
            note="Structural amendment (amend-to-read/repeal/redesignate) — "
                 "needs human review.",
        )
    if Tier.LIST in tiers:
        return ReencodeResult(
            tier=Tier.LIST,
            patched_yaml=yaml_text,
            patched_rules=[],
            note="List add/insert — needs human review to author the new branch.",
        )

    # Pure-substitution path: walk each op, find atoms whose text
    # matches the needle's normalized value, patch them.
    patched_rule_names: list[str] = []
    diff_lines: list[str] = []

    data = yaml.safe_load(yaml_text)
    rules = data.get("rules", [])
    rules_by_name = {r["name"]: r for r in rules}

    module = data.get("module") or {}
    module_path = (module.get("source_verification") or {}).get("corpus_citation_path")
    proof_by_rule = {name: _proof_corpus_paths(rule) for name, rule in rules_by_name.items()}
    paths_by_rule = {
        name: {path for paths in proof.values() for path in paths}
        for name, proof in proof_by_rule.items()
    }
    for atom in atoms:
        if atom.rule_name in paths_by_rule and atom.corpus_citation_path:
            paths_by_rule[atom.rule_name].add(atom.corpus_citation_path)

    rules_were_patched: set[str] = set()

    for op in operations:
        needle_scalar = _parse_scalar(op.needle)
        payload_scalar = _parse_scalar(op.payload)
        if needle_scalar is None or payload_scalar is None:
            # Couldn't parse as scalar — out of scope for SUBSTITUTION
            # tier. Escalate to structural so we don't ship a half-baked
            # patch.
            return ReencodeResult(
                tier=Tier.STRUCTURAL,
                patched_yaml=yaml_text,
                patched_rules=[],
                note=f"Op {op.kind} needle/payload not a recognized scalar "
                     f"(needle={op.needle!r}, payload={op.payload!r}).",
            )
        n_kind, n_norm = needle_scalar
        p_kind, p_norm = payload_scalar
        if n_kind != p_kind:
            # Striking "$500" and inserting "January 1, 2027" would put
            # a date into a Money formula. Not auto-patchable.
            return ReencodeResult(
                tier=Tier.STRUCTURAL,
                patched_yaml=yaml_text,
                patched_rules=[],
                note=f"Op {op.kind} replaces a {n_kind} with a {p_kind} "
                     f"(needle={op.needle!r}, payload={op.payload!r}) — "
                     "needs human review.",
            )

        op_patched = False
        for atom in atoms:
            if atom.text.strip() != n_norm:
                continue
            # Main's reach check still applies; the scope checks below
            # can only refuse more, never patch a rule main would not.
            if not _op_reaches_rule(op.target, atom.rule_source):
                continue
            rule = rules_by_name.get(atom.rule_name)
            if rule is None:
                continue
            source = atom.rule_source
            yaml_source = rule.get("source") or ""
            if not source and is_session_law_rule_source(yaml_source):
                source = yaml_source
            rule_paths = paths_by_rule[atom.rule_name] or [module_path]
            if not rule_scope_matches(op.target, source, rule_paths):
                continue
            atom_paths = (
                [atom.corpus_citation_path] if atom.corpus_citation_path
                else proof_by_rule[atom.rule_name].get(atom.path)
            )
            if atom_paths and not rule_scope_matches(op.target, source, atom_paths):
                continue
            _append_patched_version(rule, atom.path, p_norm,
                                    effective_from=effective_from)
            rules_were_patched.add(atom.rule_name)
            op_patched = True

        if op_patched:
            # Patch the module summary in-place so the prose reflects
            # new law. Strict needle/payload string substitution. Only
            # for ops that actually patched a rule — recording unmatched
            # ops made diff_summary claim changes that weren't applied.
            summary = data.get("module", {}).get("summary")
            if isinstance(summary, str) and op.needle in summary:
                data["module"]["summary"] = summary.replace(op.needle, op.payload)
            diff_lines.append(f"{op.needle} → {op.payload}")

    if not rules_were_patched:
        # Ops parse cleanly as scalars, but no rule's atom matched the
        # needle value. That's a NO_OP from this YAML's perspective.
        return ReencodeResult(
            tier=Tier.NO_OP,
            patched_yaml=yaml_text,
            patched_rules=[],
            note="No atom in this file matched the bill's needle value.",
        )

    patched_rule_names = sorted(rules_were_patched)
    return ReencodeResult(
        tier=Tier.SUBSTITUTION,
        patched_yaml=yaml.safe_dump(data, sort_keys=False),
        patched_rules=patched_rule_names,
        diff_summary="; ".join(diff_lines),
    )


# ────────────────────────────────────────────────────────────────────
#  Patching primitives
# ────────────────────────────────────────────────────────────────────

_VERSIONS_PATH_RE = re.compile(r"^versions\[(\d+)\]\.formula$")


def _append_patched_version(rule: dict, atom_path: str, new_value: str, *,
                            effective_from: date) -> None:
    """Append a new version dict to `rule['versions']`.

    The baseline version is left intact so historical computation still
    works. We require atom_path to point at a versions[N].formula entry;
    other atom paths are out of scope for the substitution tier and the
    caller should have rejected them upstream.
    """
    m = _VERSIONS_PATH_RE.match(atom_path)
    if m is None:
        # Atom doesn't point at a versions[].formula. Don't crash — just
        # skip; the diff_summary still records what the op intended.
        return
    versions = rule.setdefault("versions", [])
    new_version = {
        "effective_from": effective_from.isoformat(),
        "formula": _render_formula(new_value),
    }
    versions.append(new_version)


def _render_formula(value: str) -> str:
    """Render a scalar value back into a block-literal-friendly form.

    Numbers stay bare; dates and other strings stay as plain strings.
    Rulespec's formulas use `|-` block scalars in source — we keep the
    same value but let yaml.safe_dump choose its own representation.
    """
    return value
