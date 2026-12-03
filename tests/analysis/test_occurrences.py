"""Tests for the compact occurrence flattener. [bbl-patch]"""

from onshape_mcp.analysis.occurrences import (
    flatten_occurrences,
    format_compact,
    format_grouped,
    group_by_part,
    rotation_summary,
)

I = [1.0, 0, 0, 0, 0, 1.0, 0, 0, 0, 0, 1.0, 0, 0, 0, 0, 1.0]


def _t(x=0.0, y=0.0, z=0.0, rot=None):
    t = list(rot or I)
    t[3], t[7], t[11] = x, y, z
    return t


ROT_Z180 = [-1.0, 0, 0, 0, 0, -1.0, 0, 0, 0, 0, 1.0, 0, 0, 0, 0, 1.0]

DEFINITION = {
    "rootAssembly": {
        "instances": [
            {"id": "A", "name": "Frame ASY <1>", "type": "Assembly", "documentId": "d", "elementId": "eSub"},
            {"id": "P", "name": "Plate <1>", "type": "Part", "documentId": "d", "elementId": "ePS", "partId": "JHD"},
        ],
        "occurrences": [
            {"path": ["A"], "transform": _t(0.1, 0, 0)},
            {"path": ["A", "r1"], "transform": _t(0.1, 0.0, 0.0)},
            {"path": ["A", "r2"], "transform": _t(0.1, 0.5, 0.0, ROT_Z180)},
            {"path": ["P"], "transform": _t(0, 0, 0.25), "hidden": True},
        ],
    },
    "subAssemblies": [
        {
            "documentId": "d", "elementId": "eSub", "configuration": "default",
            "instances": [
                {"id": "r1", "name": "Rail <1>", "type": "Part", "documentId": "d", "elementId": "ePS", "partId": "JFD"},
                {"id": "r2", "name": "Rail <2>", "type": "Part", "documentId": "d", "elementId": "ePS", "partId": "JFD"},
            ],
        }
    ],
}


def test_flatten_resolves_nested_names_and_skips_assembly_rows():
    rows = flatten_occurrences(DEFINITION)
    assert [r["names"] for r in rows] == [
        ["Frame ASY", "Rail"],
        ["Frame ASY", "Rail"],
        ["Plate"],
    ]
    assert rows[1]["origin_mm"] == [100.0, 500.0, 0.0]
    assert rows[1]["rotation"] == "x->-X z->+Z"
    assert rows[2]["hidden"] is True


def test_group_by_part_counts_identical_parts():
    groups = group_by_part(flatten_occurrences(DEFINITION))
    by_part = {g["partId"]: g for g in groups}
    assert by_part["JFD"]["count"] == 2
    assert by_part["JHD"]["count"] == 1
    text = format_grouped(groups)
    assert "2 unique part(s), 3 occurrence(s)" in text
    assert "2 x Rail" in text


def test_format_compact_is_one_line_per_occurrence_and_truncates():
    rows = flatten_occurrences(DEFINITION)
    text = format_compact(rows)
    assert len(text.splitlines()) == 1 + len(rows)
    assert "Frame ASY / Rail | JFD | (100.00, 500.00, 0.00) | x->-X z->+Z" in text
    assert "[hidden]" in text
    truncated = format_compact(rows, max_rows=1)
    assert "2 more" in truncated


def test_rotation_summary_identity_and_general():
    assert rotation_summary(I) == "I"
    c, s = 0.7071067811865476, 0.7071067811865476
    rz45 = [c, -s, 0, 0, s, c, 0, 0, 0, 0, 1.0, 0, 0, 0, 0, 1.0]
    out = rotation_summary(rz45)
    assert out.startswith("rot 45.0deg about (0.000, 0.000, 1.000)")


def test_unresolvable_path_is_skipped():
    d = {"rootAssembly": {"instances": [], "occurrences": [{"path": ["zz"], "transform": I}]}}
    assert flatten_occurrences(d) == []
