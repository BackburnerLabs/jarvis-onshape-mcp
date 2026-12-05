"""[bbl-patch] Tests for the Onshape -> feature-list reader (synthetic fixtures)."""

import json
from unittest.mock import AsyncMock, Mock, patch

import pytest

from onshape_mcp.ir.onshape_reader import read_features, resolve_refs
from onshape_mcp.ir.schema import FeatureList

# ---- fixture builders (shapes follow Onshape's /features response) ----------


def q(ids, **extra):
    return {"btType": "BTMIndividualQuery-138", "deterministicIds": ids, **extra}


def qlist(pid, queries):
    return {"btType": "BTMParameterQueryList-148", "parameterId": pid, "queries": queries}


def s(pid, value):
    return {"btType": "BTMParameterString-149", "parameterId": pid, "value": value}


def b(pid, value):
    return {"btType": "BTMParameterBoolean-144", "parameterId": pid, "value": value}


def en(pid, value, enum="X"):
    return {"btType": "BTMParameterEnum-145", "parameterId": pid, "value": value, "enumName": enum}


def qty(pid, expr):
    return {"btType": "BTMParameterQuantity-147", "parameterId": pid, "expression": expr, "value": 0.0}


def line(eid, x0, y0, x1, y1, construction=False):
    import math
    L = math.hypot(x1 - x0, y1 - y0)
    return {
        "btType": "BTMSketchCurveSegment-155", "entityId": eid,
        "startPointId": f"{eid}.start", "endPointId": f"{eid}.end",
        "startParam": 0.0, "endParam": L, "isConstruction": construction,
        "geometry": {"btType": "BTCurveGeometryLine-117", "pntX": x0, "pntY": y0,
                     "dirX": (x1 - x0) / L, "dirY": (y1 - y0) / L},
    }


def circle(eid, cx, cy, r):
    return {
        "btType": "BTMSketchCurve-4", "entityId": eid, "centerId": f"{eid}.center",
        "geometry": {"btType": "BTCurveGeometryCircle-115", "xCenter": cx, "yCenter": cy,
                     "radius": r, "xDir": 1.0, "yDir": 0.0, "clockwise": False},
    }


def arc(eid, cx, cy, r, a0, a1, clockwise=False):
    return {
        "btType": "BTMSketchCurveSegment-155", "entityId": eid,
        "startPointId": f"{eid}.start", "endPointId": f"{eid}.end", "centerId": f"{eid}.center",
        "startParam": a0, "endParam": a1,
        "geometry": {"btType": "BTCurveGeometryCircle-115", "xCenter": cx, "yCenter": cy,
                     "radius": r, "xDir": 1.0, "yDir": 0.0, "clockwise": clockwise},
    }


def con(ctype, cid, *params):
    return {"btType": "BTMSketchConstraint-2", "constraintType": ctype, "entityId": cid,
            "parameters": list(params)}


def sketch(fid, plane_id, entities, constraints=(), name="Sketch 1"):
    return {
        "btType": "BTMSketch-151", "featureType": "newSketch", "featureId": fid, "name": name,
        "parameters": [qlist("sketchPlane", [q([plane_id])])],
        "entities": list(entities), "constraints": list(constraints),
    }


def extrude(fid, sketch_id, *params, name="Extrude 1"):
    return {
        "btType": "BTMFeature-134", "featureType": "extrude", "featureId": fid, "name": name,
        "parameters": [
            qlist("entities", [{"btType": "BTMIndividualSketchRegionQuery-140",
                                "featureId": sketch_id, "deterministicIds": []}]),
            *params,
        ],
    }


def doc(*features, states=None):
    return {"features": list(features), "featureStates": states or {}}


# ---- sketches ---------------------------------------------------------------


