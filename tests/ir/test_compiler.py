"""[bbl-patch] Tests for the feature-list compiler (no Onshape requests)."""

import json
from unittest.mock import AsyncMock, Mock, patch

import pytest

from onshape_mcp.api.feature_apply import FeatureApplyResult
from onshape_mcp.builders.extrude import ExtrudeBuilder
from onshape_mcp.builders.sketch_constraints import validate_entity_refs
from onshape_mcp.ir import check as geometry_check
from onshape_mcp.ir.compiler import (
    CompileState,
    FeatureListCompiler,
    FrameMap,
    plan,
    transform_sketch,
)
from onshape_mcp.ir.schema import FeatureList, SketchConstraint, SketchEntity


def fl_of(*features, check=None):
    return FeatureList.model_validate({"features": list(features), "check": check})


SKETCH = {"type": "sketch", "id": "S1", "name": "Base", "plane": {"datum": "Top"},
          "entities": [{"type": "circle", "id": "c", "center": [0, 0], "radius": 5}]}
EXTRUDE = {"type": "extrude", "id": "E1", "name": "Body", "sketch": "S1", "depth": "10 mm"}
FILLET = {"type": "native", "id": "F1", "name": "Round", "feature_type": "fillet", "params": [
    {"id": "entities", "type": "query", "queries": [
        {"kind": "refs", "refs": [{"ids": ["JXY"], "kind": "edge", "point_mm": [5, 0, 10], "resolved": True}]}]},
    {"id": "radius", "type": "quantity", "expression": "1 mm"},
]}


def ok(fid, status="OK"):
    return FeatureApplyResult(ok=status == "OK", status=status, feature_id=fid,
                              feature_name="x", feature_type="x")


def fs_result(d):
    """Wrap a plain dict as a FeatureScript result the way Onshape returns it."""
    def wrap(v):
        if isinstance(v, dict):
            return {"btType": "BTFSValueMap", "value": [
                {"key": {"btType": "BTFSValueString", "value": k}, "value": wrap(x)} for k, x in v.items()]}
        if isinstance(v, list):
            return {"btType": "BTFSValueArray", "value": [wrap(x) for x in v]}
        return {"btType": "BTFSValueNumber" if not isinstance(v, str) else "BTFSValueString", "value": v}
    return {"result": wrap(d)}


# ---- plan -------------------------------------------------------------------


class TestPlan:
    def test_counts_requests(self):
        p = plan(fl_of(SKETCH, EXTRUDE, FILLET, check={"solids": 1}))
        assert p["ok"] is True
        assert [s["requests"] for s in p["steps"]] == [1, 1, 2]  # fillet needs a match
        assert p["requests"] == 5  # + final check

    def test_track_changes_costs_more(self):
        assert plan(fl_of(SKETCH), track_changes=True, verify=False)["requests"] == 3

    def test_blocks_unsupported_and_unmeasured(self):
        bad = json.loads(json.dumps(FILLET))
        bad["params"][0]["queries"][0]["refs"][0]["point_mm"] = None
        un = {"type": "unsupported", "id": "U1", "name": "Weird", "feature_type": "x", "reason": "nope"}
        p = plan(fl_of(SKETCH, bad, un))
        assert p["ok"] is False
        assert [b["id"] for b in p["blocked"]] == ["F1", "U1"]

    def test_face_sketch_without_frame_blocks(self):
        sk = dict(SKETCH, plane={"face": {"ids": ["JHK"]}})
        assert plan(fl_of(sk))["blocked"][0]["reasons"] == ["sketch plane frame was not measured"]

    def test_resume_skips_done(self):
        p = plan(fl_of(SKETCH, EXTRUDE), state=CompileState(done=["S1"]), verify=False)
        assert [s["id"] for s in p["steps"]] == ["E1"] and p["already_done"] == 1


# ---- frame transform --------------------------------------------------------


