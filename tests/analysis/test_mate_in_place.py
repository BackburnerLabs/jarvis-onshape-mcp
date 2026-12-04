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
