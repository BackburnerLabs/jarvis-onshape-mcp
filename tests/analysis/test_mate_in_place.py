"""Tests for mating instances in place. [bbl-patch]"""

import pytest

from onshape_mcp.analysis.mate_in_place import (
    connector_offset,
    connector_payload,
    mate_payload,
    single_axis_rotation,
    world_transforms,
)

I3 = [[1, 0, 0], [0, 1, 0], [0, 0, 1]]
RZ180 = [[-1, 0, 0], [0, -1, 0], [0, 0, 1]]


def test_world_transforms_reads_top_level_only():
    d = {"rootAssembly": {"occurrences": [
        {"path": ["a"], "transform": [1, 0, 0, 0.1, 0, 1, 0, -0.2521, 0, 0, 1, 0, 0, 0, 0, 1]},
        {"path": ["a", "b"], "transform": [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]},
    ]}}
    f = world_transforms(d)
    assert list(f) == ["a"]
    assert f["a"][1] == pytest.approx([100, -252.1, 0])


def test_translated_instance_shifts_back_to_world_origin():
    local, rot = connector_offset(I3, [0, -252.1, 0], [0, 0, 0])
    assert local == pytest.approx([0, 252.1, 0]) and rot is None


def test_rotated_instance_matches_live_probe():
    # The 1530 at (4.76, 0, 0) rotated 180 about Z needed +4.76 mm then 180 deg (verified live).
    local, rot = connector_offset(RZ180, [4.76, 0, 0], [0, 0, 0])
    assert local == pytest.approx([4.76, 0, 0])
    assert rot[0] == "ABOUT_Z" and abs(rot[1]) == pytest.approx(180)


def test_datum_offset_moves_along_axis():
    local, _ = connector_offset(I3, [0, 0, 0], [0, 0, 0], "Z", -22)
    assert local == pytest.approx([0, 0, -22])
    local, rot = connector_offset(I3, [0, 0, 0], [0, 0, 0], "X", 5)
    assert local == pytest.approx([5, 0, 0]) and rot[0] == "ABOUT_Y"


def test_compound_rotation_rejected():
    m = [[0, 0, 1], [1, 0, 0], [0, 1, 0]]  # 120 deg about (1,1,1)
    with pytest.raises(ValueError):
        single_axis_rotation(m)


def test_connector_payload_shape():
    f = connector_payload("i1", "MC", [0, 0, 0], None)["feature"]
    assert f["btType"] == "BTMMateConnector-66"
    assert [p["parameterId"] for p in f["parameters"]] == ["originType", "originQuery"]
    q = f["parameters"][1]["queries"][0]
    assert q["inferenceType"] == "PART_ORIGIN" and q["path"] == ["i1"]
    f = connector_payload("i1", "MC", [1, 2, 3], ("ABOUT_Z", 180.0))["feature"]
    ids = [p["parameterId"] for p in f["parameters"]]
    assert "transform" in ids and "rotationType" in ids and "translationZ" in ids


def test_mate_payload_limits():
    f = mate_payload("Lift", "SLIDER", "mc1", "mc2", [-10, 780])["feature"]
    by = {p["parameterId"]: p for p in f["parameters"]}
    assert by["limitZMax"]["btType"] == "BTMParameterNullableQuantity-807"
    assert by["limitZMax"]["expression"] == "780 mm"
    f = mate_payload("Hinge", "REVOLUTE", "a", "b", [0, 90])["feature"]
    assert any(p["parameterId"] == "limitAxialZMin" for p in f["parameters"])
    with pytest.raises(ValueError):
        mate_payload("x", "FASTENED", "a", "b", [0, 1])


# [bbl-patch] nested occurrences and compound rotations
import math as _math

from onshape_mcp.analysis.mate_in_place import (  # noqa: E402
    choose_frame,
    occurrence_transforms,
    resolve_occurrence,
    _mm,
    _t,
)


