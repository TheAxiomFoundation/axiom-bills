"""citation_to_path and _parent_paths build the paths the corpus stores."""
import pytest
from hypothesis import example, given, strategies as st

from axiom_bills._common.corpus_client import _parent_paths, citation_to_path


@pytest.mark.parametrize("citation, path", [
    ("26 USC 213", "us/statute/26/213"),
    ("26 USC 213(a)(1)", "us/statute/26/213/a/1"),
    ("26 USC 213(note)", "us/statute/26/213/note"),
    ("26 USC 32(note)(b)", "us/statute/26/32/note/b"),
    ("42 USC 300hh-14", "us/statute/42/300hh-14"),
    # The corpus stores a CFR part and section as separate segments.
    ("7 CFR 273.9", "us/regulation/7/273/9"),
    ("7 CFR 273.3(b)(2)", "us/regulation/7/273/3/b/2"),
    ("42 CFR 435.603", "us/regulation/42/435/603"),
    ("26 CFR 1.1-1", None),  # hyphenated CFR sections are not mapped yet
    ("Social Security Act 1902", None),
])
def test_citation_to_path(citation, path):
    assert citation_to_path(citation) == path


def test_cfr_path_has_no_dotted_segment():
    path = citation_to_path("45 CFR 155.305(f)")
    assert path == "us/regulation/45/155/305/f"
    assert all("." not in segment for segment in path.split("/"))


@pytest.mark.parametrize("citation", [
    "26 USC 33 note(b/1)",
    "26 USC 33(b/1) note",
    "26 USC 33 note(b§)",
])
def test_note_path_rejects_invalid_subdivision(citation):
    assert citation_to_path(citation) is None


@pytest.mark.parametrize(("citation", "path"), [
    ("26 USC 33(b/1)", "us/statute/26/33/b/1"),
    ("7 CFR 273.3(b/1)", "us/regulation/7/273/3/b/1"),
])
def test_codified_path_keeps_main_mapping(citation, path):
    assert citation_to_path(citation) == path


def test_corpus_path_preserves_valid_subdivision_labels():
    assert citation_to_path("26 USC 33 note ( A-1 ) ( ii )") == (
        "us/statute/26/33/note/A-1/ii"
    )


def test_statute_fallback_stops_at_the_section():
    assert _parent_paths("us/statute/26/3121/a/1") == [
        "us/statute/26/3121/a", "us/statute/26/3121",
    ]
    assert _parent_paths("us/statute/26/3121") == []


@given(
    prefix=st.lists(st.sampled_from(["a", "1", "A"]), max_size=2),
    suffix=st.lists(st.sampled_from(["b", "2", "B"]), max_size=3),
    marker=st.sampled_from(["(note)", " note", ", note", "(NOTE)"]),
)
@example(prefix=["a"], suffix=["b"], marker="(note)")
def test_note_paths_stop_at_the_note_document(prefix, suffix, marker):
    citation = "26 USC 32" + "".join(f"({label})" for label in prefix)
    citation += marker + "".join(f"({label})" for label in suffix)
    root = ["us", "statute", "26", "32", *prefix, "note"]
    path = citation_to_path(citation)

    assert path == "/".join(root + suffix)
    assert _parent_paths(path) == [
        "/".join(root + suffix[:size]) for size in reversed(range(len(suffix)))
    ]


def test_regulation_fallback_stops_at_the_section_not_the_part():
    assert _parent_paths("us/regulation/7/273/3/b/2") == [
        "us/regulation/7/273/3/b", "us/regulation/7/273/3",
    ]
    assert _parent_paths("us/regulation/7/273/3") == []
