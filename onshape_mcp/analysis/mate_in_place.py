"""Mate assembly instances exactly where they already sit. [bbl-patch]

Face-centre mate connectors pull two parts together until the face centres
coincide, which moves any part whose contact faces aren't centred on each
other. Instead, every connector is built on the instance's part origin
(PART_ORIGIN inference) and shifted, in the part's own frame, onto one shared
world point with world-aligned axes. Both connectors of a mate then coincide
already, so the solver has nothing to move.

Onshape applies a connector's translation in the part frame and then rotates
about the shifted origin (verified live 2026-12-03 on a Z-180 instance).
"""

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..builders.assembly_feature import build_assembly_feature

Mat3 = List[List[float]]
Vec3 = List[float]

# World frames whose +Z is the requested motion axis (columns = connector x, y, z).
AXIS_FRAMES: Dict[str, Mat3] = {
    "Z": [[1, 0, 0], [0, 1, 0], [0, 0, 1]],
    "X": [[0, 0, 1], [0, 1, 0], [-1, 0, 0]],
    "Y": [[1, 0, 0], [0, 0, 1], [0, -1, 0]],
}
_TOL = 1e-6


def world_transforms(definition: Dict[str, Any]) -> Dict[str, Tuple[Mat3, Vec3]]:
    """Top-level instance id -> (rotation 3x3, translation in mm)."""
    out: Dict[str, Tuple[Mat3, Vec3]] = {}
    for occ in definition.get("rootAssembly", {}).get("occurrences", []):
        path = occ.get("path") or []
        m = occ.get("transform")
        if len(path) != 1 or not m or len(m) != 16:
            continue
        rot = [[m[0], m[1], m[2]], [m[4], m[5], m[6]], [m[8], m[9], m[10]]]
        out[path[0]] = (rot, [m[3] * 1000.0, m[7] * 1000.0, m[11] * 1000.0])
    return out


def _t(a: Mat3) -> Mat3:
    return [[a[j][i] for j in range(3)] for i in range(3)]


def _mm(a: Mat3, b: Mat3) -> Mat3:
    return [[sum(a[i][k] * b[k][j] for k in range(3)) for j in range(3)] for i in range(3)]


def _mv(a: Mat3, v: Sequence[float]) -> Vec3:
    return [sum(a[i][k] * v[k] for k in range(3)) for i in range(3)]


def single_axis_rotation(m: Mat3) -> Optional[Tuple[str, float]]:
    """(ABOUT_X|ABOUT_Y|ABOUT_Z, degrees) for a one-axis rotation, None for identity.

    Raises ValueError for a compound rotation (a connector takes one axis only).
    """
    if all(abs(m[i][j] - (1.0 if i == j else 0.0)) < _TOL for i in range(3) for j in range(3)):
        return None
    for i, name in ((2, "ABOUT_Z"), (0, "ABOUT_X"), (1, "ABOUT_Y")):
        others = [k for k in range(3) if k != i]
        if abs(m[i][i] - 1.0) < _TOL and all(abs(m[i][k]) < _TOL and abs(m[k][i]) < _TOL for k in others):
            if i == 2:
                ang = math.atan2(m[1][0], m[0][0])
            elif i == 0:
                ang = math.atan2(m[2][1], m[1][1])
            else:
                ang = math.atan2(m[0][2], m[0][0])
            return name, round(math.degrees(ang), 9)
    raise ValueError("instance needs a compound rotation to reach the world axes; "
                     "fasten it with face connectors instead")


def occurrence_transforms(definition: Dict[str, Any]) -> Dict[Tuple[str, ...], Tuple[Mat3, Vec3]]:
    """Occurrence path (any depth) -> world (rotation 3x3, translation in mm). [bbl-patch]

    Onshape's occurrence transforms are relative to the root assembly, also
    for parts inside subassemblies.
    """
    out: Dict[Tuple[str, ...], Tuple[Mat3, Vec3]] = {}
    for occ in definition.get("rootAssembly", {}).get("occurrences", []):
        path = tuple(occ.get("path") or [])
        m = occ.get("transform")
        if not path or not m or len(m) != 16:
            continue
        rot = [[m[0], m[1], m[2]], [m[4], m[5], m[6]], [m[8], m[9], m[10]]]
        out[path] = (rot, [m[3] * 1000.0, m[7] * 1000.0, m[11] * 1000.0])
    return out