class TestFrames:
    def test_identity(self):
        fm = FrameMap.between(([0, 0, 10], [0, 0, 1], [1, 0, 0]), ([0, 0, 10], [0, 0, 1], [1, 0, 0]))
        assert fm.is_identity()

    def test_quarter_turn_swaps_horizontal_vertical(self):
        # target x = source y: a source point (1, 0) is target (0, -1)
        fm = FrameMap.between(([0, 0, 0], [0, 0, 1], [1, 0, 0]), ([0, 0, 0], [0, 0, 1], [0, 1, 0]))
        assert fm.point([1, 0]) == [0.0, -1.0]
        ents = [SketchEntity(type="line", id="a", start=[0, 0], end=[2, 0]),
                SketchEntity(type="arc", id="r", center=[0, 0], radius=1, start_angle=0, end_angle=90)]
        cons = [SketchConstraint(type="HORIZONTAL", entities=["a"]),
                SketchConstraint(type="DISTANCE", entities=["a.start", "a.end"], value="2 mm", direction="HORIZONTAL")]
        e2, c2, notes = transform_sketch(ents, cons, fm)
        assert e2[0].end == [0.0, -2.0]
        assert (e2[1].start_angle, e2[1].end_angle) == (270.0, 0.0)
        assert c2[0].type == "VERTICAL" and c2[1].direction == "VERTICAL"
        assert notes == []

    def test_odd_angle_drops_axis_constraints(self):
        import math
        x = [math.cos(0.3), math.sin(0.3), 0]
        fm = FrameMap.between(([0, 0, 0], [0, 0, 1], [1, 0, 0]), ([0, 0, 0], [0, 0, 1], x))
        _, c2, notes = transform_sketch(
            [SketchEntity(type="line", id="a", start=[0, 0], end=[1, 0])],
            [SketchConstraint(type="HORIZONTAL", entities=["a"]),
             SketchConstraint(type="COINCIDENT", entities=["a.start", "a.end"])], fm)
        assert [c.type for c in c2] == ["COINCIDENT"] and "HORIZONTAL" in notes[0]

    def test_translation(self):
        fm = FrameMap.between(([0, 0, 10], [0, 0, 1], [1, 0, 0]), ([5, 0, 10], [0, 0, 1], [1, 0, 0]))
        assert fm.point([5, 1]) == [0.0, 1.0] and not fm.is_identity()


# ---- apply ------------------------------------------------------------------


def compiler(fs=None, **kw):
    fs = fs or Mock()
    if not hasattr(fs, "evaluate") or not isinstance(fs.evaluate, AsyncMock):
        fs.evaluate = AsyncMock()
    return FeatureListCompiler(Mock(), fs, "d", "w", "e", **kw), fs


