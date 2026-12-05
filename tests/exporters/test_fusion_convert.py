"""[bbl-patch] Tests for the Fusion 360 exporter's pure helpers (no Fusion needed)."""

import math
import os
import sys

import pytest

from onshape_mcp.ir.compiler import plan
from onshape_mcp.ir.schema import FeatureList

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "exporters", "fusion360",
                                "FeatureListExport"))
import fl_convert as fc  # noqa: E402


def rect3d(p0, u, v, w, h):
    """Four model-space lines of a w x h rectangle at p0 spanned by u, v."""
    pts = [p0, [p0[i] + w * u[i] for i in range(3)],
           [p0[i] + w * u[i] + h * v[i] for i in range(3)], [p0[i] + h * v[i] for i in range(3)]]
    return [{"type": "line", "start": pts[i], "end": pts[(i + 1) % 4]} for i in range(4)]


class TestExpressions:
    def test_user_params_get_hash(self):
        assert fc.convert_expression("width / 2", 15, ["width"]) == "#width / 2"

    def test_model_param_falls_back_to_value(self):
        assert fc.convert_expression("d3 * 2", 12.5, ["width"]) == "12.5 mm"

    def test_bare_number_gets_default_unit(self):
        assert fc.convert_expression("10", 254, [], "in") == "10 in"
        assert fc.convert_expression("30", 30, [], angle=True) == "30 deg"

    def test_units_and_functions_kept(self):
        assert fc.convert_expression("sqrt(width) * 1 mm", 5, ["width"]) == "sqrt(#width) * 1 mm"

    def test_negate(self):
        assert fc.negate_expression("-5 mm") == ("5 mm", True)
        assert fc.negate_expression("#d") == ("#d", False)


class TestPlanes:
    def test_datums(self):
        assert fc.datum_of((0, 0, 0), (0, 0, 1)) == ("Top", False)
        assert fc.datum_of((0, 0, 0), (0, 1, 0)) == ("Front", True)  # Fusion XZ normal +Y
        assert fc.datum_of((0, 0, 0), (1, 0, 0)) == ("Right", False)
        assert fc.datum_of((0, 0, 5), (0, 0, 1)) is None
        assert fc.datum_of((0, 0, 0), (0, 0.6, 0.8)) is None

    def test_front_coordinates(self):
        plane, frame, flipped = fc.sketch_plane((0, 0, 0), (0, 1, 0), (1, 0, 0))
        assert plane == {"datum": "Front"} and flipped
        assert frame.to2d((10, 0, 20)) == [10, 20]  # Front: x = X, y = Z

    def test_offset_plane_frame(self):
        plane, frame, flipped = fc.sketch_plane((3, 4, 7), (0, 0, 1), (1, 0, 0))
        assert plane["origin_mm"] == [0, 0, 7] and plane["normal"] == [0, 0, 1] and not flipped
        assert frame.to2d((5, 6, 7)) == [5, 6]

    def test_cplane_offset_sign_from_geometry(self):
        f = fc.cplane_feature("p1", "Below", (0, 0, -5), {"datum": "Top"})
        params = {p["id"]: p for p in f["params"]}
        assert params["offset"]["expression"] == "5 mm" and params["oppositeDirection"]["value"] is True
        f = fc.cplane_feature("p2", "Off face", (0, 0, 12), {"point_mm": [1, 1, 10], "normal": [0, 0, 1]})
        params = {p["id"]: p for p in f["params"]}
        assert params["offset"]["expression"] == "2 mm"
        assert params["entities"]["queries"][0]["refs"][0]["point_mm"] == [1, 1, 10]


class TestSketches:
    def test_arc_runs_ccw_in_frame(self):
        frame = fc.Frame((0, 0, 0), (1, 0, 0), (0, 0, 1))
        arc = {"type": "arc", "center": [0, 0, 0], "radius": 5, "start": [5, 0, 0], "end": [0, 5, 0],
               "normal": (0, 0, 1)}
        ents, _ = fc.sketch_entities([arc], frame)
        assert (ents[0]["start_angle"], ents[0]["end_angle"]) == (0, 90)
        ents, _ = fc.sketch_entities([{**arc, "normal": (0, 0, -1)}], frame)
        assert (ents[0]["start_angle"], ents[0]["end_angle"]) == (90, 0)

    def test_chain_gets_coincidences(self):
        frame = fc.Frame((0, 0, 0), (1, 0, 0), (0, 0, 1))
        ents, _ = fc.sketch_entities(rect3d([0, 0, 0], (1, 0, 0), (0, 1, 0), 10, 5), frame)
        cons = fc.coincidences(ents)
        assert len(cons) == 4 and all(c["type"] == "COINCIDENT" for c in cons)

    def test_unknown_curve_blocks(self):
        f, _ = fc.sketch_feature("s1", "S", [{"type": "ellipse/conic"}], origin_mm=(0, 0, 0),
                                 normal=(0, 0, 1), x_dir=(1, 0, 0))
        assert f["type"] == "unsupported" and "ellipse" in f["reason"]

    def test_rational_spline_blocks(self):
        frame = fc.Frame((0, 0, 0), (1, 0, 0), (0, 0, 1))
        _, problems = fc.sketch_entities([{"type": "spline", "rational": True}], frame)
        assert problems