def _part_instance_ids(definition: Dict[str, Any]) -> set:
    ids = set()
    groups = [definition.get("rootAssembly", {})] + list(definition.get("subAssemblies", []) or [])
    for g in groups:
        for inst in g.get("instances", []) or []:
            if inst.get("type") == "Part":
                ids.add(inst.get("id"))
    return ids


def resolve_occurrence(definition: Dict[str, Any], ref: Any) -> Tuple[str, ...]:
    """Path of the part occurrence a fasten_in_place `first`/`second` refers to. [bbl-patch]

    `ref` is a top-level instance id or a path (list of instance ids). A
    subassembly resolves to its first part occurrence (shallowest first): a
    PART_ORIGIN connector needs a part, and one on a subassembly instance
    leaves an ERROR mate behind.
    """
    path = (ref,) if isinstance(ref, str) else tuple(ref)
    occs = occurrence_transforms(definition)
    parts = _part_instance_ids(definition)
    if path in occs and path[-1] in parts:
        return path
    below = [p for p in occs if len(p) > len(path) and p[:len(path)] == path and p[-1] in parts]
    if not below:
        raise ValueError(f"no part occurrence found at or under {list(path)!r}")
    return min(below, key=len)  # min keeps definition order among equal depths


def _rz(deg: float) -> Mat3:
    c, s = round(math.cos(math.radians(deg)), 12), round(math.sin(math.radians(deg)), 12)
    return [[c, -s, 0], [s, c, 0], [0, 0, 1]]


_RY180: Mat3 = [[-1, 0, 0], [0, 1, 0], [0, 0, -1]]


def _axis_aligned_frames() -> List[Mat3]:
    """The 24 rotations that map world axes onto world axes."""
    out: List[Mat3] = []
    for base in AXIS_FRAMES.values():
        for flip in (None, _RY180):
            b = _mm(base, flip) if flip else base
            for k in range(4):
                out.append(_mm(b, _rz(90 * k)))
    return out


def _is_single_axis(m: Mat3) -> bool:
    try:
        single_axis_rotation(m)
        return True
    except ValueError:
        return False


def choose_frame(rots: Sequence[Mat3], axis: str = "Z",
                 any_axis: bool = False) -> Tuple[Mat3, bool]:
    """World frame W shared by a mate's connectors, and whether its Z is -axis. [bbl-patch]

    A connector takes one rotation axis, so Rᵀ·W must be a single-axis rotation
    for every instance rotation R. W's Z must lie along `axis` (either sense)
    unless `any_axis` (fastened mates). The world-aligned frame comes first, so
    instances that worked before keep the same connectors; frames with Z along
    +axis are preferred to -axis.
    """
    base = AXIS_FRAMES[axis]
    target = [base[0][2], base[1][2], base[2][2]]
    pool = _axis_aligned_frames()
    cands: List[Mat3] = [base] + pool + [_mm(r, g) for r in rots for g in pool]
    ranked: List[Tuple[int, Mat3]] = []
    for w in cands:
        dot = sum(w[i][2] * target[i] for i in range(3))
        if not any_axis and abs(abs(dot) - 1.0) > _TOL:
            continue
        ranked.append((0 if any_axis or dot > 0 else 1, w))
    ranked.sort(key=lambda t: t[0])  # stable: keeps candidate order within a rank
    for rank, w in ranked:
        if all(_is_single_axis(_mm(_t(r), w)) for r in rots):
            return w, rank == 1
    raise ValueError("no shared connector frame puts both instances on a single-axis "
                     "rotation; build the connectors with create_assembly_feature")