class TestApply:
    @pytest.mark.asyncio
    @patch("onshape_mcp.ir.compiler.apply_feature_and_check", new_callable=AsyncMock)
    async def test_builds_in_order_and_maps_ids(self, mock_apply, tmp_path):
        mock_apply.side_effect = [ok("T_S1"), ok("T_E1"), ok("T_F1")]
        fs = Mock()
        fs.evaluate = AsyncMock(side_effect=[
            fs_result({"plane": "none", "refs": {"0": "JNEW"}}),        # fillet match
            fs_result({"solids": 1, "volume": 785.398163, "min": [-5, -5, 0], "max": [5, 5, 10]}),
        ])
        state_path = tmp_path / "state.json"
        c, _ = compiler(fs, state_path=str(state_path))
        rep = await c.apply(fl_of(SKETCH, EXTRUDE, FILLET, check={
            "solids": 1, "volume_mm3": 785.398163, "bbox_mm": [-5, -5, 0, 5, 5, 10]}))
        assert rep["ok"] is True and rep["check"]["match"] is True
        assert rep["requests"] == 5
        payloads = [call.args[4] for call in mock_apply.await_args_list]
        sk_plane = next(p for p in payloads[0]["feature"]["parameters"] if p["parameterId"] == "sketchPlane")
        assert sk_plane["queries"][0]["deterministicIds"] == ["JDC"]
        ext_q = next(p for p in payloads[1]["feature"]["parameters"] if p["parameterId"] == "entities")
        assert ext_q["queries"][0]["featureId"] == "T_S1"  # mapped to the new sketch
        fil_q = next(p for p in payloads[2]["feature"]["parameters"] if p["parameterId"] == "entities")
        assert fil_q["queries"][0]["deterministicIds"] == ["JNEW"]
        saved = json.loads(state_path.read_text())
        assert saved["id_map"] == {"S1": "T_S1", "E1": "T_E1", "F1": "T_F1"}

    @pytest.mark.asyncio
    @patch("onshape_mcp.ir.compiler.apply_feature_and_check", new_callable=AsyncMock)
    async def test_stops_on_error(self, mock_apply):
        mock_apply.side_effect = [ok("T_S1"), ok("T_E1", status="ERROR")]
        c, _ = compiler()
        rep = await c.apply(fl_of(SKETCH, EXTRUDE, FILLET), verify=False)
        assert rep["ok"] is False and rep["stopped"] == "E1"
        assert rep["state"]["done"] == ["S1"]
        assert mock_apply.await_count == 2

    @pytest.mark.asyncio
    @patch("onshape_mcp.ir.compiler.apply_feature_and_check", new_callable=AsyncMock)
    async def test_unmatched_ref_stops_before_creating(self, mock_apply):
        mock_apply.side_effect = [ok("T_S1"), ok("T_E1")]
        fs = Mock()
        fs.evaluate = AsyncMock(return_value=fs_result({"plane": "none", "refs": {"0": "ambiguous: 2 matches"}}))
        c, _ = compiler(fs)
        rep = await c.apply(fl_of(SKETCH, EXTRUDE, FILLET), verify=False)
        assert rep["stopped"] == "F1" and "ambiguous" in rep["built"][-1]["error"]
        assert mock_apply.await_count == 2

    @pytest.mark.asyncio
    @patch("onshape_mcp.ir.compiler.apply_feature_and_check", new_callable=AsyncMock)
    async def test_resume_uses_saved_map(self, mock_apply):
        mock_apply.return_value = ok("T_E1")
        c, _ = compiler(state=CompileState(id_map={"S1": "OLD_S1"}, done=["S1"]))
        await c.apply(fl_of(SKETCH, EXTRUDE), verify=False)
        payload = mock_apply.await_args.args[4]
        ext_q = next(p for p in payload["feature"]["parameters"] if p["parameterId"] == "entities")
        assert ext_q["queries"][0]["featureId"] == "OLD_S1"
        assert mock_apply.await_count == 1

    @pytest.mark.asyncio
    @patch("onshape_mcp.ir.compiler.apply_feature_and_check", new_callable=AsyncMock)
    async def test_blocked_list_applies_nothing(self, mock_apply):
        c, _ = compiler()
        un = {"type": "unsupported", "id": "U1", "name": "W", "feature_type": "x", "reason": "r"}
        rep = await c.apply(fl_of(SKETCH, un))
        assert rep["stopped"] == "blocked" and mock_apply.await_count == 0

    @pytest.mark.asyncio
    @patch("onshape_mcp.ir.compiler.apply_feature_and_check", new_callable=AsyncMock)
    async def test_check_mismatch_fails(self, mock_apply):
        mock_apply.return_value = ok("T_S1")
        fs = Mock()
        fs.evaluate = AsyncMock(return_value=fs_result({"solids": 0}))
        c, _ = compiler(fs)
        rep = await c.apply(fl_of(SKETCH, check={"solids": 1, "volume_mm3": 1.0}))
        assert rep["ok"] is False and rep["check"]["differences"]