class TestFeatures:
    def test_extrude_direction(self):
        e = fc.extrude_feature("x", "E", "s", operation="CutFeatureOperation", depth_expr="-3 mm")
        assert e["operation"] == "REMOVE" and e["depth"] == "3 mm" and e["opposite_direction"] is True
        e = fc.extrude_feature("x", "E", "s", operation="JoinFeatureOperation", depth_expr="3 mm",
                               negative=True, flipped=True)
        assert e["opposite_direction"] is False
        e = fc.extrude_feature("x", "E", "s", operation="NewComponentFeatureOperation", depth_expr="3 mm")
        assert e["type"] == "unsupported"

    def test_check_from(self):
        c = fc.check_from([{"volume_mm3": 10, "min_mm": [0, 0, 0], "max_mm": [1, 2, 3]},
                           {"volume_mm3": 5, "min_mm": [-1, 0, 0], "max_mm": [0, 1, 1]}])
        assert c == {"solids": 2, "volume_mm3": 15, "bbox_mm": [-1, 0, 0, 1, 2, 3]}


def fusion_like_part():
    """A plate on Fusion's XZ plane (normal +Y), a hole cut from a sketch on
    its far face, a fillet, all as the Fusion script would hand them over."""
    feats, flipped = [], {}
    feats.append(fc.variable_feature("v1", "thick", "5 mm"))
    s1, fl1 = fc.sketch_feature("s1", "Plate", rect3d([0, 0, 0], (1, 0, 0), (0, 0, 1), 40, 30),
                                origin_mm=(0, 0, 0), normal=(0, 1, 0), x_dir=(1, 0, 0))
    feats.append(s1)
    feats.append(fc.extrude_feature("x1", "Plate", "s1", operation="NewBodyFeatureOperation",
                                    depth_expr="#thick", flipped=fl1))
    # far face y = 5, sketch normal +Y (outward), cut back into the plate
    face = {"ids": [], "kind": "face", "point_mm": [20, 5, 15], "normal": [0, 1, 0], "resolved": True}
    s2, fl2 = fc.sketch_feature("s2", "Hole", [{"type": "circle", "center": [20, 5, 15], "radius": 4}],
                                origin_mm=(0, 5, 0), normal=(0, 1, 0), x_dir=(1, 0, 0), face=face)
    feats.append(s2)
    feats.append(fc.extrude_feature("x2", "Hole", "s2", operation="CutFeatureOperation",
                                    depth_expr="-5 mm", flipped=fl2))
    feats.append(fc.edge_feature("f1", "Round", "fillet", [[20, 5, 30]], "2 mm"))
    return fc.feature_list(feats, source={"app": "fusion360"}, warnings=[], check=None)


class TestEndToEnd:
    def test_validates_and_plans(self):
        fl = FeatureList.model_validate(fusion_like_part())
        p = plan(fl)
        assert p["ok"], p["blocked"]
        # the face sketch and the fillet each need one matching request
        assert p["requests"] == 6 + 2

    def test_simulates_to_expected_geometry(self):
        pytest.importorskip("build123d")
        from onshape_mcp.ir.kernel import simulate

        r = simulate(FeatureList.model_validate(fusion_like_part()))
        assert r["complete"], r["stopped"]
        vols = [s["expect"].get("volume_mm3") for s in r["features"]]
        assert vols[2] == pytest.approx(40 * 30 * 5)
        assert r["features"][2]["expect"]["bbox_mm"] == pytest.approx([0, 0, 0, 40, 5, 30])
        assert vols[4] == pytest.approx(6000 - math.pi * 16 * 5)
        assert vols[5] == pytest.approx(vols[4] - (4 - math.pi) * 40, rel=1e-6)