def connector_offset(rot: Mat3, trans_mm: Vec3, point_mm: Sequence[float], axis: str = "Z",
                     along_mm: float = 0.0,
                     frame: Optional[Mat3] = None) -> Tuple[Vec3, Optional[Tuple[str, float]]]:
    """Part-frame translation (mm) and rotation that put a PART_ORIGIN connector
    at world `point + along*axis` with its Z along world `axis`, or with world
    orientation `frame` when given ([bbl-patch], from choose_frame)."""
    frame = frame if frame is not None else AXIS_FRAMES[axis]
    z = [frame[0][2], frame[1][2], frame[2][2]]
    target = [point_mm[i] + along_mm * z[i] for i in range(3)]
    rt = _t(rot)
    local = _mv(rt, [target[i] - trans_mm[i] for i in range(3)])
    return [round(v, 6) for v in local], single_axis_rotation(_mm(rt, frame))


def connector_payload(instance_id: Any, name: str, local_mm: Vec3,
                      rotation: Optional[Tuple[str, float]]) -> Dict[str, Any]:
    # [bbl-patch] instance_id may be an occurrence path (list) for nested parts.
    occurrence = [instance_id] if isinstance(instance_id, str) else list(instance_id)
    params: List[Dict[str, Any]] = [
        {"id": "originType", "type": "enum", "enumName": "Origin type", "value": "ON_ENTITY"},
        {"id": "originQuery", "type": "occurrenceQuery",
         "queries": [{"occurrence": occurrence, "deterministicIds": [], "inference": "PART_ORIGIN"}]},
    ]
    if rotation or any(abs(v) > 1e-9 for v in local_mm):
        params += [
            {"id": "transform", "type": "boolean", "value": True},
            {"id": "translationX", "type": "quantity", "expression": f"{local_mm[0]} mm"},
            {"id": "translationY", "type": "quantity", "expression": f"{local_mm[1]} mm"},
            {"id": "translationZ", "type": "quantity", "expression": f"{local_mm[2]} mm"},
        ]
        if rotation:
            params += [
                {"id": "rotationType", "type": "enum", "enumName": "Rotation axis", "value": rotation[0]},
                {"id": "rotation", "type": "quantity", "expression": f"{rotation[1]} deg"},
            ]
    return build_assembly_feature("mateConnector", name, params, bt_type="BTMMateConnector-66")


MATE_TYPES = {"FASTENED", "SLIDER", "REVOLUTE", "CYLINDRICAL"}


def mate_payload(name: str, mate_type: str, mc_first: str, mc_second: str,
                 limits: Optional[Sequence[float]] = None) -> Dict[str, Any]:
    if mate_type not in MATE_TYPES:
        raise ValueError(f"type must be one of {sorted(MATE_TYPES)}")
    params: List[Dict[str, Any]] = [
        {"id": "mateType", "type": "enum", "enumName": "Mate type", "value": mate_type},
        {"id": "mateConnectorsQuery", "type": "occurrenceQuery",
         "queries": [{"mateConnector": mc_first}, {"mateConnector": mc_second}]},
        # false = connector Z axes aligned. Left unset, a slider was later found
        # stored as true, which flipped the carriage 180 deg (2026-12-04).
        {"id": "primaryAxisAlignment", "type": "boolean", "value": False},
    ]
    if limits is not None:
        if mate_type == "FASTENED":
            raise ValueError("a fastened mate has no limits")
        lo, hi = limits
        if mate_type == "REVOLUTE":
            ids, unit = ("limitAxialZMin", "limitAxialZMax"), "deg"
        else:
            ids, unit = ("limitZMin", "limitZMax"), "mm"
        params += [
            {"id": "limitsEnabled", "type": "boolean", "value": True},
            {"id": ids[0], "type": "nullableQuantity", "expression": f"{lo} {unit}"},
            {"id": ids[1], "type": "nullableQuantity", "expression": f"{hi} {unit}"},
        ]
    return build_assembly_feature("mate", name, params, bt_type="BTMMate-64")
