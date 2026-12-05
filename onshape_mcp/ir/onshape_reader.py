"""[bbl-patch] Read an Onshape Part Studio's feature tree into a FeatureList.

`read_features` is pure: it converts a `/features` response with no requests.
`resolve_refs` measures every EntityRef in one FeatureScript call, adding a
point + normal so the refs can be matched in another Part Studio.
"""

from __future__ import annotations

import json
import math
from typing import Any, Dict, Iterable, List, Optional, Tuple

from ..api.feature_apply import _unwrap_fsvalue
from ..api.sketch_inspect import _arc_endpoints, _line_endpoints
from ..builders.sketch_constraints import _BINARY_PAIR, _DIMENSIONED, _ENTITY_REF_ONLY
from .schema import (
    EntityRef,
    Extrude,
    FeatureList,
    PlaneRef,
    Sketch,
    SketchConstraint,
    SketchEntity,
    Unsupported,
    Variable,
)

# Deterministic IDs of Onshape's default datum planes.
DATUM_PLANES = {"JCC": "Front", "JDC": "Top", "JEC": "Right"}

SUPPORTED_CONSTRAINTS = set(_ENTITY_REF_ONLY) | set(_DIMENSIONED) | set(_BINARY_PAIR)

# Extrude options the compiler can't reproduce yet. Each maps the parameter
# to the value that means "option off".
_EXTRUDE_OFF_VALUES = {
    "hasDraft": False,
    "hasSecondDirection": False,
    "hasOffset": False,
    "startOffset": False,
    "hasExtrudeDraft": False,
}

_ROUND = 6  # decimal places kept for mm / deg values


def _r(x: float) -> float:
    v = round(float(x), _ROUND)
    return 0.0 if v == 0 else v


def _mm2(p: Tuple[float, float]) -> List[float]:
    return [_r(p[0] * 1000.0), _r(p[1] * 1000.0)]


def _deg(rad: float) -> float:
    return _r(math.degrees(rad) % 360.0)


# ---- parameter helpers ------------------------------------------------------