class TestSketchPayloads:
    @pytest.mark.asyncio
    @patch("onshape_mcp.ir.compiler.apply_feature_and_check", new_callable=AsyncMock)
    async def test_face_sketch_matches_plane_and_transforms(self, mock_apply):
        mock_apply.return_value = ok("T1")
        sk = {"type": "sketch", "id": "S2", "name": "On face",
              "plane": {"face": {"ids": ["JHK"]}, "origin_mm": [0, 0, 10], "normal": [0, 0, 1], "x_dir": [1, 0, 0]},
              "entities": [{"type": "circle", "id": "c", "center": [3, 0], "radius": 1}]}
        fs = Mock()
        fs.evaluate = AsyncMock(return_value=fs_result({"plane": {
            "id": "JNEWFACE", "origin": [0, 0, 10], "normal": [0, 0, 1], "x": [0, 1, 0]}, "refs": {}}))
        c, _ = compiler(fs)
        rep = await c.apply(fl_of(sk), verify=False)
        assert rep["ok"] is True and "re-placed" in rep["built"][0]["notes"][0]
        payload = mock_apply.await_args.args[4]
        plane = next(p for p in payload["feature"]["parameters"] if p["parameterId"] == "sketchPlane")
        assert plane["queries"][0]["deterministicIds"] == ["JNEWFACE"]
        circle = payload["feature"]["entities"][0]["geometry"]
        assert (round(circle["xCenter"], 9), round(circle["yCenter"], 9)) == (0.0, -0.003)

    @pytest.mark.asyncio
    @patch("onshape_mcp.ir.compiler.apply_feature_and_check", new_callable=AsyncMock)
    async def test_external_ref_and_reversed_arc(self, mock_apply):
        mock_apply.return_value = ok("T1")
        sk = {"type": "sketch", "id": "S1", "name": "Arc", "plane": {"datum": "Front"},
              "entities": [{"type": "arc", "id": "r", "center": [0, 0], "radius": 5,
                            "start_angle": 270, "end_angle": 0, "short_arc": False, "reversed": True}],
              "constraints": [
                  {"type": "COINCIDENT", "id": "k1", "entities": ["r.start"],
                   "external": [{"ids": ["IB"], "default": True}],
                   "slots": ["localFirst", "externalSecond"]},
                  {"type": "RADIUS", "entities": ["r"], "value": "5 mm"},
              ]}
        c, fs = compiler()
        rep = await c.apply(fl_of(sk), verify=False)
        assert rep["ok"] is True
        fs.evaluate.assert_not_awaited()  # default refs need no matching
        cons = mock_apply.await_args.args[4]["feature"]["constraints"]
        coincident = next(x for x in cons if x["constraintType"] == "COINCIDENT")
        params = {p["parameterId"]: p for p in coincident["parameters"]}
        assert params["localFirst"]["value"] == "r.end"  # reversed arc: start <-> end
        assert params["externalSecond"]["queries"][0]["deterministicIds"] == ["IB"]
        assert coincident["entityId"] == "k1"

    @pytest.mark.asyncio
    @patch("onshape_mcp.ir.compiler.apply_feature_and_check", new_callable=AsyncMock)
    async def test_variable_and_expression_depth(self, mock_apply):
        mock_apply.side_effect = [ok("V"), ok("S"), ok("E")]
        var = {"type": "variable", "id": "V1", "name": "W", "variable": "w", "expression": "30 mm"}
        ext = dict(EXTRUDE, depth="#w / 6", operation="REMOVE", opposite_direction=True)
        c, _ = compiler()
        rep = await c.apply(fl_of(var, SKETCH, ext), verify=False)
        assert rep["ok"] is True
        vparams = {p["parameterId"]: p for p in mock_apply.await_args_list[0].args[4]["feature"]["parameters"]}
        assert vparams["name"]["value"] == "w" and vparams["lengthValue"]["expression"] == "30 mm"
        eparams = {p["parameterId"]: p for p in mock_apply.await_args_list[2].args[4]["feature"]["parameters"]}
        assert eparams["depth"]["expression"] == "#w / 6"
        assert eparams["oppositeDirection"]["value"] is True  # exact source direction kept


# ---- diff / sync (update mode) ------------------------------------------------

from onshape_mcp.ir.compiler import diff, fingerprint  # noqa: E402


def applied_state(*features):
    fl = fl_of(*features)
    return CompileState(
        id_map={f.id: "T_" + f.id for f in fl.features},
        done=[f.id for f in fl.features],
        applied={f.id: fingerprint(f) for f in fl.features},
    )


def deeper(depth="20 mm"):
    return {**EXTRUDE, "depth": depth}