class TestSketches:
    def test_datum_sketch_lines_and_constraints(self):
        fl = read_features(doc(sketch("S1", "JDC", [
            line("a", -0.01, 0, 0.01, 0), line("b", 0.01, 0, 0.01, 0.02, construction=True),
        ], [
            con("COINCIDENT", "c1", s("localFirst", "a.end"), s("localSecond", "b.start")),
            con("DISTANCE", "c2", s("localFirst", "a"), s("localSecond", "b.end"),
                qty("length", "#width"), en("direction", "VERTICAL")),
        ])))
        sk = fl.features[0]
        assert sk.type == "sketch" and sk.plane.datum == "Top"
        a, bb = sk.entities
        assert (a.id, a.start, a.end) == ("a", [-10.0, 0.0], [10.0, 0.0])
        assert bb.construction is True and bb.end == [10.0, 20.0]
        c1, c2 = sk.constraints
        assert c1.entities == ["a.end", "b.start"] and c1.id == "c1"
        assert (c2.value, c2.direction) == ("#width", "VERTICAL")
        assert fl.warnings == []

    def test_face_sketch_keeps_face_ref(self):
        sk = read_features(doc(sketch("S1", "JHK", [circle("c", 0, 0, 0.005)]))).features[0]
        assert sk.plane.datum is None
        assert sk.plane.face.ids == ["JHK"] and sk.plane.face.resolved is False
        assert sk.entities[0].type == "circle" and sk.entities[0].radius == 5.0

    def test_arcs_ccw_and_clockwise(self):
        import math
        sk = read_features(doc(sketch("S1", "JCC", [
            arc("ccw", 0, 0, 0.01, 0.0, math.pi / 2),
            arc("cw", 0, 0, 0.01, 0.0, math.pi / 2, clockwise=True),
        ]))).features[0]
        ccw, cw = sk.entities
        assert (ccw.start_angle, ccw.end_angle, ccw.short_arc, ccw.reversed) == (0.0, 90.0, False, None)
        # clockwise 0 -> -90 deg is CCW from 270 to 0
        assert (cw.start_angle, cw.end_angle, cw.reversed) == (270.0, 0.0, True)

    def test_point_entity(self):
        sk = read_features(doc(sketch("S1", "JEC", [
            {"btType": "BTMSketchPoint-158", "entityId": "p", "x": 0.001, "y": -0.002},
        ]))).features[0]
        assert sk.plane.datum == "Right"
        assert sk.entities[0].at == [1.0, -2.0]

    def test_unknown_entity_makes_sketch_unsupported(self):
        f = read_features(doc(sketch("S1", "JDC", [
            line("a", 0, 0, 0.01, 0),
            {"btType": "BTMSketchCurve-4", "entityId": "e",
             "geometry": {"btType": "BTCurveGeometryEllipse-1189"}},
        ]))).features[0]
        assert f.type == "unsupported" and "e:" in f.reason

    def test_unsupported_constraint_dropped_with_warning(self):
        fl = read_features(doc(sketch("S1", "JDC", [line("a", 0, 0, 0.01, 0)], [
            con("SYMMETRIC", "sym", s("localFirst", "a")),
        ])))
        assert fl.features[0].constraints == []
        assert any("SYMMETRIC" in w for w in fl.warnings)

    def test_external_constraint_ref(self):
        sk = read_features(doc(sketch("S1", "JDC", [line("a", 0, 0, 0.01, 0)], [
            con("COINCIDENT", "o", s("localFirst", "a.start"), qlist("externalSecond", [q(["IB"])])),
        ]))).features[0]
        c = sk.constraints[0]
        assert c.entities == ["a.start"] and c.external[0].ids == ["IB"]

    def test_constraint_slots_kept_when_unusual(self):
        sk = read_features(doc(sketch("S1", "JDC", [line("a", 0, 0, 0.01, 0)], [
            con("COINCIDENT", "o", qlist("externalFirst", [q(["JQQ"])]), s("localSecond", "a.start")),
        ]))).features[0]
        assert sk.constraints[0].slots == ["localSecond", "externalFirst"]


# ---- extrude / variable / other ---------------------------------------------


