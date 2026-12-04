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


def connector_offset(rot: Mat3, trans_mm: Vec3, point_mm: Sequence[float], axis: str = "Z",
                     along_mm: float = 0.0) -> Tuple[Vec3, Optional[Tuple[str, float]]]:
    """Part-frame translation (mm) and rotation that put a PART_ORIGIN connector
    at world `point + along*axis` with its Z along world `axis`."""
    frame = AXIS_FRAMES[axis]
    z = [frame[0][2], frame[1][2], frame[2][2]]
    target = [point_mm[i] + along_mm * z[i] for i in range(3)]
    rt = _t(rot)
    local = _mv(rt, [target[i] - trans_mm[i] for i in range(3)])
    return [round(v, 6) for v in local], single_axis_rotation(_mm(rt, frame))


def connector_payload(instance_id: str, name: str, local_mm: Vec3,
                      rotation: Optional[Tuple[str, float]]) -> Dict[str, Any]:
    params: List[Dict[str, Any]] = [
        {"id": "originType", "type": "enum", "enumName": "Origin type", "value": "ON_ENTITY"},
        {"id": "originQuery", "type": "occurrenceQuery",
         "queries": [{"occurrence": [instance_id], "deterministicIds": [], "inference": "PART_ORIGIN"}]},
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
