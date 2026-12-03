"""Tests for instance-array placement math. [bbl-patch]"""

import pytest

from onshape_mcp.analysis.instance_array import (
    linear_placements,
    placement_matrix,
    resolve_placements,
)


def test_translation_only_matrix_is_meters():
    m = placement_matrix({"x": 100, "y": "1 in", "z": 0})
    assert m[0] == 1 and m[5] == 1 and m[10] == 1
    assert m[3] == pytest.approx(0.1)
    assert m[7] == pytest.approx(0.0254)
    assert m[15] == 1.0


def test_rotation_about_z_180():
    m = placement_matrix({"axis": "Z", "angleDeg": 180})
    assert m[0] == pytest.approx(-1) and m[5] == pytest.approx(-1) and m[10] == 1
    assert m[1] == 0.0 and m[4] == 0.0


def test_rotation_about_x_90_maps_y_to_z():
    m = placement_matrix({"axis": "X", "angleDeg": 90})
    # column 1 (image of +Y) should be +Z
    assert (m[1], m[5], m[9]) == pytest.approx((0, 0, 1))


def test_bad_axis_rejected():
    with pytest.raises(ValueError):
        placement_matrix({"axis": "Q", "angleDeg": 5})


def test_linear_placements_stack():
    ps = linear_placements(3, [0, 0, 338], [0, 0, 19.05])
    assert [p["z"] for p in ps] == pytest.approx([338, 357.05, 376.1])
    assert ps[0]["x"] == 0


def test_resolve_prefers_explicit_placements():
    explicit = [{"x": 1}, {"x": 2}]
    assert resolve_placements({"placements": explicit, "count": 5}) == explicit
    ps = resolve_placements({"count": 2, "start": [0, 0, 0], "step": [10, 0, 0], "axis": "Z", "angleDeg": 90})
    assert ps[1]["x"] == pytest.approx(10) and ps[1]["angleDeg"] == 90
    with pytest.raises(ValueError):
        resolve_placements({})