class TestExtrude:
    def test_basic(self):
        e = read_features(doc(extrude("E1", "S1",
            en("operationType", "REMOVE"), qty("depth", "4 mm"), b("oppositeDirection", True),
        ))).features[0]
        assert (e.type, e.sketch, e.operation, e.depth, e.opposite_direction, e.end_type) == (
            "extrude", "S1", "REMOVE", "4 mm", True, "BLIND")
        assert e.boolean_scope is None

    def test_symmetric_and_ui_defaults(self):
        e = read_features(doc(extrude("E1", "S1",
            en("bodyType", "SOLID"), en("endBound", "BLIND"), qty("depth", "10 mm"),
            b("symmetric", True), b("hasDraft", False), b("hasSecondDirection", False),
        ))).features[0]
        assert e.type == "extrude" and e.end_type == "SYMMETRIC"

    @pytest.mark.parametrize("param,reason", [
        (en("endBound", "UP_TO_NEXT"), "endBound UP_TO_NEXT"),
        (en("bodyType", "THIN"), "bodyType THIN"),
        (b("hasDraft", True), "hasDraft"),
        (b("hasSecondDirection", True), "hasSecondDirection"),
    ])
    def test_other_options_become_native(self, param, reason):
        e = read_features(doc(extrude("E1", "S1", qty("depth", "1 mm"), param))).features[0]
        assert e.type == "native" and e.feature_type == "extrude"
        ids = {p.id for p in e.params}
        assert {"depth", param["parameterId"]} <= ids
        regions = next(p for p in e.params if p.id == "entities").queries[0]
        assert (regions.kind, regions.feature) == ("sketch_regions", "S1")

    def test_picked_regions_become_refs(self):
        f = extrude("E1", "S1", qty("depth", "1 mm"))
        f["parameters"][0] = qlist("entities", [q(["JAB", "JAC"])])
        e = read_features(doc(f)).features[0]
        assert e.type == "native"
        qq = next(p for p in e.params if p.id == "entities").queries[0]
        assert qq.kind == "refs" and [r.ids for r in qq.refs] == [["JAB"], ["JAC"]]

    def test_explicit_boolean_scope_is_native(self):
        e = read_features(doc(extrude("E1", "S1",
            en("operationType", "REMOVE"), qty("depth", "1 mm"),
            b("defaultScope", False), qlist("booleanScope", [q(["JHD"])]),
        ))).features[0]
        assert e.type == "native"
        scope = next(p for p in e.params if p.id == "booleanScope").queries[0]
        assert scope.refs[0].ids == ["JHD"] and scope.refs[0].default is False