class TestDiff:
    def test_unchanged_costs_only_the_lookup(self):
        d = diff(fl_of(SKETCH, EXTRUDE), applied_state(SKETCH, EXTRUDE))
        assert d["ok"] and d["counts"] == {"unchanged": 2, "changed": 0, "new": 0, "removed": 0}
        assert d["requests"] == 1

    def test_changed_new_removed(self):
        state = applied_state(SKETCH, EXTRUDE, FILLET)
        extra = {**EXTRUDE, "id": "E2", "name": "More", "operation": "ADD"}
        d = diff(fl_of(SKETCH, deeper(), extra), state)
        assert d["counts"] == {"unchanged": 1, "changed": 1, "new": 1, "removed": 1}
        assert d["removed"][0]["target_id"] == "T_F1"
        assert d["requests"] == 1 + 1 + 1 + 1

    def test_insert_in_middle_blocked(self):
        extra = {**SKETCH, "id": "S0", "name": "Early"}
        d = diff(fl_of(extra, SKETCH, EXTRUDE), applied_state(SKETCH, EXTRUDE))
        assert not d["ok"] and "only appending" in d["blocked"][0]["reasons"][0]

    def test_reorder_blocked(self):
        var = {"type": "variable", "id": "V", "name": "w", "variable": "w", "expression": "1 mm"}
        d = diff(fl_of(SKETCH, var), applied_state(var, SKETCH))
        assert not d["ok"] and "reordered" in d["blocked"][0]["reasons"][0]

    def test_old_state_without_fingerprints_updates(self):
        state = applied_state(SKETCH)
        state.applied = {}
        d = diff(fl_of(SKETCH), state)
        assert d["features"][0]["status"] == "changed" and "fingerprint" in d["features"][0]["note"]


class TestSync:
    def _compiler(self, fs=None, state=None, features=("T_S1", "T_E1", "T_F1"), **kw):
        c, fs = compiler(fs, state=state, **kw)
        c.client.get = AsyncMock(return_value={"features": [{"featureId": t} for t in features]})
        c.client.delete = AsyncMock(return_value={})
        return c, fs

    @pytest.mark.asyncio
    @patch("onshape_mcp.ir.compiler.apply_feature_and_check", new_callable=AsyncMock)
    async def test_update_delete_append(self, mock_apply, tmp_path):
        state = applied_state(SKETCH, EXTRUDE, FILLET)
        mock_apply.side_effect = [ok("T_E1"), ok("T_E2")]
        c, _ = self._compiler(state=state, state_path=str(tmp_path / "s.json"))
        extra = {**EXTRUDE, "id": "E2", "name": "More", "operation": "ADD"}
        rep = await c.sync(fl_of(SKETCH, deeper(), extra), verify=False)
        assert rep["ok"], rep
        assert [s["action"] for s in rep["steps"]] == ["update", "delete", "add"]
        upd = mock_apply.await_args_list[0]
        assert upd.kwargs["operation"] == "update" and upd.kwargs["feature_id"] == "T_E1"
        assert upd.args[4]["feature"]["featureId"] == "T_E1"
        c.client.delete.assert_awaited_once()
        assert c.client.delete.await_args.args[0].endswith("/featureid/T_F1")
        assert rep["requests"] == 4
        saved = json.loads((tmp_path / "s.json").read_text())
        assert saved["done"] == ["S1", "E1", "E2"] and "F1" not in saved["id_map"]
        assert saved["applied"]["E1"] == fingerprint(fl_of(deeper()).features[0])

    @pytest.mark.asyncio
    @patch("onshape_mcp.ir.compiler.apply_feature_and_check", new_callable=AsyncMock)
    async def test_update_matches_geometry_at_its_position(self, mock_apply):
        state = applied_state(SKETCH, EXTRUDE, FILLET)
        mock_apply.return_value = ok("T_F1")
        fs = Mock()
        fs.evaluate = AsyncMock(return_value=fs_result({"plane": "none", "refs": {"0": "JNEW"}}))
        c, _ = self._compiler(fs, state=state)
        bigger = {**FILLET, "params": [FILLET["params"][0], {"id": "radius", "type": "quantity", "expression": "2 mm"}]}
        rep = await c.sync(fl_of(SKETCH, EXTRUDE, bigger), verify=False)
        assert rep["ok"]
        assert fs.evaluate.await_args.kwargs["rollback_bar_index"] == 2

    @pytest.mark.asyncio
    @patch("onshape_mcp.ir.compiler.apply_feature_and_check", new_callable=AsyncMock)
    async def test_missing_target_feature_stops(self, mock_apply):
        c, _ = self._compiler(state=applied_state(SKETCH, EXTRUDE), features=("T_S1",))
        rep = await c.sync(fl_of(SKETCH, deeper()), verify=False)
        assert rep["stopped"] == "missing" and "E1" in rep["error"]
        mock_apply.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("onshape_mcp.ir.compiler.apply_feature_and_check", new_callable=AsyncMock)
    async def test_failed_update_stops_before_deletes(self, mock_apply):
        mock_apply.return_value = ok("T_E1", status="ERROR")
        c, _ = self._compiler(state=applied_state(SKETCH, EXTRUDE, FILLET))
        rep = await c.sync(fl_of(SKETCH, deeper()), verify=False)
        assert rep["ok"] is False and rep["stopped"] == "E1"
        c.client.delete.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_tool_diff_mode(self, tmp_path):
        from onshape_mcp.server import call_tool

        sp = tmp_path / "s.json"
        applied_state(SKETCH, EXTRUDE).save(str(sp))
        res = await call_tool("apply_feature_list", {
            "documentId": "d", "workspaceId": "w", "elementId": "e", "mode": "diff",
            "featureList": fl_of(SKETCH, deeper()).model_dump(mode="json"), "statePath": str(sp)})
        payload = json.loads(res[0].text)
        assert payload["counts"]["changed"] == 1

    @pytest.mark.asyncio
    async def test_tool_sync_needs_state(self):
        from onshape_mcp.server import call_tool

        res = await call_tool("apply_feature_list", {
            "documentId": "d", "workspaceId": "w", "elementId": "e", "mode": "sync",
            "featureList": fl_of(SKETCH).model_dump(mode="json")})
        assert "statePath" in json.loads(res[0].text)["error_message"]