def _r(axis, deg):
    c, s = round(_math.cos(_math.radians(deg)), 12), round(_math.sin(_math.radians(deg)), 12)
    return {"X": [[1, 0, 0], [0, c, -s], [0, s, c]],
            "Y": [[c, 0, s], [0, 1, 0], [-s, 0, c]],
            "Z": [[c, -s, 0], [s, c, 0], [0, 0, 1]]}[axis]


def _flat(rot, t_m=(0, 0, 0)):
    return [rot[0][0], rot[0][1], rot[0][2], t_m[0], rot[1][0], rot[1][1], rot[1][2], t_m[1],
            rot[2][0], rot[2][1], rot[2][2], t_m[2], 0, 0, 0, 1]


def _nested_definition():
    return {
        "rootAssembly": {
            "instances": [{"id": "sub", "type": "Assembly"}, {"id": "p", "type": "Part"}],
            "occurrences": [
                {"path": ["sub"], "transform": _flat(I3, (0, -0.2, 0))},
                {"path": ["sub", "inner"], "transform": _flat(I3, (0.01, -0.2, 0))},
                {"path": ["sub", "deep"], "transform": _flat(I3)},
                {"path": ["sub", "deep", "leaf"], "transform": _flat(I3)},
                {"path": ["p"], "transform": _flat(I3)},
            ],
        },
        "subAssemblies": [
            {"instances": [{"id": "inner", "type": "Part"}, {"id": "deep", "type": "Assembly"}]},
            {"instances": [{"id": "leaf", "type": "Part"}]},
        ],
    }


def test_occurrence_transforms_keeps_nested_paths():
    f = occurrence_transforms(_nested_definition())
    assert f[("sub", "inner")][1] == pytest.approx([10, -200, 0])


def test_resolve_part_and_subassembly():
    d = _nested_definition()
    assert resolve_occurrence(d, "p") == ("p",)
    # a subassembly id resolves to its shallowest part
    assert resolve_occurrence(d, "sub") == ("sub", "inner")
    assert resolve_occurrence(d, ["sub", "deep"]) == ("sub", "deep", "leaf")
    with pytest.raises(ValueError):
        resolve_occurrence(d, "missing")


def _check(rots, w):
    for r in rots:
        single_axis_rotation(_mm(_t(r), w))  # raises if compound


def test_choose_frame_keeps_world_frame_when_possible():
    w, flipped = choose_frame([I3, _r("Z", 63)], "Z")
    assert w == I3 and not flipped


def test_choose_frame_fastens_compound_body():
    body = _mm(_r("Z", 90), _r("X", 90))  # x->Y, z->X
    w, _ = choose_frame([body, I3], "Z", any_axis=True)
    _check([body, I3], w)


def test_choose_frame_revolute_about_x_with_compound_levers():
    body = _mm(_r("Z", 90), _r("X", 90))
    lever_a = _r("Z", 90)
    lever_b = _mm(_r("Z", 90), _r("X", 180))
    for lever in (lever_a, lever_b):
        w, flipped = choose_frame([lever, body], "X")
        _check([lever, body], w)
        assert abs(abs(w[0][2]) - 1) < 1e-9  # Z along world X
        assert flipped == (w[0][2] < 0)


def test_compound_offset_uses_frame():
    body = _mm(_r("Z", 90), _r("X", 90))
    w, _ = choose_frame([body, I3], "Z", any_axis=True)
    local, rot = connector_offset(body, [0, -61.55, 0], [0, -56.05, 13], frame=w)
    # Rᵀ(P - t) for the body frame
    assert local == pytest.approx([5.5, 13, 0])
    assert rot is not None


def test_connector_payload_takes_path():
    f = connector_payload(["sub", "inner"], "MC", [0, 0, 0], None)["feature"]
    assert f["parameters"][1]["queries"][0]["path"] == ["sub", "inner"]
