"""[bbl-patch] Tests for assembly lists (ir/assembly.py). No Onshape requests."""

import json
import math
from unittest.mock import AsyncMock, Mock, patch

import pytest

from onshape_mcp.api.feature_apply import FeatureApplyResult
from onshape_mcp.ir.assembly import (
    AssemblyCompiler,
    AssemblyList,
    AssemblyState,
    plan_assembly,
    read_assembly,
)

DOC = "doc0"
I3 = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]


def m4(rot=((1, 0, 0), (0, 1, 0), (0, 0, 1)), t_m=(0, 0, 0)):
    r = rot
    return [r[0][0], r[0][1], r[0][2], t_m[0], r[1][0], r[1][1], r[1][2], t_m[1],
            r[2][0], r[2][1], r[2][2], t_m[2], 0, 0, 0, 1]


RZ90 = ((0, -1, 0), (1, 0, 0), (0, 0, 1))


def part(iid, eid="PS1", pid="PA", doc=DOC, ver=None, **kw):
    out = {"type": "Part", "id": iid, "name": f"{iid} <1>", "elementId": eid, "partId": pid,
           "documentId": doc, "configuration": "default", **kw}
    if ver:
        out["documentVersion"] = ver
    return out


def mate(fid, mtype, a, b, cs_a, cs_b, limits=None):
    return {"featureType": "mate", "id": fid, "suppressed": False, "featureData": {
        "name": f"{mtype.title()} {fid}", "mateType": mtype, "mateLimits": limits or {},
        "matedEntities": [{"matedOccurrence": a, "matedCS": cs_a}, {"matedOccurrence": b, "matedCS": cs_b}]}}


def cs(origin_m=(0, 0, 0), x=(1, 0, 0), z=(0, 0, 1)):
    return {"origin": list(origin_m), "xAxis": list(x), "zAxis": list(z)}


def definition(instances, occurrences, features=()):
    return {"rootAssembly": {"elementId": "ASM", "instances": instances,
                             "occurrences": [{"path": p, "transform": t, "fixed": f} for p, t, f in occurrences],
                             "features": list(features)},
            "subAssemblies": []}


SIMPLE = definition(
    [part("A"), part("B", pid="PB", doc="other", ver="v1")],
    [(["A"], I3, True), (["B"], m4(RZ90, (0.01, 0, 0.02)), False)],
    [mate("M1", "REVOLUTE", ["A"], ["B"], cs((0.005, 0, 0)), cs((0, -0.005, -0.02), x=(0, -1, 0)),
          limits={"limitAxialZMin": -math.pi / 2, "limitAxialZMax": math.pi / 4})],
)


class TestReader:
    def test_parts_instances_mates(self):
        al = read_assembly(SIMPLE, document_id=DOC)
        assert [p.key for p in al.parts] == ["p1", "p2"]
        assert al.parts[0].document_id is None and al.parts[1].document_id == "other"
        assert al.parts[1].version_id == "v1"
        b = al.instances[1]
        assert b.translation_mm == pytest.approx([10, 0, 20]) and b.rotation[0][1] == -1
        assert al.instances[0].fixed is True
        m = al.mates[0]
        assert m.type == "REVOLUTE" and m.axis == "Z" and m.point_mm == pytest.approx([5, 0, 0])
        assert m.limits == pytest.approx([-90, 45]) and not al.warnings

    def test_limits_need_zero_position(self):
        d = json.loads(json.dumps(SIMPLE))
        d["rootAssembly"]["features"][0]["featureData"]["matedEntities"][1]["matedCS"]["xAxis"] = [1, 0, 0]
        al = read_assembly(d, document_id=DOC)
        assert al.mates[0].limits is None and "zero position" in al.warnings[0]

    def test_limits_follow_axis_sense(self):
        d = json.loads(json.dumps(SIMPLE))
        for e in d["rootAssembly"]["features"][0]["featureData"]["matedEntities"]:
            e["matedCS"]["zAxis"] = [0, 0, -1]
        al = read_assembly(d, document_id=DOC)
        assert al.mates[0].axis == "Z" and al.mates[0].limits == pytest.approx([-45, 90])

    def test_unsupported_mates(self):
        d = definition([part("A"), part("B")], [(["A"], I3, False), (["B"], I3, False)], [
            mate("M1", "BALL", ["A"], ["B"], cs(), cs()),
            mate("M2", "SLIDER", ["A"], ["B"], cs(z=(0, 0.6, 0.8)), cs(z=(0, 0.6, 0.8))),
            {"featureType": "mateGroup", "id": "G", "featureData": {"name": "Group 1"}},
        ])
        al = read_assembly(d, document_id=DOC)
        assert "BALL" in al.mates[0].unsupported and "not along" in al.mates[1].unsupported
        assert any("mateGroup" in w for w in al.warnings)
        assert len(al.parts) == 1  # same element + part

    def test_suppressed_instance_skipped(self):
        d = definition([part("A", suppressed=True)], [(["A"], I3, False)])
        al = read_assembly(d, document_id=DOC)
        assert not al.instances and "suppressed" in al.warnings[0]