class TestOtherFeatures:
    def test_variable(self):
        v = read_features(doc({
            "btType": "BTMFeature-134", "featureType": "assignVariable", "featureId": "V1",
            "name": "Variable 1",
            "parameters": [en("variableType", "LENGTH"), s("name", "width"),
                           qty("lengthValue", "25 mm"), s("description", "")],
        })).features[0]
        assert (v.type, v.variable, v.expression, v.variable_type) == ("variable", "width", "25 mm", "LENGTH")

    def test_other_feature_becomes_native(self):
        fl = read_features(doc({
            "btType": "BTMFeature-134", "featureType": "fillet", "featureId": "F1", "name": "Fillet 1",
            "parameters": [qty("radius", "2 mm"), qlist("entities", [q(["JAB"])]),
                           {"btType": "BTMParameterArray-2025", "parameterId": "arr", "items": [
                               {"btType": "BTMArrayParameterItem-1843", "parameters": [b("flag", True)]}]},
                           {"btType": "BTMParameterFeatureList-1749", "parameterId": "feats",
                            "featureIds": ["E1"]},
                           {"btType": "BTMParameterNullableQuantity-807", "parameterId": "lim",
                            "expression": "", "isNull": True},
                           {"btType": "BTMParameterLookupTablePath-1419", "parameterId": "std",
                            "value": {"standard": "ISO"}}],
        }))
        f = fl.features[0]
        assert f.type == "native" and f.feature_type == "fillet"
        by_id = {p.id: p for p in f.params}
        assert by_id["radius"].expression == "2 mm"
        assert by_id["entities"].queries[0].refs[0].ids == ["JAB"]
        assert by_id["arr"].items[0][0].value is True
        assert by_id["feats"].feature_ids == ["E1"]
        assert by_id["lim"].isNull is True and by_id["std"].value == {"standard": "ISO"}
        assert fl.warnings == []

    def test_unportable_param_is_unsupported(self):
        fl = read_features(doc({
            "btType": "BTMFeature-134", "featureType": "weird", "featureId": "F1", "name": "W",
            "parameters": [{"btType": "BTMParameterReference-2434", "parameterId": "ref"}],
        }))
        f = fl.features[0]
        assert f.type == "unsupported" and "BTMParameterReference" in f.reason
        assert any("can't be replayed" in w for w in fl.warnings)

    def test_query_string_only_query_is_unsupported(self):
        f = read_features(doc({
            "btType": "BTMFeature-134", "featureType": "fillet", "featureId": "F1", "name": "F",
            "parameters": [qlist("entities", [{"btType": "BTMIndividualQuery-138",
                                               "queryString": "query=qEverything()"}])],
        })).features[0]
        assert f.type == "unsupported"

    def test_default_ids_marked(self):
        sk = read_features(doc(sketch("S1", "JDC", [line("a", 0, 0, 0.01, 0)], [
            con("COINCIDENT", "o", s("localFirst", "a.start"), qlist("externalSecond", [q(["IB"])])),
        ]))).features[0]
        c = sk.constraints[0]
        assert c.external[0].default is True
        assert c.slots == ["localFirst", "externalSecond"]

    def test_error_status_warns(self):
        fl = read_features(doc(
            extrude("E1", "S1", qty("depth", "1 mm")),
            states={"E1": {"featureStatus": "ERROR"}},
        ))
        assert any("ERROR" in w for w in fl.warnings)

    def test_suppressed_flag(self):
        f = extrude("E1", "S1", qty("depth", "1 mm"))
        f["suppressed"] = True
        assert read_features(doc(f)).features[0].suppressed is True

    def test_json_round_trip(self):
        fl = read_features(doc(
            sketch("S1", "JDC", [line("a", 0, 0, 0.01, 0), circle("c", 0, 0, 0.002)]),
            extrude("E1", "S1", qty("depth", "1 mm")),
        ))
        again = FeatureList.model_validate(json.loads(fl.model_dump_json()))
        assert again == fl


# ---- geometry resolution ----------------------------------------------------


def _fs_num(x):
    return {"btType": "com.belmonttech.serialize.fsvalue.BTFSValueNumber", "value": x}


def _fs_arr(xs):
    return {"btType": "com.belmonttech.serialize.fsvalue.BTFSValueArray", "value": [_fs_num(x) for x in xs]}


def _fs_str(x):
    return {"btType": "com.belmonttech.serialize.fsvalue.BTFSValueString", "value": x}


def _fs_map(d):
    return {"btType": "com.belmonttech.serialize.fsvalue.BTFSValueMap", "value": [
        {"key": _fs_str(k), "value": v} for k, v in d.items()
    ]}


