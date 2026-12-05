"""[bbl-patch] Tests for the local kernel (ir/kernel.py). Skipped without build123d."""

import json
import math

import pytest

from onshape_mcp.ir import check as geometry_check
from onshape_mcp.ir.kernel import evaluate
from onshape_mcp.ir.schema import FeatureList


def fl_of(*features, check=None):
    return FeatureList.model_validate({"features": list(features), "check": check})


def rect(sid, plane, x0, y0, x1, y1, **extra):
    pts = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    ents = [{"type": "line", "id": f"l{i}", "start": list(pts[i]), "end": list(pts[(i + 1) % 4])}
            for i in range(4)]
    return {"type": "sketch", "id": sid, "name": sid, "plane": plane, "entities": ents, **extra}


def circle(sid, plane, cx, cy, r):
    return {"type": "sketch", "id": sid, "name": sid, "plane": plane,
            "entities": [{"type": "circle", "id": "c", "center": [cx, cy], "radius": r}]}


def extrude(eid, sketch, depth, op="NEW", **kw):
    return {"type": "extrude", "id": eid, "name": eid, "sketch": sketch, "depth": depth,
            "operation": op, **kw}


# ---- expressions (no kernel needed) -----------------------------------------


class TestEvaluate:
    def test_units_and_vars(self):
        assert evaluate("10 mm", {}) == 10
        assert evaluate("1 in", {}) == pytest.approx(25.4)
        assert evaluate("#w / 2 + 1 cm", {"w": 30.0}) == pytest.approx(25.0)
        assert evaluate("2 ^ 3", {}) == 8
        assert evaluate(5, {}) == 5

    def test_angle(self):
        assert evaluate("1 rad", {}, angle=True) == pytest.approx(180 / math.pi)

    def test_errors(self):
        with pytest.raises(ValueError, match="unknown variable"):
            evaluate("#nope", {})
        with pytest.raises(ValueError, match="unknown unit"):
            evaluate("3 furlong", {})
        with pytest.raises(ValueError):
            evaluate("__import__('os')", {})


class TestCompareApproximate:
    def test_widened_for_approximate(self):
        exp = {"solids": 1, "volume_mm3": 1000.0}
        assert geometry_check.compare(exp, {"solids": 1, "volume_mm3": 1004.0})
        assert not geometry_check.compare(exp, {"solids": 1, "volume_mm3": 1004.0, "approximate": True})
        assert geometry_check.compare(exp, {"solids": 1, "volume_mm3": 1050.0, "approximate": True})


# ---- kernel ------------------------------------------------------------------

bd = pytest.importorskip("build123d")
from onshape_mcp.ir.kernel import simulate  # noqa: E402