class TestPlan:
    def test_counts_and_notes(self):
        al = read_assembly(SIMPLE, document_id=DOC)
        p = plan_assembly(al, target_document=DOC)
        # before/after definitions 2 + inserts 2 + one non-identity transform + mate 3 + check 1
        assert p["ok"] and p["requests_max"] == 9
        assert "fixed" in p["notes"][0]

    def test_blockers(self):
        al = AssemblyList.model_validate({
            "parts": [{"key": "a"}, {"key": "b", "element_id": "E", "document_id": "x"}],
            "instances": [{"id": "i", "part": "c"}],
            "mates": [{"id": "m", "name": "M", "type": "BALL", "first": ["i"], "second": ["i"],
                       "point_mm": [0, 0, 0], "unsupported": "mate type BALL"}],
        })
        p = plan_assembly(al, target_document=DOC)
        reasons = json.dumps(p["blocked"])
        assert not p["ok"]
        for text in ("no element_id", "needs version_id", "unknown part c", "BALL"):
            assert text in reasons


def ok(fid):
    return FeatureApplyResult(ok=True, status="OK", feature_id=fid, feature_name="x", feature_type="x")


def asm_manager(after_instances, final_occurrences):
    """Assembly manager whose definitions come back: empty, after inserts, final."""
    asm = Mock()
    asm.add_instance = AsyncMock(return_value={})
    asm.transform_occurrences = AsyncMock(return_value={})
    asm.get_assembly_definition = AsyncMock(side_effect=[
        {"rootAssembly": {"instances": [], "occurrences": [], "features": []}},
        {"rootAssembly": {"instances": after_instances,
                          "occurrences": [{"path": [i["id"]], "transform": I3} for i in after_instances],
                          "features": []}},
        {"rootAssembly": {"instances": after_instances, "occurrences": final_occurrences, "features": []}},
    ])
    return asm


