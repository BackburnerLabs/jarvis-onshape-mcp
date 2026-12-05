"""[bbl-patch] Tests for the glTF mesh interference check."""

import base64
import json
import struct
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest

from onshape_mcp.analysis.mesh_interference import (
    MeshBody,
    analyze_bodies,
    check_assembly_interference_mesh,
    format_mesh_interference,
    instance_names,
    read_gltf_bodies,
)
from onshape_mcp.api.export import TranslationResult

# Outward-facing triangles of a box; corner i has x = bit 2, y = bit 1, z = bit 0.
_BOX_FACES = np.array([
    [0, 3, 2], [0, 1, 3],  # -x
    [4, 7, 5], [4, 6, 7],  # +x
    [0, 5, 1], [0, 4, 5],  # -y
    [2, 7, 6], [2, 3, 7],  # +y
    [0, 6, 4], [0, 2, 6],  # -z
    [1, 7, 3], [1, 5, 7],  # +z
])


def _box(lo, hi):
    lo, hi = np.asarray(lo, float), np.asarray(hi, float)
    corner = lambda i, axis, bit: hi[axis] if (i >> bit) & 1 else lo[axis]  # noqa: E731
    v = np.array([[corner(i, 0, 2), corner(i, 1, 1), corner(i, 2, 0)] for i in range(8)])
    return v, _BOX_FACES.copy()


def _body(label, path, lo, hi, drop_faces=0):
    v, f = _box(lo, hi)
    return MeshBody(chain=label.split(" / "), path=path, vertices=v, faces=f[drop_faces:])


def _gltf(parts, glb=False, split_faces=True):
    """Build an Onshape-style glTF. parts: (names, ids, lo_m, hi_m, matrix|None)."""
    blob, accessors, views, meshes = bytearray(), [], [], []

    def add(arr, ctype):
        views.append({"buffer": 0, "byteOffset": len(blob), "byteLength": arr.nbytes})
        blob.extend(arr.tobytes())
        return len(views) - 1

    root = {"name": "Top", "children": [], "extensions": {"PTC_onshape_metadata": {"entity_type": "Assembly"}}}
    nodes = [root]
    by_path = {(): 0}
    for names, ids, lo, hi, matrix in parts:
        v, f = _box(lo, hi)
        prims = []
        # one primitive per triangle with its own vertices, like Onshape's per-face tessellation
        groups = [(v[t].astype(np.float32), np.arange(3, dtype=np.uint32)) for t in f] if split_faces \
            else [(v.astype(np.float32), f.astype(np.uint32).reshape(-1))]
        for pv, pi in groups:
            accessors.append({"bufferView": add(pv, 5126), "componentType": 5126, "count": len(pv), "type": "VEC3"})
            accessors.append({"bufferView": add(pi, 5125), "componentType": 5125, "count": len(pi), "type": "SCALAR"})
            prims.append({"attributes": {"POSITION": len(accessors) - 2}, "indices": len(accessors) - 1})
        meshes.append({"primitives": prims})
        parent = 0
        for k in range(len(ids)):
            key = tuple(ids[:k + 1])
            if key not in by_path:
                leaf = k == len(ids) - 1
                node = {
                    "name": ("occurrence of " if leaf else "") + names[k],
                    "extensions": {"PTC_onshape_metadata": {"entity_type": "Instance", "id": list(key)}},
                    "children": [],
                }
                if leaf and matrix is not None:
                    node["matrix"] = list(np.asarray(matrix, float).T.reshape(-1))  # column-major
                nodes.append(node)
                by_path[key] = len(nodes) - 1
                nodes[parent]["children"].append(len(nodes) - 1)
            parent = by_path[key]
        nodes.append({"name": names[-1], "mesh": len(meshes) - 1})
        nodes[parent]["children"].append(len(nodes) - 1)
    doc = {
        "asset": {"version": "2.0"}, "scene": 0, "scenes": [{"nodes": [0]}],
        "nodes": nodes, "meshes": meshes, "accessors": accessors, "bufferViews": views,
        "buffers": [{"byteLength": len(blob)}],
    }
    if not glb:
        doc["buffers"][0]["uri"] = "data:application/octet-stream;base64," + base64.b64encode(bytes(blob)).decode()
        return json.dumps(doc).encode()
    js = json.dumps(doc).encode()
    js += b" " * (-len(js) % 4)
    bin_ = bytes(blob) + b"\0" * (-len(blob) % 4)
    total = 12 + 8 + len(js) + 8 + len(bin_)
    return (struct.pack("<III", 0x46546C67, 2, total) + struct.pack("<II", len(js), 0x4E4F534A) + js
            + struct.pack("<II", len(bin_), 0x004E4942) + bin_)