# ---- tool -------------------------------------------------------------------


class TestApplyTool:
    @pytest.mark.asyncio
    async def test_plan_mode_makes_no_requests(self, tmp_path):
        from onshape_mcp.server import call_tool

        path = tmp_path / "fl.json"
        path.write_text(fl_of(SKETCH, EXTRUDE).model_dump_json())
        res = await call_tool("apply_feature_list", {
            "documentId": "d", "workspaceId": "w", "elementId": "e", "inputPath": str(path)})
        payload = json.loads(res[0].text)
        assert payload["mode"] == "plan" and payload["ok"] is True and payload["requests"] == 2

    @pytest.mark.asyncio
    async def test_needs_a_list(self):
        from onshape_mcp.server import call_tool

        res = await call_tool("apply_feature_list", {"documentId": "d", "workspaceId": "w", "elementId": "e"})
        assert "featureList" in json.loads(res[0].text)["error_message"]


# ---- helpers fixed along the way ---------------------------------------------


class TestHelpers:
    def test_compare(self):
        exp = {"solids": 1, "volume_mm3": 1000.0, "bbox_mm": [0, 0, 0, 10, 10, 10]}
        assert geometry_check.compare(exp, dict(exp)) == []
        diffs = geometry_check.compare(exp, {"solids": 2, "volume_mm3": 900.0, "bbox_mm": [0, 0, 0, 10, 10, 11]})
        assert len(diffs) == 3
        assert geometry_check.compare(exp, None) == ["could not measure the result"]

    def test_dotted_entity_ids_validate(self):
        validate_entity_refs(["rect.1.bottom", "rect.1.bottom.start"], {"rect.1.bottom"})
        with pytest.raises(ValueError):
            validate_entity_refs(["rect.2.bottom"], {"rect.1.bottom"})

    def test_extrude_expression_depth(self):
        b = ExtrudeBuilder(sketch_feature_id="s")
        b.set_depth("2 * #t + 1 mm")
        depth = next(p for p in b.build()["feature"]["parameters"] if p["parameterId"] == "depth")
        assert depth["expression"] == "2 * #t + 1 mm"
