"""Generated citation formatting, nesting, and op scope checks."""

import sqlite3
from contextlib import closing

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from axiom_bills._common.citation_scope import (
    has_invalid_subdivisions,
    is_ancestor,
    normalize_citation,
    op_affects_encoding,
)
from axiom_bills._common.corpus_client import citation_to_path
from axiom_bills._common.diff_precompute import _related_encodings_exist
from axiom_bills._common.variants import _encodings_for_section

CODE_SPELLINGS = {
    "USC": ("USC", "U.S.C.", "U. S. C.", "u.s.c."),
    "CFR": ("CFR", "C.F.R.", "c.f.r."),
}
SECTIONS = {
    "USC": ("32", "32A", "1396a", "300hh-14", "290bb-31a", "1396u–1"),
    "CFR": ("273.3", "273.10"),
}
SPACING = st.sampled_from((" ", "  ", "\t", "\n "))
SUBDIVISIONS = st.tuples(
    st.sampled_from(("a", "b")),
    st.sampled_from(("1", "2")),
    st.sampled_from(("A", "B")),
    st.sampled_from(("i", "ii")),
)
PARENT_OP_AFFECTS_DESCENDANT = {
    "add-end": False,
    "insert-after": False,
    "insert-before": False,
    "strike": True,
    "strike-insert": True,
    "amend-to-read": True,
    "repeal": True,
    "redesignate": True,
}

PREFIX_NEIGHBORS = (
    ("26 USC 32", "26 USC 321"),
    ("26 USC 32", "26 USC 32A"),
    ("7 CFR 273.1", "7 CFR 273.10"),
)

SQL_EDGE_PAIRS = (
    ("26 USC 32(A)", "26 USC 32(a)(1)"),
    ("26 USC 32%", "26 USC 321(a)"),
    ("26 USC 3_", "26 USC 32(a)"),
    ("26 USC 32%", "26 USC 32%(a)"),
    ("26 USC 3_", "26 USC 3_(a)"),
    ("7 CFR 273", "7 CFR 273.3"),
)


@st.composite
def citation_parts(draw):
    code = draw(st.sampled_from(tuple(CODE_SPELLINGS)))
    title = draw(st.one_of(st.just(26), st.integers(min_value=1, max_value=54)))
    section = draw(st.sampled_from(SECTIONS[code]))
    return title, code, section


@st.composite
def malformed_prefix_citations(draw):
    title, code, section = draw(citation_parts())
    spelling = draw(st.sampled_from(CODE_SPELLINGS[code]))
    separator = draw(st.sampled_from(("..", "...", ".,", ".;", " . ", ":", "..§")))
    return f"{title} {spelling}{separator}{section}"


@st.composite
def note_citations(draw):
    spelling = draw(st.sampled_from(CODE_SPELLINGS["USC"]))
    section = draw(st.sampled_from(SECTIONS["USC"]))
    spaces = draw(SPACING)
    subsection = draw(st.sampled_from(("", "(a)", " ( a ) (1)")))
    qualifier = draw(st.sampled_from((" note", " (note)", ", Note")))
    return f"§{spaces}26 {spelling} {section}{subsection}{qualifier}"


def canonical(parts, subdivisions=()):
    title, code, section = parts
    return f"{title} {code} {section}" + "".join(f"({label})" for label in subdivisions)


def variants(parts, subdivisions, space):
    title, code, section = parts
    stems = [f"{title}{space}{spelling}" for spelling in CODE_SPELLINGS[code]]
    if (title, code) == (26, "USC"):
        stems.extend((f"IRC{space}section", "IRC"))
    gaps = ("", space) if subdivisions else ("",)
    for gap in gaps:
        suffix = section + "".join(
            f"{gap}({gap}{label}{gap})" for label in subdivisions
        )
        for stem in stems:
            for marker in ("", "§", f"§{space}", f"§§{space}"):
                yield f"{space}{stem}{space}{marker}{suffix}{space}"