def _translate(x, y, z):
    m = np.eye(4)
    m[:3, 3] = [x, y, z]
    return m


class TestReadGltf:
    def test_reads_names_paths_and_mm(self):
        data = _gltf([
            (["Plate"], ["P1"], [0, 0, 0], [0.01, 0.01, 0.01], _translate(0.02, 0, 0)),
            (["Vendor <1>", "Body"], ["S1", "B1"], [0, 0, 0], [0.01, 0.01, 0.01], None),
        ])
        bodies = read_gltf_bodies(data)
        assert [b.chain for b in bodies] == [["Plate"], ["Vendor <1>", "Body"]]
        assert [b.path for b in bodies] == [["P1"], ["S1", "B1"]]
        np.testing.assert_allclose(bodies[0].vertices.min(0), [20, 0, 0], atol=1e-4)
        np.testing.assert_allclose(bodies[0].vertices.max(0), [30, 10, 10], atol=1e-4)
        # per-triangle primitives are welded back into one closed box
        assert len(bodies[0].vertices) == 8 and len(bodies[0].faces) == 12

    def test_instance_names_replace_export_names(self):
        data = _gltf([(["Vendor <1>", "Body"], ["S1", "B1"], [0, 0, 0], [0.01, 0.01, 0.01], None)])
        definition = {
            "rootAssembly": {"instances": [{"id": "S1", "name": "Gripper <3>"}]},
            "subAssemblies": [{"instances": [{"id": "B1", "name": "Body <2>"}]}],
        }
        names = instance_names(definition)
        assert names == {"S1": "Gripper <3>", "B1": "Body <2>"}
        assert read_gltf_bodies(data, names)[0].label == "Gripper <3> / Body <2>"

    def test_glb_container(self):
        data = _gltf([(["Plate"], ["P1"], [0, 0, 0], [0.01, 0.02, 0.03], None)], glb=True, split_faces=False)
        (body,) = read_gltf_bodies(data)
        np.testing.assert_allclose(body.vertices.max(0), [10, 20, 30], atol=1e-4)

    def test_mirrored_instance_stays_closed_and_outward(self):
        mirror = np.diag([-1.0, 1, 1, 1])
        data = _gltf([
            (["A"], ["A1"], [0, 0, 0], [0.01, 0.01, 0.01], mirror),
            (["B"], ["B1"], [-0.002, 0, 0], [0.008, 0.01, 0.01], None),
        ])
        result = analyze_bodies(read_gltf_bodies(data))
        assert result.open_bodies == []
        (pair,) = result.overlaps
        assert pair.overlap_mm3 == pytest.approx(2 * 10 * 10, rel=1e-3)


