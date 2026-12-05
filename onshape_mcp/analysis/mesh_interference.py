"""[bbl-patch] Mesh interference check on an assembly exported as glTF.

The bounding-box check only sees top-level parts and flags any two parts whose
boxes overlap. This check reads the tessellated shape of every part at every
depth from Onshape's glTF export, intersects each nearby pair, and reports the
overlap volume and where it is.

- Closed meshes are intersected exactly with manifold3d.
- Meshes that are not closed (common in imported vendor models) are measured
  on a grid with generalized winding numbers (libigl).
- With a clearance, pairs that do not overlap but come closer than it are
  reported with their gap.

Onshape's glTF keeps the assembly tree: every instance node carries its
occurrence path in the PTC_onshape_metadata extension, so results name parts
and can tell overlaps inside one sub-assembly (often vendor models) from
overlaps between separate parts.

numpy, manifold3d and libigl are imported here, when the server starts. On
Windows, importing numpy's native libraries for the first time inside a running
stdio MCP server (with its reader threads up) deadlocked the process.
"""

import base64
import json
import math
import struct
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

# [bbl-patch] Load native libraries at server start, not on first use (see above).
import igl  # noqa: F401,E402
import manifold3d  # noqa: F401,E402
import numpy  # noqa: F401,E402

_COMPONENT = {5120: "i1", 5121: "u1", 5122: "i2", 5123: "u2", 5125: "u4", 5126: "f4"}
_NCOMP = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT4": 16}
_GLB_JSON, _GLB_BIN = 0x4E4F534A, 0x004E4942
_OCCURRENCE_PREFIX = "occurrence of "
TOUCH_MM = 0.01  # gaps below this count as contact, not a near miss


@dataclass
class MeshBody:
    """One part body in assembly coordinates (mm)."""

    chain: List[str]  # instance names from the top level down to the part
    path: List[str]  # Onshape occurrence path (instance ids)
    vertices: Any  # (n, 3) float64, mm
    faces: Any  # (m, 3) int64

    @property
    def label(self) -> str:
        return " / ".join(self.chain)


@dataclass
class PairResult:
    a: str
    b: str
    path_a: List[str]
    path_b: List[str]
    overlap_mm3: float = 0.0
    gap_mm: Optional[float] = None
    region: Optional[Tuple[Tuple[float, float, float], Tuple[float, float, float]]] = None
    method: str = "boolean"  # "boolean" (exact) or "grid" (winding numbers)
    within: Optional[str] = None  # sub-assembly holding both parts


@dataclass
class MeshInterferenceResult:
    bodies: int
    pairs_checked: int
    min_overlap_mm3: float
    clearance_mm: float
    overlaps: List[PairResult] = field(default_factory=list)
    internal: List[PairResult] = field(default_factory=list)
    near: List[PairResult] = field(default_factory=list)
    touching: int = 0  # pairs in contact (gap under TOUCH_MM), e.g. mated faces
    open_bodies: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


# --------------------------------------------------------------------------
# glTF reading
# --------------------------------------------------------------------------


def _load_gltf(data: bytes) -> Tuple[Dict[str, Any], List[bytes]]:
    """Return the glTF JSON and its binary buffers (embedded .gltf or .glb)."""
    if data[:4] == b"glTF":
        _, _, length = struct.unpack_from("<III", data, 0)
        off, doc, buffers = 12, None, []
        while off < length:
            clen, ctype = struct.unpack_from("<II", data, off)
            off += 8
            chunk = data[off:off + clen]
            off += clen
            if ctype == _GLB_JSON:
                doc = json.loads(chunk)
            elif ctype == _GLB_BIN:
                buffers.append(bytes(chunk))
        if doc is None:
            raise ValueError("GLB file has no JSON chunk")
        return doc, buffers
    doc = json.loads(data)
    buffers = []
    for buf in doc.get("buffers", []):
        uri = buf.get("uri", "")
        if not uri.startswith("data:"):
            raise ValueError("glTF buffers must be embedded (data: URIs)")
        buffers.append(base64.b64decode(uri.split(",", 1)[1]))
    return doc, buffers


