"""Unit tests for the native Hole builder. [bbl-patch]"""

import pytest

from onshape_mcp.builders.hole import build_hole, resolve_standard
from onshape_mcp.builders.native_feature import build_param


def _params(payload):
    return {p["parameterId"]: p for p in payload["feature"]["parameters"]}


def test_lookup_param_type():
    p = build_param({"id": "standardTappedOrClearance", "type": "lookup",
                     "value": {"standard": "ISO", "type": "Tapped"}})
    assert p["btType"] == "BTMParameterLookupTablePath-1419"
    assert p["value"] == {"standard": "ISO", "type": "Tapped"}


def test_iso_tapped_m16_coarse():
    r = resolve_standard("ISO", "Tapped", "M16")
    assert r["lookup"] == {"standard": "ISO", "type": "Tapped", "size": "M16",
                           "pitch": "2.00 mm", "engagement": "75%"}
    assert r["holeDiameter"] == 14.0
    assert r["majorDiameter"] == 16.0
    assert r["tapped"] is True


def test_iso_tapped_fine_pitch():
    r = resolve_standard("ISO", "Tapped", "M10", pitch="1.25 mm")
    assert r["lookup"]["pitch"] == "1.25 mm"
    assert r["holeDiameter"] == pytest.approx(8.75)


def test_iso_tapped_50_percent_needs_diameter():
    with pytest.raises(ValueError):
        resolve_standard("ISO", "Tapped", "M8", engagement="50%")
    r = resolve_standard("ISO", "Tapped", "M8", engagement="50%", diameter=7)
    assert r["holeDiameter"] == 7


def test_iso_clearance_fits():
    assert resolve_standard("ISO", "Clearance", "M16", fit="Close")["holeDiameter"] == 17
    assert resolve_standard("ISO", "Clearance", "M16")["holeDiameter"] == 17.5
    assert resolve_standard("ISO", "Clearance", "M16", fit="Loose")["holeDiameter"] == 18.5
    assert resolve_standard("ISO", "Clearance", "M20")["lookup"]["fit"] == "Normal"


def test_custom_and_ansi_need_diameter():
    with pytest.raises(ValueError):
        resolve_standard("Custom", "Clearance", None)
    with pytest.raises(ValueError):
        resolve_standard("ANSI", "Tapped", "1/4", pitch="20 tpi")
    r = resolve_standard("ANSI", "Tapped", "1/4", pitch="20 tpi", diameter="0.201 in")
    assert r["lookup"]["pitch"] == "20 tpi"
    assert r["holeDiameter"] == pytest.approx(5.1054)
    assert r["majorDiameter"] == pytest.approx(6.35)


def test_ansi_numbered_size_major():
    r = resolve_standard("ANSI", "Tapped", "#10", pitch="24 tpi", diameter="0.1495 in")
    assert r["majorDiameter"] == pytest.approx(4.826)
    assert r["holeDiameter"] == pytest.approx(3.7973)


def test_build_tapped_through_hole_payload():
    out = build_hole(location_sketch_ids=["Fsk"], scope_part_ids=["JQD"],
                     standard="ISO", hole_type="Tapped", size="M16")
    payload = out["payload"]
    assert payload["feature"]["featureType"] == "hole"
    p = _params(payload)
    for pid in ("holeDiameter", "holeDiameterV2", "holeDiameterV3",
                "tapDrillDiameter", "tapDrillDiameterV2", "tapDrillDiameterV3"):
        assert p[pid]["expression"] == "14 mm"
    assert p["majorDiameter"]["expression"] == "16 mm"
    assert p["isTappedThrough"]["value"] is True
    assert p["endStyleV2"]["value"] == "THROUGH"
    assert p["holeVersion"]["value"] == "V3"
    assert p["threadStandard"]["value"] == "ISO"
    loc = p["locations"]["queries"][0]
    assert loc["btType"] == "BTMIndividualCreatedByQuery-137"
    assert loc["entityType"] == "VERTEX" and loc["bodyType"] == "POINT"
    assert p["scope"]["queries"][0]["deterministicIds"] == ["JQD"]


def test_build_blind_cbore_custom():
    out = build_hole(location_vertex_ids=["V1"], scope_part_ids=["P"], diameter=9,
                     style="C_BORE", cbore_diameter=15, cbore_depth=9,
                     end_style="BLIND", depth=20)
    p = _params(out["payload"])
    assert p["cBoreDiameterV3"]["expression"] == "15 mm"
    assert p["cBoreDepth"]["expression"] == "9 mm"
    assert p["holeDepthV3"]["expression"] == "20 mm"
    assert p["standardTappedOrClearance"]["value"] == {"standard": "Custom"}
    assert "isTappedThrough" not in p


@pytest.mark.parametrize("kwargs", [
    dict(end_style="BLIND"),                     # no depth
    dict(style="C_BORE"),                        # no cbore sizes
    dict(style="C_SINK"),                        # no csink diameter
    dict(location_sketch_ids=None),              # no locations
    dict(scope_part_ids=[]),                     # nothing to cut
    dict(standard="ISO", hole_type="Tapped", size="M6", end_style="BLIND", depth=12),  # no tappedDepth
])
def test_build_rejects_incomplete(kwargs):
    base = dict(location_sketch_ids=["S"], scope_part_ids=["P"], diameter=6)
    base.update(kwargs)
    with pytest.raises(ValueError):
        build_hole(**base)