class TestAnalyze:
    def test_overlap_volume_and_region(self):
        bodies = [
            _body("A", ["A1"], [0, 0, 0], [10, 10, 10]),
            _body("B", ["B1"], [9, 0, 0], [19, 10, 10]),
        ]
        result = analyze_bodies(bodies)
        (pair,) = result.overlaps
        assert (pair.a, pair.b, pair.method) == ("A", "B", "boolean")
        assert pair.overlap_mm3 == pytest.approx(100, rel=1e-4)
        assert pair.region[0][0] == pytest.approx(9, abs=1e-3)
        assert pair.region[1][0] == pytest.approx(10, abs=1e-3)

    def test_small_overlaps_ignored(self):
        bodies = [
            _body("A", ["A1"], [0, 0, 0], [10, 10, 10]),
            _body("B", ["B1"], [9.995, 0, 0], [19, 10, 10]),  # 0.5 mm³
        ]
        assert analyze_bodies(bodies).overlaps == []
        assert len(analyze_bodies(bodies, min_overlap_mm3=0.1).overlaps) == 1

    def test_overlap_inside_subassembly_is_listed_separately(self):
        bodies = [
            _body("Vendor <1> / Barrel", ["S1", "B1"], [0, 0, 0], [10, 10, 10]),
            _body("Vendor <1> / Rod", ["S1", "B2"], [5, 0, 0], [15, 10, 10]),
        ]
        result = analyze_bodies(bodies)
        assert result.overlaps == []
        (pair,) = result.internal
        assert pair.within == "Vendor <1>"

    def test_clearance_reports_near_misses_and_counts_contact(self):
        bodies = [
            _body("A", ["A1"], [0, 0, 0], [10, 10, 10]),
            _body("B", ["B1"], [10.5, 0, 0], [20, 10, 10]),  # 0.5 mm gap
            _body("C", ["C1"], [-10, 0, 0], [0, 10, 10]),  # touches A, far from B
            _body("D", ["D1"], [0, 0, 30], [10, 10, 40]),  # far away
        ]
        result = analyze_bodies(bodies, clearance_mm=1.0)
        assert [(p.a, p.b) for p in result.near] == [("A", "B")]
        assert result.near[0].gap_mm == pytest.approx(0.5, abs=1e-3)
        assert result.touching == 1
        assert analyze_bodies(bodies).near == []

    def test_open_mesh_measured_on_grid(self):
        bodies = [
            _body("Open", ["O1"], [0, 0, 0], [10, 10, 10], drop_faces=2),  # -x side missing
            _body("B", ["B1"], [8, 0, 0], [18, 10, 10]),
        ]
        result = analyze_bodies(bodies, clearance_mm=1.0)
        assert result.open_bodies == ["Open"]
        (pair,) = result.overlaps
        assert pair.method == "grid"
        assert pair.overlap_mm3 == pytest.approx(200, rel=0.1)

    def test_open_mesh_gap_uses_samples(self):
        bodies = [
            _body("Open", ["O1"], [0, 0, 0], [10, 10, 10], drop_faces=2),
            _body("B", ["B1"], [10.4, 0, 0], [18, 10, 10]),
        ]
        (pair,) = analyze_bodies(bodies, clearance_mm=1.0).near
        assert pair.gap_mm == pytest.approx(0.4, abs=1e-3)


class TestFormat:
    def test_clean_result(self):
        result = analyze_bodies([_body("A", ["A1"], [0, 0, 0], [1, 1, 1])], clearance_mm=2)
        text = format_mesh_interference(result)
        assert "No overlaps between separate parts." in text
        assert "No other pairs closer than 2 mm." in text

    def test_overlaps_and_subassembly_summary(self):
        bodies = [
            _body("A", ["A1"], [0, 0, 0], [10, 10, 10]),
            _body("B", ["B1"], [9, 0, 0], [19, 10, 10]),
            _body("Vendor <1> / Barrel", ["S1", "B1"], [50, 0, 0], [60, 10, 10]),
            _body("Vendor <1> / Rod", ["S1", "B2"], [55, 0, 0], [65, 10, 10]),
        ]
        result = analyze_bodies(bodies)
        text = format_mesh_interference(result)
        assert '1. "A" x "B": 100.0 mm³ at x 9.0..10.0' in text
        assert "- Vendor <1>: 1 pair(s), largest 500.0 mm³" in text
        listed = format_mesh_interference(result, include_internal=True)
        assert '[Vendor <1>] "Vendor <1> / Barrel" x "Vendor <1> / Rod": 500.0 mm³' in listed


