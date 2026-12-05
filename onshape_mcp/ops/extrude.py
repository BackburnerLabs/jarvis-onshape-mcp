"""[bbl-patch] Extrude operation, extracted from the create_extrude tool handler.

Split in two so batch callers can skip requests:
- `plan_extrude` is pure: it validates arguments, applies the REMOVE-on-face
  direction default and returns the feature payload plus notes.
- `create_extrude` resolves whether the sketch sits on a picked face (one
  get_features request, skipped when the caller already knows) and applies.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from ..api.feature_apply import apply_feature_and_check
from ..builders.extrude import ExtrudeBuilder, ExtrudeEndType, ExtrudeType
from . import OpResult

# Deterministic IDs of the default Front / Top / Right planes.
STANDARD_PLANE_IDS = frozenset({"JCC", "JDC", "JEC"})


def parse_operation_type(raw: str) -> ExtrudeType:
    try:
        return ExtrudeType[raw]
    except KeyError:
        raise ValueError(
            f"Invalid operationType {raw!r}; must be NEW | ADD | REMOVE | INTERSECT"
        ) from None


def parse_end_type(raw: str) -> ExtrudeEndType:
    try:
        return ExtrudeEndType[raw]
    except KeyError:
        raise ValueError(
            f"Invalid endType {raw!r}; must be BLIND | SYMMETRIC"
        ) from None


async def sketch_is_on_face(
    partstudio: Any,
    document_id: str,
    workspace_id: str,
    element_id: str,
    sketch_feature_id: str,
) -> bool:
    """Return True if the sketch was placed on a picked face rather than a
    default Front/Top/Right plane.

    Reads the sketch's `sketchPlane` query and checks its deterministic IDs.
    Returns False on any lookup or shape error so callers fall back to the
    plain behavior rather than crash.
    """
    try:
        feats = await partstudio.get_features(document_id, workspace_id, element_id)
        sketch = next(
            (
                f for f in feats.get("features", []) or []
                if f.get("featureId") == sketch_feature_id
            ),
            None,
        )
        if not sketch:
            return False
        for p in sketch.get("parameters", []) or []:
            if p.get("parameterId") != "sketchPlane":
                continue
            for q in p.get("queries") or []:
                for ent_id in q.get("deterministicIds") or []:
                    if ent_id and ent_id not in STANDARD_PLANE_IDS:
                        return True
        return False
    except Exception:  # noqa: BLE001
        return False


def resolve_opposite_direction(
    op_type: ExtrudeType,
    opposite_direction: Optional[bool],
    force_opposite_direction: Optional[bool],
    sketch_on_face: Optional[bool],
) -> Tuple[bool, List[str]]:
    """Pick the extrude direction and explain any automatic choice.

    A REMOVE extrude sketched on a picked face cuts away from the face by
    default, into air, and Onshape only reports `INFO: nothing to cut`. So
    REMOVE on a face defaults to cutting into the material, unless the caller
    forces a direction. `opposite_direction` of None and False are treated the
    same, because MCP clients may fill schema defaults before dispatch.
    """
    opp = bool(opposite_direction) if opposite_direction is not None else False
    notes: List[str] = []
    if op_type == ExtrudeType.REMOVE and force_opposite_direction is None:
        if sketch_on_face:
            opp = True
            notes.append(
                "auto-set oppositeDirection=true because this REMOVE "
                "extrude is sketched on a picked face — cutting INTO "
                "the material, not out into air. Pass "
                "`forceOppositeDirection: false` to override and "
                "extrude away from the face (e.g. cutting through "
                "from underneath)."
            )
    elif force_opposite_direction is not None:
        opp = bool(force_opposite_direction)
        notes.append(
            f"forceOppositeDirection={bool(force_opposite_direction)} honored explicitly; "
            "auto-detect skipped. Only use this when you need the non-default "
            "direction on a REMOVE-on-face cut."
        )
    return opp, notes


def needs_face_lookup(
    op_type: ExtrudeType,
    force_opposite_direction: Optional[bool],
    sketch_on_face: Optional[bool],
) -> bool:
    """True when the direction default depends on a sketch-plane lookup."""
    return (
        op_type == ExtrudeType.REMOVE
        and force_opposite_direction is None
        and sketch_on_face is None
    )


def plan_extrude(
    *,
    sketch_feature_id: str,
    depth: float,
    operation_type: str = "NEW",
    end_type: str = "BLIND",
    name: str = "Extrude",
    variable_depth: Optional[str] = None,
    opposite_direction: Optional[bool] = None,
    force_opposite_direction: Optional[bool] = None,
    sketch_on_face: Optional[bool] = None,
) -> Tuple[Dict[str, Any], List[str]]:
    """Validate arguments and build the extrude payload. Makes no requests.

    `sketch_on_face` only matters for REMOVE without a forced direction; pass
    None there and the cut keeps the plain direction.
    """
    op_type = parse_operation_type(operation_type)
    end = parse_end_type(end_type)
    opp, notes = resolve_opposite_direction(
        op_type, opposite_direction, force_opposite_direction, sketch_on_face
    )
    builder = ExtrudeBuilder(
        name=name,
        sketch_feature_id=sketch_feature_id,
        operation_type=op_type,
        opposite_direction=opp,
        end_type=end,
    )
    builder.set_depth(depth, variable_name=variable_depth)
    return builder.build(), notes


async def create_extrude(
    client: Any,
    partstudio: Any,
    document_id: str,
    workspace_id: str,
    element_id: str,
    *,
    sketch_feature_id: str,
    depth: float,
    operation_type: str = "NEW",
    end_type: str = "BLIND",
    name: str = "Extrude",
    variable_depth: Optional[str] = None,
    opposite_direction: Optional[bool] = None,
    force_opposite_direction: Optional[bool] = None,
    sketch_on_face: Optional[bool] = None,
    track_changes: bool = True,
) -> OpResult:
    """Create a native extrude and return its status, change diff and notes.

    Pass `sketch_on_face` when the caller already knows where the sketch sits;
    otherwise a REMOVE without a forced direction looks it up (one request).
    Raises ValueError for invalid operationType / endType.
    """
    op_type = parse_operation_type(operation_type)
    parse_end_type(end_type)  # fail on a bad endType before spending a request
    if needs_face_lookup(op_type, force_opposite_direction, sketch_on_face):
        sketch_on_face = await sketch_is_on_face(
            partstudio, document_id, workspace_id, element_id, sketch_feature_id
        )
    payload, notes = plan_extrude(
        sketch_feature_id=sketch_feature_id,
        depth=depth,
        operation_type=operation_type,
        end_type=end_type,
        name=name,
        variable_depth=variable_depth,
        opposite_direction=opposite_direction,
        force_opposite_direction=force_opposite_direction,
        sketch_on_face=sketch_on_face,
    )
    result = await apply_feature_and_check(
        client,
        document_id,
        workspace_id,
        element_id,
        payload,
        track_changes=track_changes,
    )
    return OpResult(result=result, notes=notes)
