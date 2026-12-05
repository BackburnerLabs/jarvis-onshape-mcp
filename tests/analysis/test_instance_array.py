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


@pytest.mark.parametrize("rx,ry,rz", [(90, 0, 180), (0, -90, 90), (30, 45, -60), (0, 0, 90)])
def test_compound_rotation_matches_transform_instance(rx, ry, rz):
    # [bbl-patch] rotateX/Y/Z in a placement compose like transform_instance (Rz*Ry*Rx)
    from onshape_mcp.builders.mate import build_transform_matrix

    m = placement_matrix({"x": 12, "y": -3, "z": 7, "rotateX": rx, "rotateY": ry, "rotateZ": rz})
    assert m == pytest.approx(build_transform_matrix(tx=12, ty=-3, tz=7, rx=rx, ry=ry, rz=rz), abs=1e-12)


def test_compound_quarter_turns_are_exact():
    # Exact 0/+-1 entries let add_assembly_instances group equal placements into one move.
    m = placement_matrix({"rotateY": -90, "rotateZ": 90})
    rows = [m[0:3], m[4:7], m[8:11]]
    assert rows == [[0, -1, 0], [0, 0, -1], [1, 0, 0]]


def test_compound_and_single_axis_rotation_rejected_together():
    with pytest.raises(ValueError):
        placement_matrix({"axis": "Z", "angleDeg": 90, "rotateX": 90})


def test_count_mode_passes_compound_rotation():
    ps = resolve_placements({"count": 2, "step": [5, 0, 0], "rotateX": 90, "rotateZ": 180})
    assert ps[1]["rotateX"] == 90 and ps[1]["rotateZ"] == 180 and "rotateY" not in ps[1]
    assert placement_matrix(ps[0])[0:3] == [-1, 0, 0]


def test_resolve_prefers_explicit_placements():
    explicit = [{"x": 1}, {"x": 2}]
    assert resolve_placements({"placements": explicit, "count": 5}) == explicit
    ps = resolve_placements({"count": 2, "start": [0, 0, 0], "step": [10, 0, 0], "axis": "Z", "angleDeg": 90})
    assert ps[1]["x"] == pytest.approx(10) and ps[1]["angleDeg"] == 90
    with pytest.raises(ValueError):
        resolve_placements({})