class TestCheckEntryPoint:
    @pytest.mark.asyncio
    async def test_exports_gltf_and_names_parts(self):
        data = _gltf([
            (["Plate"], ["P1"], [0, 0, 0], [0.01, 0.01, 0.01], None),
            (["Bracket"], ["P2"], [0.009, 0, 0], [0.019, 0.01, 0.01], None),
        ])
        export = MagicMock()
        export.export_assembly_and_download = AsyncMock(return_value=TranslationResult(
            ok=True, state="DONE", translation_id="t", format_name="GLTF", data=data))
        assembly = MagicMock()
        assembly.get_assembly_definition = AsyncMock(return_value={
            "rootAssembly": {"instances": [{"id": "P1", "name": "Plate <1>"}, {"id": "P2", "name": "Bracket <1>"}]}
        })
        result = await check_assembly_interference_mesh(export, assembly, "d", "w", "e", resolution="fine")
        args, kwargs = export.export_assembly_and_download.call_args
        assert args[3] == "GLTF" and kwargs["resolution"] == "fine"
        (pair,) = result.overlaps
        assert (pair.a, pair.b) == ("Plate <1>", "Bracket <1>")

    @pytest.mark.asyncio
    async def test_export_failure_raises(self):
        export = MagicMock()
        export.export_assembly_and_download = AsyncMock(return_value=TranslationResult(
            ok=False, state="FAILED", translation_id="t", format_name="GLTF", error_message="boom"))
        with pytest.raises(RuntimeError, match="boom"):
            await check_assembly_interference_mesh(export, MagicMock(), "d", "w", "e")

    @pytest.mark.asyncio
    async def test_missing_names_falls_back_with_warning(self):
        data = _gltf([(["Plate"], ["P1"], [0, 0, 0], [0.01, 0.01, 0.01], None)])
        export = MagicMock()
        export.export_assembly_and_download = AsyncMock(return_value=TranslationResult(
            ok=True, state="DONE", translation_id="t", format_name="GLTF", data=data))
        assembly = MagicMock()
        assembly.get_assembly_definition = AsyncMock(side_effect=RuntimeError("403"))
        result = await check_assembly_interference_mesh(export, assembly, "d", "w", "e")
        assert result.bodies == 1
        assert "Instance names unavailable" in result.warnings[0]


class TestServerWiring:
    @pytest.mark.asyncio
    async def test_mesh_mode_routes_to_mesh_check(self):
        from onshape_mcp.analysis.mesh_interference import MeshInterferenceResult
        from onshape_mcp.server import call_tool

        fake = MeshInterferenceResult(bodies=2, pairs_checked=1, min_overlap_mm3=2.0, clearance_mm=3.0)
        with patch("onshape_mcp.server.check_assembly_interference_mesh", new=AsyncMock(return_value=fake)) as m:
            out = await call_tool("check_assembly_interference", {
                "documentId": "d", "workspaceId": "w", "elementId": "e",
                "mode": "mesh", "minOverlapMm3": 2, "clearanceMm": 3,
            })
        assert m.await_args.kwargs == {"min_overlap_mm3": 2.0, "clearance_mm": 3.0, "resolution": "medium"}
        assert "Checked 2 part bodies, 1 nearby pairs" in out[0].text

    @pytest.mark.asyncio
    async def test_default_mode_is_bbox(self):
        from onshape_mcp.analysis.interference import InterferenceResult
        from onshape_mcp.server import call_tool

        with patch("onshape_mcp.server.check_assembly_interference",
                   new=AsyncMock(return_value=InterferenceResult(total_instances=0, total_pairs_checked=0))) as bbox, \
             patch("onshape_mcp.server.check_assembly_interference_mesh", new=AsyncMock()) as mesh:
            await call_tool("check_assembly_interference", {"documentId": "d", "workspaceId": "w", "elementId": "e"})
        bbox.assert_awaited_once()
        mesh.assert_not_awaited()