class TestResolveRefs:
    @pytest.mark.asyncio
    async def test_frames_then_refs_at_rollback(self):
        fl = read_features(doc(
            sketch("S1", "JHK", [circle("c", 0, 0, 0.005)]),
            sketch("S2", "JZZ", [line("a", 0, 0, 0.01, 0)], [
                con("COINCIDENT", "o", s("localFirst", "a.start"), qlist("externalSecond", [q(["JQA"])])),
                con("COINCIDENT", "p", s("localFirst", "a.end"), qlist("externalSecond", [q(["IB"])])),
            ]),
        ))
        fs = Mock()
        fs.evaluate = AsyncMock(side_effect=[
            {"result": _fs_map({
                "S1": _fs_map({"origin": _fs_arr([0, 0, 10]), "normal": _fs_arr([0, 0, 1]),
                               "x": _fs_arr([1, 0, 0])}),
                "S2": _fs_str("missing"),
            })},
            {"result": _fs_map({
                "JQA": _fs_map({"kind": _fs_str("edge"), "point": _fs_arr([1, 2, 3]),
                                "sketch": {"btType": "BTFSValueBoolean", "value": False}}),
            })},
        ])
        n = await resolve_refs(fl, fs, "d", "w", "e")
        assert n == 2
        assert fs.evaluate.await_count == 2
        first, second = fs.evaluate.await_args_list
        assert '["S1", "S2"]' in first.args[3]
        assert '["JQA"]' in second.args[3] and "IB" not in second.args[3]
        assert second.kwargs["rollback_bar_index"] == 1
        p1 = fl.features[0].plane
        assert (p1.origin_mm, p1.normal, p1.x_dir) == ([0.0, 0.0, 10.0], [0.0, 0.0, 1.0], [1.0, 0.0, 0.0])
        assert fl.features[1].plane.origin_mm is None
        ext = fl.features[1].constraints[0].external[0]
        assert (ext.kind, ext.point_mm, ext.resolved, ext.in_sketch) == ("edge", [1.0, 2.0, 3.0], True, False)
        assert any("S2" in w for w in fl.warnings)

    @pytest.mark.asyncio
    async def test_script_error_becomes_warning(self):
        fl = read_features(doc(sketch("S1", "JHK", [circle("c", 0, 0, 0.005)])))
        fs = Mock()
        fs.evaluate = AsyncMock(return_value={"result": None, "notices": [
            {"level": "ERROR", "message": "boom"}]})
        assert await resolve_refs(fl, fs, "d", "w", "e") == 0
        assert any("boom" in w for w in fl.warnings)

    @pytest.mark.asyncio
    async def test_no_refs_no_request(self):
        fl = read_features(doc(sketch("S1", "JDC", [circle("c", 0, 0, 0.005)])))
        fs = Mock()
        fs.evaluate = AsyncMock()
        assert await resolve_refs(fl, fs, "d", "w", "e") == 0
        fs.evaluate.assert_not_awaited()


# ---- tool -------------------------------------------------------------------


class TestExportTool:
    @pytest.mark.asyncio
    @patch("onshape_mcp.server.featurescript_manager")
    @patch("onshape_mcp.server.partstudio_manager")
    async def test_writes_file_and_returns_summary(self, mock_ps, mock_fs, tmp_path):
        from onshape_mcp.server import call_tool

        mock_ps.get_features = AsyncMock(return_value=doc(
            sketch("S1", "JDC", [circle("c", 0, 0, 0.005)]),
            extrude("E1", "S1", qty("depth", "1 mm")),
        ))
        mock_fs.evaluate = AsyncMock(return_value={"result": _fs_map({
            "solids": _fs_num(1), "volume": _fs_num(5.0),
            "min": _fs_arr([0, 0, 0]), "max": _fs_arr([1, 1, 5]),
        })})
        out = tmp_path / "fl.json"
        res = await call_tool("export_feature_list", {
            "documentId": "d", "workspaceId": "w", "elementId": "e", "outputPath": str(out),
        })
        payload = json.loads(res[0].text)
        assert payload["ok"] is True
        assert payload["summary"] == {"sketch": 1, "extrude": 1}
        assert "feature_list" not in payload
        written = FeatureList.model_validate(json.loads(out.read_text()))
        assert written.features[1].sketch == "S1"
        # datum sketch only: just the expected-result check is measured
        mock_fs.evaluate.assert_awaited_once()
        assert written.check == {"solids": 1, "volume_mm3": 5.0, "bbox_mm": [0.0, 0.0, 0.0, 1.0, 1.0, 5.0]}

    @pytest.mark.asyncio
    @patch("onshape_mcp.server.partstudio_manager")
    async def test_inline_without_resolution(self, mock_ps):
        from onshape_mcp.server import call_tool

        mock_ps.get_features = AsyncMock(return_value=doc(sketch("S1", "JHK", [circle("c", 0, 0, 0.005)])))
        res = await call_tool("export_feature_list", {
            "documentId": "d", "workspaceId": "w", "elementId": "e", "resolveGeometry": False,
        })
        payload = json.loads(res[0].text)
        assert payload["feature_list"]["features"][0]["plane"]["face"]["ids"] == ["JHK"]
        assert payload["refs_resolved"] == 0