def _accessor(doc: Dict[str, Any], buffers: List[bytes], index: int):
    import numpy as np

    acc = doc["accessors"][index]
    view = doc["bufferViews"][acc["bufferView"]]
    dtype = np.dtype("<" + _COMPONENT[acc["componentType"]])
    ncomp = _NCOMP[acc["type"]]
    stride = view.get("byteStride") or dtype.itemsize * ncomp
    arr = np.ndarray(
        shape=(acc["count"], ncomp),
        dtype=dtype,
        buffer=buffers[view.get("buffer", 0)],
        offset=view.get("byteOffset", 0) + acc.get("byteOffset", 0),
        strides=(stride, dtype.itemsize),
    )
    return np.array(arr)


def _node_matrix(node: Dict[str, Any]):
    import numpy as np

    if "matrix" in node:
        return np.array(node["matrix"], dtype=float).reshape(4, 4).T  # glTF is column-major
    m = np.eye(4)
    if "rotation" in node:
        x, y, z, w = node["rotation"]
        m[:3, :3] = [
            [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
            [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
            [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
        ]
    if "scale" in node:
        m[:3, :3] = m[:3, :3] @ np.diag(node["scale"])
    if "translation" in node:
        m[:3, 3] = node["translation"]
    return m


def _mesh_local(doc, buffers, mesh_index: int):
    """All triangle primitives of a glTF mesh, with coincident vertices merged."""
    import numpy as np

    verts, faces, base = [], [], 0
    for prim in doc["meshes"][mesh_index].get("primitives", []):
        if prim.get("mode", 4) != 4 or "POSITION" not in prim.get("attributes", {}):
            continue
        v = _accessor(doc, buffers, prim["attributes"]["POSITION"]).astype(np.float32)
        if "indices" in prim:
            f = _accessor(doc, buffers, prim["indices"]).reshape(-1, 3).astype(np.int64)
        else:
            f = np.arange(len(v), dtype=np.int64).reshape(-1, 3)
        verts.append(v)
        faces.append(f + base)
        base += len(v)
    if not verts:
        return np.zeros((0, 3)), np.zeros((0, 3), dtype=np.int64)
    v = np.concatenate(verts)
    f = np.concatenate(faces)
    # Faces are tessellated separately; shared edge vertices are bit-identical.
    uniq, inverse = np.unique(v, axis=0, return_inverse=True)
    f = inverse.reshape(-1)[f]
    keep = (f[:, 0] != f[:, 1]) & (f[:, 1] != f[:, 2]) & (f[:, 0] != f[:, 2])
    return uniq.astype(np.float64), f[keep]


def instance_names(definition: Dict[str, Any]) -> Dict[str, str]:
    """Map instance id -> instance name over the root and every sub-assembly."""
    names: Dict[str, str] = {}
    root = definition.get("rootAssembly") or {}
    for asm in [root, *(definition.get("subAssemblies") or [])]:
        for inst in asm.get("instances") or []:
            if inst.get("id") and inst.get("name"):
                names[inst["id"]] = inst["name"]
    return names


def read_gltf_bodies(data: bytes, names: Optional[Dict[str, str]] = None) -> List[MeshBody]:
    """Read every part body from an Onshape glTF export, in mm."""
    import numpy as np

    names = names or {}
    doc, buffers = _load_gltf(data)
    nodes = doc.get("nodes", [])
    scene = (doc.get("scenes") or [{}])[doc.get("scene", 0)]
    roots = scene.get("nodes") or list(range(len(nodes)))
    cache: Dict[int, Tuple[Any, Any]] = {}
    bodies: List[MeshBody] = []

    def walk(i: int, parent, chain: List[str], path: List[str]) -> None:
        node = nodes[i]
        world = parent @ _node_matrix(node)
        meta = (node.get("extensions") or {}).get("PTC_onshape_metadata") or {}
        if meta.get("entity_type") == "Instance" and meta.get("id"):
            path = list(meta["id"])
            raw = node.get("name") or path[-1]
            if raw.startswith(_OCCURRENCE_PREFIX):
                raw = raw[len(_OCCURRENCE_PREFIX):]
            chain = chain + [names.get(path[-1], raw)]
        if "mesh" in node:
            if node["mesh"] not in cache:
                cache[node["mesh"]] = _mesh_local(doc, buffers, node["mesh"])
            v, f = cache[node["mesh"]]
            if len(f):
                rot, shift = world[:3, :3], world[:3, 3]
                vw = (v @ rot.T + shift) * 1000.0  # glTF is in meters
                if np.linalg.det(rot) < 0:  # mirrored instance: keep faces outward
                    f = f[:, ::-1]
                label_chain = chain or [node.get("name") or f"mesh {node['mesh']}"]
                bodies.append(MeshBody(chain=label_chain, path=path, vertices=vw, faces=f.copy()))
        for c in node.get("children", []):
            walk(c, world, chain, path)

    for r in roots:
        walk(r, np.eye(4), [], [])
    return bodies


# --------------------------------------------------------------------------
# Geometry
# --------------------------------------------------------------------------


def _to_manifold(body: MeshBody):
    import manifold3d as m3d
    import numpy as np

    try:
        man = m3d.Manifold(
            m3d.Mesh(
                vert_properties=np.asarray(body.vertices, dtype=np.float32),
                tri_verts=np.asarray(body.faces, dtype=np.uint32),
            )
        )
    except Exception:  # noqa: BLE001 - any failure means "not a closed mesh"
        return None
    if man.status() != m3d.Error.NoError or man.is_empty():
        return None
    return man


def _winding(body: MeshBody, points):
    import igl
    import numpy as np

    return igl.fast_winding_number(
        np.asarray(body.vertices, dtype=np.float64),
        np.asarray(body.faces, dtype=np.int64),
        np.asarray(points, dtype=np.float64),
    )


def _grid_overlap(a: MeshBody, b: MeshBody, lo, hi, grid_mm: float, max_points: int):
    """Overlap volume of two meshes by winding number on a grid over lo..hi."""
    import numpy as np

    ext = np.maximum(hi - lo, 1e-9)
    h = max(grid_mm, (float(np.prod(ext)) / max_points) ** (1.0 / 3.0))
    counts = np.maximum(1, np.ceil(ext / h)).astype(int)
    cell = ext / counts
    axes = [lo[k] + (np.arange(counts[k]) + 0.5) * cell[k] for k in range(3)]
    grid = np.stack(np.meshgrid(*axes, indexing="ij"), -1).reshape(-1, 3)
    hits = []
    for s in range(0, len(grid), 1_000_000):
        q = grid[s:s + 1_000_000]
        in_a = _winding(a, q) > 0.5
        if in_a.any():
            q = q[in_a]
            hits.append(q[_winding(b, q) > 0.5])
    pts = np.concatenate(hits) if hits else np.zeros((0, 3))
    vol = len(pts) * float(np.prod(cell))
    if not len(pts):
        return 0.0, None
    return vol, (tuple(pts.min(0) - cell / 2), tuple(pts.max(0) + cell / 2))


def _surface_samples(body: MeshBody, n: int, seed: int = 0):
    import numpy as np

    v, f = body.vertices, body.faces
    tri = v[f]
    area = 0.5 * np.linalg.norm(np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0]), axis=1)
    if area.sum() <= 0:
        return v
    rng = np.random.default_rng(seed)
    pick = rng.choice(len(f), size=n, p=area / area.sum())
    r1, r2 = rng.random(n), rng.random(n)
    flip = r1 + r2 > 1
    r1[flip], r2[flip] = 1 - r1[flip], 1 - r2[flip]
    t = tri[pick]
    pts = t[:, 0] + r1[:, None] * (t[:, 1] - t[:, 0]) + r2[:, None] * (t[:, 2] - t[:, 0])
    return np.vstack([v, pts])


def _sampled_gap(a: MeshBody, b: MeshBody, samples: int = 20000) -> float:
    import igl
    import numpy as np

    best = math.inf
    for p, q in ((a, b), (b, a)):
        d2, _, _ = igl.point_mesh_squared_distance(
            _surface_samples(p, samples),
            np.asarray(q.vertices, dtype=np.float64),
            np.asarray(q.faces, dtype=np.int64),
        )
        best = min(best, float(np.sqrt(d2.min())))
    return best


def _common_prefix(a: Sequence[str], b: Sequence[str]) -> int:
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def analyze_bodies(
    bodies: List[MeshBody],
    min_overlap_mm3: float = 1.0,
    clearance_mm: float = 0.0,
    grid_mm: float = 0.2,
    max_grid_points: int = 4_000_000,
) -> MeshInterferenceResult:
    """Intersect every pair of bodies whose boxes come within clearance_mm."""
    import numpy as np

    result = MeshInterferenceResult(
        bodies=len(bodies), pairs_checked=0,
        min_overlap_mm3=min_overlap_mm3, clearance_mm=clearance_mm,
    )
    mans = [_to_manifold(b) for b in bodies]
    result.open_bodies = [b.label for b, m in zip(bodies, mans) if m is None]
    lo = np.array([b.vertices.min(0) for b in bodies]) if bodies else np.zeros((0, 3))
    hi = np.array([b.vertices.max(0) for b in bodies]) if bodies else np.zeros((0, 3))
    margin = max(clearance_mm, 0.0) + 1e-6

    for i in range(len(bodies)):
        near = np.all((lo[i + 1:] <= hi[i] + margin) & (hi[i + 1:] >= lo[i] - margin), axis=1)
        for j in np.nonzero(near)[0] + i + 1:
            a, b, ma, mb = bodies[i], bodies[j], mans[i], mans[j]
            result.pairs_checked += 1
            pair = PairResult(a=a.label, b=b.label, path_a=a.path, path_b=b.path)
            k = _common_prefix(a.path, b.path)
            if k:
                pair.within = " / ".join(a.chain[:k])
            box_lo, box_hi = np.maximum(lo[i], lo[j]), np.minimum(hi[i], hi[j])
            if ma is not None and mb is not None:
                if np.all(box_lo < box_hi):
                    x = ma ^ mb
                    pair.overlap_mm3 = float(x.volume())
                    if pair.overlap_mm3 > 0:
                        bb = x.bounding_box()
                        pair.region = (tuple(bb[:3]), tuple(bb[3:]))
            else:
                pair.method = "grid"
                if np.all(box_lo < box_hi):
                    pair.overlap_mm3, pair.region = _grid_overlap(
                        a, b, box_lo, box_hi, grid_mm, max_grid_points
                    )
            if pair.overlap_mm3 > min_overlap_mm3:
                (result.internal if pair.within else result.overlaps).append(pair)
            elif clearance_mm > 0 and not pair.within:
                if ma is not None and mb is not None:
                    gap = float(ma.min_gap(mb, clearance_mm))
                else:
                    gap = _sampled_gap(a, b)
                if gap < TOUCH_MM:
                    result.touching += 1
                elif gap < clearance_mm:
                    pair.gap_mm = gap
                    result.near.append(pair)

    result.overlaps.sort(key=lambda p: -p.overlap_mm3)
    result.internal.sort(key=lambda p: -p.overlap_mm3)
    result.near.sort(key=lambda p: p.gap_mm)
    return result


# --------------------------------------------------------------------------
# Tool entry point and formatting
# --------------------------------------------------------------------------


async def check_assembly_interference_mesh(
    export_manager,
    assembly_manager,
    document_id: str,
    workspace_id: str,
    element_id: str,
    min_overlap_mm3: float = 1.0,
    clearance_mm: float = 0.0,
    resolution: str = "medium",
    timeout_seconds: float = 180.0,
    poll_interval_seconds: float = 2.5,
) -> MeshInterferenceResult:
    """Export the assembly as glTF and run the mesh check on it."""
    export = await export_manager.export_assembly_and_download(
        document_id, workspace_id, element_id, "GLTF",
        timeout_seconds=timeout_seconds,
        poll_interval_seconds=poll_interval_seconds,
        resolution=resolution,
    )
    if not export.ok:
        raise RuntimeError(f"glTF export failed ({export.state}): {export.error_message}")
    warnings: List[str] = []
    try:
        definition = await assembly_manager.get_assembly_definition(
            document_id, workspace_id, element_id
        )
        names = instance_names(definition)
    except Exception as e:  # noqa: BLE001 - names are a nicety; the check still runs
        names = {}
        warnings.append(f"Instance names unavailable ({e}); using part names from the export.")
    # Inline: the work takes about a second.
    bodies = read_gltf_bodies(export.data, names)
    result = analyze_bodies(bodies, min_overlap_mm3, clearance_mm)
    result.warnings = warnings + result.warnings
    return result


def _fmt_region(region) -> str:
    if not region:
        return ""
    lo, hi = region
    return " at " + ", ".join(
        f"{ax} {lo[k]:.1f}..{hi[k]:.1f}" for k, ax in enumerate("xyz")
    ) + " mm"


def format_mesh_interference(result: MeshInterferenceResult, include_internal: bool = False) -> str:
    lines = [
        "Assembly interference (mesh check)",
        f"Checked {result.bodies} part bodies, {result.pairs_checked} nearby pairs. "
        f"Overlaps under {result.min_overlap_mm3:g} mm³ are ignored. Coordinates are in the assembly frame.",
    ]
    for w in result.warnings:
        lines.append(f"Warning: {w}")
    lines.append("")
    if result.overlaps:
        lines.append(f"OVERLAPS between separate parts ({len(result.overlaps)}):")
        for n, p in enumerate(result.overlaps, 1):
            approx = "~" if p.method == "grid" else ""
            lines.append(f'{n}. "{p.a}" x "{p.b}": {approx}{p.overlap_mm3:.1f} mm³{_fmt_region(p.region)}')
    else:
        lines.append("No overlaps between separate parts.")
    if result.clearance_mm > 0:
        lines.append("")
        if result.near:
            lines.append(f"Closer than {result.clearance_mm:g} mm without overlapping ({len(result.near)}):")
            for p in result.near:
                lines.append(f'- "{p.a}" x "{p.b}": gap {p.gap_mm:.2f} mm')
        else:
            lines.append(f"No other pairs closer than {result.clearance_mm:g} mm.")
        if result.touching:
            lines.append(f"{result.touching} pair(s) touch (gap under {TOUCH_MM:g} mm), e.g. mated faces.")
    if result.internal:
        lines.append("")
        lines.append("Inside a sub-assembly (often vendor or imported models):")
        if include_internal:
            for p in result.internal:
                approx = "~" if p.method == "grid" else ""
                lines.append(
                    f'- [{p.within}] "{p.a}" x "{p.b}": {approx}{p.overlap_mm3:.1f} mm³{_fmt_region(p.region)}'
                )
        else:
            groups: Dict[str, List[PairResult]] = {}
            for p in result.internal:
                groups.setdefault(p.within or "", []).append(p)
            for name, ps in groups.items():
                lines.append(
                    f"- {name}: {len(ps)} pair(s), largest {max(p.overlap_mm3 for p in ps):.1f} mm³"
                )
            lines.append("  (pass includeSubassemblyInternal: true to list them)")
    if result.open_bodies:
        lines.append("")
        lines.append(
            f"{len(result.open_bodies)} part mesh(es) are not closed; their overlaps are "
            "estimated on a 0.2 mm grid (marked ~):"
        )
        for label in result.open_bodies[:10]:
            lines.append(f"- {label}")
        if len(result.open_bodies) > 10:
            lines.append(f"- … and {len(result.open_bodies) - 10} more")
    lines.append("")
    lines.append(
        "Note: meshes approximate curved faces, so tight curved fits (pins in holes, "
        "fillets against faces) can show small false overlaps. Rerun with resolution "
        "'fine' to confirm a small one."
    )
    return "\n".join(lines)