@given(st.one_of(st.text(), malformed_prefix_citations(), note_citations()))
@example("IRC §§ 1")
@example("26 U.S.C..32")
@example("§ 26 U.S.C. 32 (note)")
@example("26 U.S.C..32(a)(note)")
@settings(deadline=None)
def test_normalization_is_idempotent_and_cleans_whitespace(citation):
    normalized = normalize_citation(citation)
    assert normalize_citation(normalized) == normalized
    assert "§" not in normalized
    assert "  " not in normalized
    assert normalized == normalized.strip()


@given(citation_parts(), SUBDIVISIONS, st.integers(0, 4), SPACING)
@example(
    parts=(42, "USC", "300hh-14"), labels=("b", "1", "B", "ii"), depth=1, space=" "
)
@settings(deadline=None)
def test_formatting_variants_normalize_identically(parts, labels, depth, space):
    subdivisions = labels[:depth]
    expected = canonical(parts, subdivisions)
    for variant in variants(parts, subdivisions, space):
        assert normalize_citation(variant) == expected


@given(citation_parts(), SUBDIVISIONS, st.integers(0, 2))
@settings(deadline=None)
def test_ancestors_form_a_strict_transitive_chain(parts, labels, depth):
    parent, child, grandchild = (
        canonical(parts, labels[:level]) for level in range(depth, depth + 3)
    )
    for citation in (parent, child, grandchild):
        assert not is_ancestor(citation, citation)
    for ancestor, descendant in (
        (parent, child),
        (child, grandchild),
        (parent, grandchild),
    ):
        assert is_ancestor(ancestor, descendant)
        assert not is_ancestor(descendant, ancestor)


@pytest.mark.parametrize(("first", "second"), PREFIX_NEIGHBORS)
def test_section_prefix_without_a_boundary_is_unrelated(first, second):
    assert not is_ancestor(first, second)
    assert not is_ancestor(second, first)


@given(citation_parts(), SUBDIVISIONS, SPACING, st.text(), st.data())
@settings(deadline=None)
def test_op_scope_is_independent_of_formatting(parts, labels, space, other_kind, data):
    title, code, section = parts
    parent = parts, labels[:1]
    child = parts, labels[:2]
    sibling = parts, (labels[0], "3")
    unrelated = (title, code, section + "1"), labels[:2]

    for encoding, target, affects_all in (
        (child, child, True),
        (parent, child, True),
        (child, parent, False),
        (child, sibling, False),
        (child, unrelated, False),
    ):
        a, b = canonical(*encoding), canonical(*target)
        raw_encoding = data.draw(
            st.sampled_from(tuple(variants(*encoding, space))), label="encoding"
        )
        raw_target = data.draw(
            st.sampled_from(tuple(variants(*target, space))), label="target"
        )
        for kind in (*PARENT_OP_AFFECTS_DESCENDANT, other_kind):
            expected = affects_all or (
                target == parent and PARENT_OP_AFFECTS_DESCENDANT.get(kind, True)
            )
            assert op_affects_encoding(a, b, kind) is expected
            assert op_affects_encoding(raw_encoding, b, kind) is expected
            assert op_affects_encoding(a, raw_target, kind) is expected
            assert op_affects_encoding(raw_encoding, raw_target, kind) is expected


@pytest.mark.parametrize(
    ("citation", "expected"),
    (
        ("26 USC 32.", "26 USC 32"),
        ("26 USC 32(a),", "26 USC 32(a)"),
        ("7 CFR 273.3;", "7 CFR 273.3"),
    ),
)
def test_trailing_punctuation_preserves_scope(citation, expected):
    assert normalize_citation(citation) == expected
    assert op_affects_encoding(citation, expected, "add-end")


def test_empty_after_normalization_has_no_scope():
    assert not op_affects_encoding("§", " ", "strike")


def assert_sql_matches_python(first, second, *, related=None):
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE axiom_encodings (id, repo, file_path, citation)")
        for encoding, target in ((first, second), (second, first)):
            conn.execute("DELETE FROM axiom_encodings")
            conn.execute(
                "INSERT INTO axiom_encodings (citation) VALUES (?)", (encoding,)
            )
            expected = related
            if expected is None:
                expected = (
                    encoding == target
                    or is_ancestor(encoding, target)
                    or is_ancestor(target, encoding)
                )
            assert bool(_encodings_for_section(conn, target)) is expected
            assert _related_encodings_exist(conn, target) is expected