def _params(feature: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {
        p["parameterId"]: p
        for p in feature.get("parameters") or []
        if isinstance(p, dict) and p.get("parameterId")
    }


def _value(p: Optional[Dict[str, Any]]) -> Any:
    """Plain value of one BTMParameter-*. Quantities give their expression."""
    if p is None:
        return None
    btt = p.get("btType", "")
    if btt.startswith("BTMParameterQuantity"):
        return p.get("expression") or f"{p.get('value', 0)}"
    if btt.startswith("BTMParameterQueryList"):
        return _query_ids(p)
    return p.get("value")


def _query_ids(p: Dict[str, Any]) -> List[str]:
    ids: List[str] = []
    for q in p.get("queries") or []:
        ids.extend(q.get("deterministicIds") or [])
    return ids


def _compact_params(feature: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for pid, p in _params(feature).items():
        try:
            v = _value(p)
            json.dumps(v)
        except (TypeError, ValueError):
            v = p.get("btType")
        out[pid] = v
    return out


# ---- sketches ---------------------------------------------------------------


def _sketch_entity(e: Dict[str, Any]) -> Tuple[Optional[SketchEntity], Optional[str]]:
    """Convert one sketch entity. Returns (entity, None) or (None, reason)."""
    eid = e.get("entityId") or ""
    btt = e.get("btType", "")
    geom = e.get("geometry") or {}
    gtype = geom.get("btType", "")
    cons = bool(e.get("isConstruction"))

    if btt.startswith("BTMSketchPoint"):
        return SketchEntity(
            type="point", id=eid, construction=cons,
            at=[_r(float(e.get("x", 0.0)) * 1000), _r(float(e.get("y", 0.0)) * 1000)],
        ), None

    if gtype.startswith("BTCurveGeometryLine"):
        start, end, _ = _line_endpoints(
            geom, float(e.get("startParam", 0.0)), float(e.get("endParam", 0.0))
        )
        return SketchEntity(type="line", id=eid, construction=cons, start=_mm2(start), end=_mm2(end)), None

    if gtype.startswith("BTCurveGeometryCircle"):
        sp, ep = float(e.get("startParam", 0.0)), float(e.get("endParam", 0.0))
        start, end, r, sweep, center = _arc_endpoints(geom, sp, ep)
        if btt.startswith("BTMSketchCurve-") or abs(sweep - 2 * math.pi) < 1e-9:
            return SketchEntity(
                type="circle", id=eid, construction=cons,
                center=_mm2(center), radius=_r(r * 1000),
            ), None
        a_start = math.atan2(start[1] - center[1], start[0] - center[0])
        a_end = math.atan2(end[1] - center[1], end[0] - center[0])
        clockwise = bool(geom.get("clockwise", False))
        if clockwise:  # CCW arc runs from the source's end to its start
            a_start, a_end = a_end, a_start
        return SketchEntity(
            type="arc", id=eid, construction=cons,
            center=_mm2(center), radius=_r(r * 1000),
            start_angle=_deg(a_start), end_angle=_deg(a_end),
            short_arc=False, reversed=clockwise or None,
        ), None

    if gtype.startswith("BTCurveGeometryControlPointSpline"):
        flat = geom.get("controlPoints") or []
        if geom.get("isRational") or geom.get("isPeriodic"):
            return None, f"{eid}: rational or periodic spline"
        cps = [[_r(flat[i] * 1000), _r(flat[i + 1] * 1000)] for i in range(0, len(flat) - 1, 2)]
        return SketchEntity(
            type="spline", id=eid, construction=cons,
            control_points=cps, degree=int(geom.get("degree", 3)),
            knots=[float(k) for k in geom.get("knots") or []] or None,
        ), None

    return None, f"{eid}: {gtype or btt} not supported"


def _sketch_constraint(
    c: Dict[str, Any],
) -> Tuple[Optional[SketchConstraint], Optional[str]]:
    ctype = c.get("constraintType", "")
    if ctype not in SUPPORTED_CONSTRAINTS:
        return None, f"{ctype} constraint {c.get('entityId') or ''}".strip()
    pm = _params(c)
    refs = [pm[k]["value"] for k in ("localFirst", "localSecond") if k in pm and pm[k].get("value")]
    external = [
        EntityRef(ids=_query_ids(pm[k]))
        for k in ("externalFirst", "externalSecond")
        if k in pm and _query_ids(pm[k])
    ]
    value = None
    if ctype in _DIMENSIONED:
        q = pm.get("angle") if ctype == "ANGLE" else pm.get("length")
        value = _value(q)
    direction = None
    if ctype == "DISTANCE" and pm.get("direction"):
        d = pm["direction"].get("value")
        direction = d if d in ("MINIMUM", "HORIZONTAL", "VERTICAL") else None
    return SketchConstraint(
        type=ctype, id=c.get("entityId") or None, entities=refs,
        value=value, direction=direction, external=external,
    ), None


def _plane_ref(feature: Dict[str, Any]) -> PlaneRef:
    ids = _query_ids(_params(feature).get("sketchPlane") or {})
    if len(ids) == 1 and ids[0] in DATUM_PLANES:
        return PlaneRef(datum=DATUM_PLANES[ids[0]])
    return PlaneRef(face=EntityRef(ids=ids, kind="face"))


def _read_sketch(f: Dict[str, Any], warnings: List[str]):
    fid, name = f.get("featureId", ""), f.get("name", "")
    entities, bad = [], []
    for e in f.get("entities") or []:
        ent, why = _sketch_entity(e)
        if ent is None:
            bad.append(why)
        else:
            entities.append(ent)
    if bad:
        return Unsupported(
            id=fid, name=name, suppressed=bool(f.get("suppressed")),
            feature_type="newSketch",
            reason="sketch has entities the format can't hold: " + "; ".join(bad),
        )
    constraints = []
    for c in f.get("constraints") or []:
        con, why = _sketch_constraint(c)
        if con is None:
            warnings.append(
                f"sketch {name!r} ({fid}): dropped {why}; geometry keeps its solved position"
            )
        else:
            constraints.append(con)
    return Sketch(
        id=fid, name=name, suppressed=bool(f.get("suppressed")),
        plane=_plane_ref(f), entities=entities, constraints=constraints,
    )


# ---- extrude / variable -----------------------------------------------------


def _read_extrude(f: Dict[str, Any]):
    fid, name = f.get("featureId", ""), f.get("name", "")
    pm = _params(f)
    sup = bool(f.get("suppressed"))

    def unsupported(reason: str) -> Unsupported:
        return Unsupported(
            id=fid, name=name, suppressed=sup, feature_type="extrude",
            reason=reason, params=_compact_params(f),
        )

    body = _value(pm.get("bodyType"))
    if body not in (None, "SOLID"):
        return unsupported(f"bodyType {body}")
    end = _value(pm.get("endBound"))
    if end not in (None, "BLIND"):
        return unsupported(f"endBound {end}")
    for pid, off in _EXTRUDE_OFF_VALUES.items():
        if pid in pm and _value(pm[pid]) not in (off, None):
            return unsupported(f"{pid} is on")

    queries = (pm.get("entities") or {}).get("queries") or []
    sketch_ids = {
        q.get("featureId") for q in queries
        if q.get("btType", "").startswith("BTMIndividualSketchRegionQuery") and q.get("featureId")
    }
    if len(queries) != 1 or len(sketch_ids) != 1:
        return unsupported("extrudes picked regions or faces, not one whole sketch")

    scope = None
    if "defaultScope" in pm and _value(pm["defaultScope"]) is False:
        scope = [EntityRef(ids=[i], kind="body") for i in _query_ids(pm.get("booleanScope") or {})]

    return Extrude(
        id=fid, name=name, suppressed=sup,
        sketch=sketch_ids.pop(),
        operation=_value(pm.get("operationType")) or "NEW",
        end_type="SYMMETRIC" if _value(pm.get("symmetric")) else "BLIND",
        depth=_value(pm.get("depth")) or "0 mm",
        opposite_direction=bool(_value(pm.get("oppositeDirection"))),
        boolean_scope=scope,
    )


_VARIABLE_VALUE_PARAM = {
    "LENGTH": "lengthValue",
    "ANGLE": "angleValue",
    "NUMBER": "numberValue",
    "ANY": "anyValue",
}


def _read_variable(f: Dict[str, Any]):
    pm = _params(f)
    vtype = _value(pm.get("variableType")) or "LENGTH"
    expr = _value(pm.get(_VARIABLE_VALUE_PARAM.get(vtype, "lengthValue")))
    if vtype not in _VARIABLE_VALUE_PARAM or expr is None:
        return Unsupported(
            id=f.get("featureId", ""), name=f.get("name", ""),
            suppressed=bool(f.get("suppressed")), feature_type="assignVariable",
            reason=f"variable type {vtype} without a readable value",
            params=_compact_params(f),
        )
    return Variable(
        id=f.get("featureId", ""), name=f.get("name", ""),
        suppressed=bool(f.get("suppressed")),
        variable=_value(pm.get("name")) or "",
        variable_type=vtype, expression=str(expr),
        description=_value(pm.get("description")) or None,
    )


# ---- entry points -----------------------------------------------------------


def read_features(features_doc: Dict[str, Any], *, source: Optional[Dict[str, Any]] = None) -> FeatureList:
    """Convert a Part Studio `/features` response into a FeatureList."""
    warnings: List[str] = []
    out = []
    states = features_doc.get("featureStates") or {}
    for f in features_doc.get("features") or []:
        btt = f.get("btType", "")
        ftype = f.get("featureType", "")
        if btt.startswith("BTMSketch"):
            feat = _read_sketch(f, warnings)
        elif ftype == "extrude":
            feat = _read_extrude(f)
        elif ftype == "assignVariable":
            feat = _read_variable(f)
        else:
            feat = Unsupported(
                id=f.get("featureId", ""), name=f.get("name", ""),
                suppressed=bool(f.get("suppressed")), feature_type=ftype or btt,
                reason="feature type not in the format yet",
                params=_compact_params(f),
            )
        status = (states.get(f.get("featureId", "")) or {}).get("featureStatus")
        if status and status not in ("OK", "INFO"):
            warnings.append(f"feature {feat.name!r} ({feat.id}) has status {status} in the source")
        out.append(feat)
    unsupported = [f for f in out if f.type == "unsupported"]
    if unsupported:
        warnings.append(
            f"{len(unsupported)} feature(s) can't be replayed yet: "
            + ", ".join(f"{f.name!r} ({f.feature_type})" for f in unsupported)
        )
    return FeatureList(source={"kind": "onshape", **(source or {})}, features=out, warnings=warnings)


def iter_refs(fl: FeatureList) -> Iterable[EntityRef]:
    """EntityRefs measured by entity ID: external constraint refs and boolean
    scopes. Sketch faces are covered by the sketch frame instead."""
    for f in fl.features:
        if f.type == "sketch":
            for c in f.constraints:
                yield from c.external
        elif f.type == "extrude" and f.boolean_scope:
            yield from f.boolean_scope


# One FeatureScript call measures, at the final state of the Part Studio:
# - each face-placed sketch's own frame (origin, normal, x), read from its
#   sketch entities, which survive later features that change the face;
# - each referenced entity by transient ID: kind, a point on it (closest
#   point to its centroid, so faces with holes work) and a face's normal.
# Each item is measured on its own; a failure marks only that item missing.
_RESOLVE_FS = """
function(context is Context, queries) {
    var sketches = {};
    for (var fid in %s) {
        sketches[fid] = "missing";
        try silent {
            var pl = evOwnerSketchPlane(context, {
                "entity" : qNthElement(qCreatedBy(makeId(fid), EntityType.VERTEX), 0)
            });
            sketches[fid] = {
                "origin" : [pl.origin[0] / millimeter, pl.origin[1] / millimeter, pl.origin[2] / millimeter],
                "normal" : [pl.normal[0], pl.normal[1], pl.normal[2]],
                "x" : [pl.x[0], pl.x[1], pl.x[2]]
            };
        }
    }
    var entities = {};
    for (var id in %s) {
        entities[id] = "missing";
        try silent {
            var q = qTransient(id);
            if (size(evaluateQuery(context, q)) > 0) {
                var kind = "body";
                if (size(evaluateQuery(context, qEntityFilter(q, EntityType.FACE))) > 0) kind = "face";
                else if (size(evaluateQuery(context, qEntityFilter(q, EntityType.EDGE))) > 0) kind = "edge";
                else if (size(evaluateQuery(context, qEntityFilter(q, EntityType.VERTEX))) > 0) kind = "vertex";
                var c = evApproximateCentroid(context, { "entities" : q });
                var d = evDistance(context, { "side0" : q, "side1" : c });
                var p = d.sides[0].point;
                var rec = { "kind" : kind, "point" : [p[0] / millimeter, p[1] / millimeter, p[2] / millimeter] };
                if (kind == "face") {
                    var n = evFaceTangentPlane(context, { "face" : q, "parameter" : d.sides[0].parameter }).normal;
                    rec["normal"] = [n[0], n[1], n[2]];
                }
                entities[id] = rec;
            }
        }
    }
    return { "sketches" : sketches, "entities" : entities };
}
"""


def _vec(xs: Any) -> Optional[List[float]]:
    return [_r(v) for v in xs] if isinstance(xs, list) and len(xs) == 3 else None


async def resolve_refs(fl: FeatureList, featurescript: Any, document_id: str,
                       workspace_id: str, element_id: str) -> int:
    """Measure face-sketch frames and single-ID EntityRefs in one request.

    Returns how many items were measured. Entities are measured at the final
    state of the Part Studio, so one a later feature consumed stays unresolved.
    """
    face_sketches = [f for f in fl.features if f.type == "sketch" and f.plane.face is not None]
    refs = [r for r in iter_refs(fl) if len(r.ids) == 1]
    sketch_ids = [f.id for f in face_sketches]
    ids = sorted({r.ids[0] for r in refs})
    if not sketch_ids and not ids:
        return 0
    resp = await featurescript.evaluate(
        document_id, workspace_id, element_id,
        _RESOLVE_FS % (json.dumps(sketch_ids), json.dumps(ids)),
    )
    data = _unwrap_fsvalue((resp or {}).get("result"))
    if not isinstance(data, dict):
        errors = [n.get("message", "") for n in (resp or {}).get("notices") or []
                  if n.get("level") == "ERROR"]
        fl.warnings.append("geometry measurement failed: " + ("; ".join(errors) or "no result"))
        return 0

    done = 0
    frames = data.get("sketches") or {}
    unmeasured = []
    for f in face_sketches:
        rec = frames.get(f.id)
        if not isinstance(rec, dict):
            unmeasured.append(f"sketch {f.name!r} ({f.id})")
            continue
        f.plane.origin_mm = _vec(rec.get("origin"))
        f.plane.normal = _vec(rec.get("normal"))
        f.plane.x_dir = _vec(rec.get("x"))
        done += 1

    ents = data.get("entities") or {}
    for r in refs:
        rec = ents.get(r.ids[0])
        if not isinstance(rec, dict):
            unmeasured.append(r.ids[0])
            continue
        r.kind = rec.get("kind") or r.kind
        r.point_mm = _vec(rec.get("point"))
        r.normal = _vec(rec.get("normal"))
        r.resolved = r.point_mm is not None
        done += int(r.resolved)

    if unmeasured:
        fl.warnings.append(
            "could not measure (consumed by later features?): " + ", ".join(sorted(set(unmeasured)))
        )
    multi = [r for r in iter_refs(fl) if len(r.ids) > 1]
    if multi:
        fl.warnings.append(f"{len(multi)} multi-entity ref(s) left unresolved")
    return done