class TestSimulate:
    def test_box_with_variable(self):
        r = simulate(fl_of(
            {"type": "variable", "id": "V", "name": "w", "variable": "w", "expression": "30 mm"},
            rect("S", {"datum": "Top"}, 0, 0, 30, 20),
            extrude("E", "S", "#w / 6"),
        ))
        assert r["complete"] and r["check"]["volume_mm3"] == pytest.approx(3000)
        assert r["check"]["bbox_mm"] == pytest.approx([0, 0, 0, 30, 20, 5])

    def test_front_and_right_planes_extrude_along_normal(self):
        front = simulate(fl_of(rect("S", {"datum": "Front"}, 0, 0, 10, 20), extrude("E", "S", "5 mm")))
        # Front: sketch x = +X, sketch y = +Z, normal -Y
        assert front["check"]["bbox_mm"] == pytest.approx([0, -5, 0, 10, 0, 20])
        right = simulate(fl_of(rect("S", {"datum": "Right"}, 0, 0, 10, 20), extrude("E", "S", "5 mm")))
        # Right: sketch x = +Y, sketch y = +Z, normal +X
        assert right["check"]["bbox_mm"] == pytest.approx([0, 0, 0, 5, 10, 20])

    def test_opposite_and_symmetric(self):
        opp = simulate(fl_of(rect("S", {"datum": "Top"}, 0, 0, 10, 10),
                             extrude("E", "S", "4 mm", opposite_direction=True)))
        assert opp["check"]["bbox_mm"][2] == pytest.approx(-4)
        sym = simulate(fl_of(rect("S", {"datum": "Top"}, 0, 0, 10, 10),
                             extrude("E", "S", "4 mm", end_type="SYMMETRIC")))
        assert sym["check"]["bbox_mm"][2::3] == pytest.approx([-2, 2])

    def test_nested_loops_fill_even_odd(self):
        s = rect("S", {"datum": "Top"}, -10, -10, 10, 10)
        s["entities"].append({"type": "circle", "id": "c", "center": [0, 0], "radius": 3})
        r = simulate(fl_of(s, extrude("E", "S", "1 mm")))
        assert r["check"]["volume_mm3"] == pytest.approx(400 - math.pi * 9, rel=1e-6)

    def test_remove_and_face_frame(self):
        r = simulate(fl_of(
            rect("S", {"datum": "Top"}, -20, -15, 20, 15), extrude("E", "S", "10 mm"),
            # sketch on the top face: origin is the world origin projected, x = +X
            circle("H", {"origin_mm": [0, 0, 10], "normal": [0, 0, 1], "x_dir": [1, 0, 0]}, 5, 0, 2),
            extrude("C", "H", "4 mm", op="REMOVE", opposite_direction=True),
        ))
        assert r["check"]["volume_mm3"] == pytest.approx(12000 - math.pi * 16, rel=1e-6)
        assert [s["expect"]["solids"] for s in r["features"]] == [0, 1, 1, 1]

    def test_fillet_is_approximate(self):
        r = simulate(fl_of(
            rect("S", {"datum": "Top"}, -20, -15, 20, 15), extrude("E", "S", "10 mm"),
            {"type": "native", "id": "F", "name": "F", "feature_type": "fillet", "params": [
                {"id": "entities", "type": "query", "queries": [
                    {"kind": "refs", "refs": [{"ids": ["x"], "kind": "edge", "point_mm": [0, 15, 10], "resolved": True}]}]},
                {"id": "radius", "type": "quantity", "expression": "3 mm"}]},
        ))
        assert r["check"]["volume_mm3"] == pytest.approx(12000 - (9 - math.pi * 9 / 4) * 40, rel=1e-6)
        assert r["check"]["approximate"] is True
        assert "approximate" not in r["features"][1]["expect"]

    def test_stale_dimension_stops(self):
        s = rect("S", {"datum": "Top"}, 0, 0, 30, 20)
        s["constraints"] = [{"type": "DISTANCE", "entities": ["l0.start", "l0.end"], "value": "#w",
                             "direction": "HORIZONTAL"},
                            {"type": "LENGTH", "entities": ["l1"], "value": "20 mm"}]
        var = {"type": "variable", "id": "V", "name": "w", "variable": "w", "expression": "30 mm"}
        assert simulate(fl_of(var, s, extrude("E", "S", "1 mm")))["complete"]
        var["expression"] = "40 mm"
        r = simulate(fl_of(var, s, extrude("E", "S", "1 mm")))
        assert r["stopped"]["id"] == "S" and "doesn't solve constraints" in r["stopped"]["reason"]

    def test_radius_dimension(self):
        c = circle("C", {"datum": "Top"}, 0, 0, 5)
        c["constraints"] = [{"type": "DIAMETER", "entities": ["c"], "value": "10 mm"}]
        assert simulate(fl_of(c, extrude("E", "C", "1 mm")))["complete"]
        c["constraints"][0]["value"] = "12 mm"
        assert not simulate(fl_of(c, extrude("E", "C", "1 mm")))["complete"]

    def test_stops_on_unsupported(self):
        r = simulate(fl_of(
            rect("S", {"datum": "Top"}, 0, 0, 10, 10), extrude("E", "S", "1 mm"),
            {"type": "native", "id": "N", "name": "Shell it", "feature_type": "shell", "params": []},
        ))
        assert not r["complete"] and r["check"] is None
        assert r["stopped"]["name"] == "Shell it" and len(r["features"]) == 2

    def test_export_step(self, tmp_path):
        out = tmp_path / "part.step"
        r = simulate(fl_of(rect("S", {"datum": "Top"}, 0, 0, 10, 10), extrude("E", "S", "1 mm")),
                     export_path=str(out))
        assert r["exported"] == str(out) and out.stat().st_size > 0


class TestSimulateTool:
    @pytest.mark.asyncio
    async def test_write_check(self, tmp_path):
        from onshape_mcp.server import call_tool

        path = tmp_path / "fl.json"
        path.write_text(fl_of(rect("S", {"datum": "Top"}, 0, 0, 10, 10),
                              extrude("E", "S", "2 mm")).model_dump_json())
        res = await call_tool("simulate_feature_list", {"inputPath": str(path), "writeCheck": True})
        payload = json.loads(res[0].text)
        assert payload["ok"] and payload["check_written"] is True
        assert json.loads(path.read_text())["check"]["volume_mm3"] == pytest.approx(200)

    @pytest.mark.asyncio
    async def test_reports_match_with_list_check(self):
        from onshape_mcp.server import call_tool

        fl = fl_of(rect("S", {"datum": "Top"}, 0, 0, 10, 10), extrude("E", "S", "2 mm"),
                   check={"solids": 1, "volume_mm3": 200.0, "bbox_mm": [0, 0, 0, 10, 10, 2]})
        res = await call_tool("simulate_feature_list", {"featureList": fl.model_dump(mode="json")})
        assert json.loads(res[0].text)["matches_list_check"] is True