class TestCompiler:
    @pytest.mark.asyncio
    @patch("onshape_mcp.ir.assembly.apply_assembly_feature_and_check", new_callable=AsyncMock)
    async def test_insert_place_mate_check(self, mock_apply, tmp_path):
        al = read_assembly(SIMPLE, document_id=DOC)
        after = [part("NA"), part("NB", pid="PB", doc="other", ver="v1")]
        final = [{"path": ["NA"], "transform": I3}, {"path": ["NB"], "transform": m4(RZ90, (0.01, 0, 0.02))}]
        asm = asm_manager(after, final)
        mock_apply.side_effect = [ok("C1"), ok("C2"), ok("MATE")]
        sp = tmp_path / "s.json"
        c = AssemblyCompiler(Mock(), asm, Mock(), Mock(), DOC, "w", "e", state_path=str(sp))
        rep = await c.apply(al)
        assert rep["ok"], rep
        assert rep["requests"] == 9 and rep["positions"]["match"]
        kw = asm.add_instance.await_args_list[1].kwargs
        assert kw["source_document_id"] == "other" and kw["source_version_id"] == "v1"
        asm.transform_occurrences.assert_awaited_once()
        t_args = asm.transform_occurrences.await_args
        assert t_args.args[3][0]["path"] == ["NB"] and t_args.kwargs["is_relative"] is False
        mate_payload = mock_apply.await_args_list[2].args[4]
        limits = {p["parameterId"]: p.get("expression") for p in mate_payload["feature"]["parameters"]}
        assert limits["limitAxialZMin"] == "-90.0 deg"
        assert json.loads(sp.read_text())["instances"] == {"A": "NA", "B": "NB"}

    @pytest.mark.asyncio
    async def test_moved_instance_reported(self):
        al = AssemblyList.model_validate({
            "parts": [{"key": "p", "element_id": "PS1", "part_id": "PA"}],
            "instances": [{"id": "A", "part": "p", "translation_mm": [5, 0, 0]}]})
        asm = asm_manager([part("NA")], [{"path": ["NA"], "transform": m4(t_m=(0.006, 0, 0))}])
        rep = await AssemblyCompiler(Mock(), asm, Mock(), Mock(), DOC, "w", "e").apply(al)
        assert not rep["ok"] and rep["positions"]["differences"][0]["translation_error_mm"] == pytest.approx(1)

    @pytest.mark.asyncio
    async def test_extra_instances_stop(self):
        al = AssemblyList.model_validate({
            "parts": [{"key": "p", "element_id": "PS1"}], "instances": [{"id": "A", "part": "p"}]})
        asm = asm_manager([part("N1"), part("N2", pid="PB")], [])
        rep = await AssemblyCompiler(Mock(), asm, Mock(), Mock(), DOC, "w", "e").apply(al)
        assert rep["stopped"] == "instances" and "part_id" in rep["error"]

    @pytest.mark.asyncio
    @patch("onshape_mcp.ir.compiler.apply_feature_and_check", new_callable=AsyncMock)
    async def test_feature_list_part_is_built_first(self, mock_apply):
        mock_apply.side_effect = [ok("T_S"), ok("T_E")]
        fl = {"features": [
            {"type": "sketch", "id": "S", "name": "S", "plane": {"datum": "Top"},
             "entities": [{"type": "circle", "id": "c", "center": [0, 0], "radius": 5}]},
            {"type": "extrude", "id": "E", "name": "E", "sketch": "S", "depth": "2 mm"}]}
        al = AssemblyList.model_validate({"parts": [{"key": "p", "name": "Disc", "feature_list": fl}],
                                          "instances": [{"id": "A", "part": "p"}]})
        ps = Mock()
        ps.create_part_studio = AsyncMock(return_value={"id": "NEWPS"})
        after = [part("NA", eid="NEWPS", pid="JHD")]
        asm = asm_manager(after, [{"path": ["NA"], "transform": I3}])
        c = AssemblyCompiler(Mock(), asm, ps, Mock(), DOC, "w", "e", state=AssemblyState())
        rep = await c.apply(al)
        assert rep["ok"], rep
        assert rep["parts"][0]["element_id"] == "NEWPS"
        assert asm.add_instance.await_args.kwargs["part_studio_element_id"] == "NEWPS"
        # create part studio + 2 features + 2 definitions + insert + final check
        assert rep["requests"] == 7


class TestTool:
    @pytest.mark.asyncio
    async def test_plan_detects_assembly_list(self):
        from onshape_mcp.server import call_tool

        al = read_assembly(SIMPLE, document_id=DOC)
        res = await call_tool("apply_feature_list", {"documentId": DOC, "workspaceId": "w", "elementId": "e",
                                                     "featureList": al.model_dump(mode="json")})
        payload = json.loads(res[0].text)
        assert payload["mode"] == "plan" and payload["instances"] == 2