@given(citation_parts(), SUBDIVISIONS)
@settings(deadline=None)
def test_sql_candidates_agree_with_python_for_generated_pairs(parts, labels):
    section = canonical(parts)
    for target in (
        section,
        canonical(parts, labels),
        f"{section}1",
        f"{section}1(a)",
    ):
        assert_sql_matches_python(section, target)


@pytest.mark.parametrize(("first", "second"), SQL_EDGE_PAIRS)
def test_sql_candidates_use_literal_citation_prefixes(first, second):
    assert_sql_matches_python(first, second)


def test_sql_candidates_keep_notes_outside_codified_scope():
    assert_sql_matches_python("26 USC 32", "26 USC 32(a) note", related=False)


@given(
    st.integers(1, 54),
    st.sampled_from(SECTIONS["USC"]),
    SUBDIVISIONS,
    st.integers(0, 4),
)
@settings(deadline=None)
def test_sql_candidates_match_legacy_and_canonical_notes(title, section, labels, depth):
    stem = canonical((title, "USC", section), labels[:depth])
    legacy_note = f"{stem}(note)"
    canonical_note = f"{stem} note"
    assert_sql_matches_python(legacy_note, canonical_note, related=True)
    for note in (legacy_note, canonical_note):
        assert_sql_matches_python(stem, note, related=False)


@given(
    st.integers(1, 54),
    st.sampled_from(SECTIONS["USC"]),
    SPACING,
    st.sampled_from(("(note)", " (NOTE)", ", note", " Note")),
    st.sampled_from(("1", "b", "b-1")),
)
@settings(deadline=None)
def test_note_descendants_share_only_their_enclosing_note_scope(
    title, section, gap, marker, label
):
    stem = f"{title} USC {section}(a)"
    note = f"{stem} note"
    child = f"{note}({label})"
    raw_child = f"{stem}{marker}{gap}({gap}{label}{gap})."
    assert normalize_citation(raw_child) == child
    assert is_ancestor(note, child)
    assert op_affects_encoding(note, raw_child, "strike-insert")
    assert op_affects_encoding(child, note, "strike-insert")
    assert not op_affects_encoding(child, note, "add-end")
    assert not op_affects_encoding(stem, child, "strike-insert")
    assert not op_affects_encoding(
        f"{title} USC {section} note", child, "strike-insert"
    )
    for root in (note, f"{stem}(NOTE)"):
        assert_sql_matches_python(root, raw_child, related=True)
        assert_sql_matches_python(root, child, related=True)


@given(
    spelling=st.sampled_from(CODE_SPELLINGS["USC"]),
    space=SPACING,
    prefix=st.sampled_from(("Sec.", "Sec", "SEC.")),
)
@example(spelling="U.S.C.", space=" ", prefix="Sec.")
@settings(deadline=None)
def test_usc_section_prefix_is_routable(spelling, space, prefix):
    citation = normalize_citation(f"6{space}{spelling}{space}{prefix}{space}279(b)(2)")
    assert citation == "6 USC 279(b)(2)"
    assert citation_to_path(citation) == "us/statute/6/279/b/2"


@given(
    label=st.sampled_from(("1", "aa", "A-1", "2A")),
    marker=st.sampled_from((" note", "(note)", ", NOTE")),
    invalid=st.sampled_from(("§", "/", " ", "!", "_")),
    space=SPACING,
)
@settings(deadline=None)
def test_invalid_raw_note_labels_cannot_become_corpus_paths(
    label, marker, invalid, space
):
    stem = f"§ 26 USC 33{marker}"
    valid = f"{stem}{space}({space}{label}{space})"
    malformed = f"{stem}{space}({label}{invalid}b)"
    assert not has_invalid_subdivisions(valid)
    assert citation_to_path(valid) == f"us/statute/26/33/note/{label}"
    assert has_invalid_subdivisions(malformed)
    assert citation_to_path(malformed) is None
    # The trailing sign is specifically dangerous: normalization drops it.
    signed = f"{stem}({label}§)"
    assert has_invalid_subdivisions(signed)
    assert citation_to_path(signed) is None
