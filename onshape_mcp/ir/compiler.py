"""[bbl-patch] Replay a FeatureList into a Part Studio as native features.

`plan` is pure: it lists each step, the requests it will cost and anything
that blocks replay. `FeatureListCompiler.apply` creates the features in order,
one request each, plus one matching request for a feature that sits on or
picks model geometry. Progress goes into a `CompileState` (source feature id ->
new feature id) so a stopped run resumes where it left off.

Unsupported features and unmeasured references block replay up front: the
compiler never skips a feature silently.

`diff` / `FeatureListCompiler.sync` update a Part Studio built earlier from
the same list: the state also keeps a fingerprint of each applied feature, so
the diff costs no requests. Changed features are updated in place (feature and
sketch entity IDs are kept, so downstream references survive), removed ones
are deleted and new ones appended.
"""

from __future__ import annotations

import hashlib
import json
import math
from urllib.parse import quote
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from ..api.feature_apply import _unwrap_fsvalue, apply_feature_and_check
from ..builders.native_feature import build_native_feature
from ..builders.sketch import SketchBuilder, SketchPlane
from ..builders.sketch_constraints import _ref_param, serialize
from ..ops.extrude import plan_extrude
from . import check as geometry_check
from .onshape_reader import feature_refs
from .schema import EntityRef, FeatureList, NativeParam, Sketch, SketchConstraint, SketchEntity

DATUM_IDS = {"Front": "JCC", "Top": "JDC", "Right": "JEC"}
_DATUM_ENUM = {"Front": SketchPlane.FRONT, "Top": SketchPlane.TOP, "Right": SketchPlane.RIGHT}


class CompileError(Exception):
    """A feature can't be built; replay stops here."""


# ---- state ------------------------------------------------------------------


@dataclass
class CompileState:
    id_map: Dict[str, str] = field(default_factory=dict)
    done: List[str] = field(default_factory=list)
    # [bbl-patch] source id -> fingerprint of the feature as applied (for diff)
    applied: Dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {"id_map": self.id_map, "done": self.done, "applied": self.applied}

    @classmethod
    def from_dict(cls, d: Optional[Dict[str, Any]]) -> "CompileState":
        d = d or {}
        return cls(id_map=dict(d.get("id_map") or {}), done=list(d.get("done") or []),
                   applied=dict(d.get("applied") or {}))

    def forget(self, src_id: str) -> None:
        self.id_map.pop(src_id, None)
        self.applied.pop(src_id, None)
        if src_id in self.done:
            self.done.remove(src_id)

    @classmethod
    def load(cls, path: str) -> "CompileState":
        try:
            with open(path, encoding="utf-8") as fh:
                return cls.from_dict(json.load(fh))
        except FileNotFoundError:
            return cls()

    def save(self, path: str) -> None:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(self.to_dict(), fh, indent=2)


# ---- plan -------------------------------------------------------------------


def _needs_match(f: Any) -> bool:
    if f.type == "sketch" and f.plane.face is not None:
        return True
    return any(not r.default for r in feature_refs(f))


def _blockers(f: Any) -> List[str]:
    if f.type == "unsupported":
        return [f"{f.feature_type}: {f.reason}"]
    out = []
    if f.type == "sketch" and f.plane.face is not None and not (f.plane.origin_mm and f.plane.normal and f.plane.x_dir):
        out.append("sketch plane frame was not measured")
    for r in feature_refs(f):
        if r.default:
            continue
        if len(r.ids) > 1 and r.point_mm is None:
            out.append(f"multi-entity ref {r.ids} not measured")
        elif r.point_mm is None:
            out.append(f"ref {r.ids} not measured")
    return out


def plan(fl: FeatureList, *, track_changes: bool = False, verify: bool = True,
         state: Optional[CompileState] = None) -> Dict[str, Any]:
    """Steps, request estimate and blockers. Makes no requests."""
    done = set((state or CompileState()).done)
    steps, blocked, total = [], [], 0
    for f in fl.features:
        if f.id in done:
            continue
        reqs = 1 + (1 if _needs_match(f) else 0) + (2 if track_changes else 0)
        why = _blockers(f)
        steps.append({
            "id": f.id, "name": f.name, "type": f.type,
            "feature_type": getattr(f, "feature_type", f.type),
            "requests": reqs, **({"blocked": why} if why else {}),
        })
        if why:
            blocked.append({"id": f.id, "name": f.name, "reasons": why})
        total += reqs
    if verify and fl.check:
        total += 1
    return {
        "ok": not blocked,
        "steps": steps,
        "requests": total,
        "already_done": len(done),
        "blocked": blocked,
    }


# ---- diff (update mode) -----------------------------------------------------


def fingerprint(f: Any) -> str:
    """Stable hash of a feature's content, for spotting edits between lists."""
    doc = json.dumps(f.model_dump(mode="json", exclude_none=True), sort_keys=True)
    return hashlib.sha1(doc.encode("utf-8")).hexdigest()


def diff(fl: FeatureList, state: CompileState) -> Dict[str, Any]:
    """Compare a list with what was applied before. Makes no requests.

    Each feature is unchanged, changed (updated in place, 1 request, +1 when it
    picks geometry), new (appended, same cost) or removed (deleted, 1 request).
    New features can only follow every existing one, and existing features
    must keep their order: Onshape adds features at the end of the tree.
    """
    done = list(state.done)
    present = {f.id for f in fl.features}
    rows: List[Dict[str, Any]] = []
    blocked: List[Dict[str, Any]] = []
    total = 1  # one get_features to locate and check the target features
    last_existing = max((i for i, f in enumerate(fl.features) if f.id in state.id_map), default=-1)
    order = [f.id for f in fl.features if f.id in state.id_map]
    kept = [fid for fid in done if fid in present]
    if order != kept:
        blocked.append({"id": None, "name": None,
                        "reasons": ["existing features were reordered; reordering isn't supported"]})
    for i, f in enumerate(fl.features):
        row: Dict[str, Any] = {"id": f.id, "name": f.name, "type": f.type}
        if f.id in state.id_map:
            old = state.applied.get(f.id)
            if old == fingerprint(f):
                row["status"] = "unchanged"
                rows.append(row)
                continue
            row["status"] = "changed"
            if old is None:
                row["note"] = "no fingerprint from the earlier run; updated to be safe"
        else:
            row["status"] = "new"
            if i < last_existing:
                why = ["inserted before existing features; only appending is supported"]
                row["blocked"] = why
                blocked.append({"id": f.id, "name": f.name, "reasons": why})
        why = _blockers(f)
        if why:
            row["blocked"] = row.get("blocked", []) + why
            blocked.append({"id": f.id, "name": f.name, "reasons": why})
        row["requests"] = 1 + (1 if _needs_match(f) else 0)
        total += row["requests"]
        rows.append(row)
    removed = [{"id": fid, "target_id": state.id_map[fid], "status": "removed", "requests": 1}
               for fid in done if fid not in present and fid in state.id_map]
    total += len(removed)
    counts = {k: sum(1 for r in rows if r["status"] == k) for k in ("unchanged", "changed", "new")}
    counts["removed"] = len(removed)
    if fl.check:
        total += 1
    return {"ok": not blocked, "counts": counts, "features": rows, "removed": removed,
            "requests": total, "blocked": blocked}


# ---- sketch-frame transform -------------------------------------------------


def _cross(a, b):
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b))


@dataclass
class FrameMap:
    """Maps 2D coords in a source sketch frame to a target frame on the same plane."""

    src_o: List[float]
    src_x: List[float]
    src_y: List[float]
    dst_o: List[float]
    dst_x: List[float]
    dst_y: List[float]

    @classmethod
    def between(cls, src: Tuple[List[float], List[float], List[float]],
                dst: Tuple[List[float], List[float], List[float]]) -> "FrameMap":
        (so, sn, sx), (do, dn, dx) = src, dst
        return cls(so, sx, _cross(sn, sx), do, dx, _cross(dn, dx))

    def point(self, p: List[float]) -> List[float]:
        w = [self.src_o[i] + p[0] * self.src_x[i] + p[1] * self.src_y[i] for i in range(3)]
        d = [w[i] - self.dst_o[i] for i in range(3)]
        return [round(_dot(d, self.dst_x), 9), round(_dot(d, self.dst_y), 9)]

    @property
    def angle_deg(self) -> float:
        return math.degrees(math.atan2(_dot(self.src_x, self.dst_y), _dot(self.src_x, self.dst_x)))

    def is_identity(self, tol: float = 1e-9) -> bool:
        return abs(self.angle_deg) < 1e-7 and all(abs(c) < tol for c in self.point([0.0, 0.0]))


def transform_sketch(entities: List[SketchEntity], constraints: List[SketchConstraint],
                     fm: FrameMap) -> Tuple[List[SketchEntity], List[SketchConstraint], List[str]]:
    """Re-express a sketch in another frame on the same plane."""
    notes: List[str] = []
    ang = fm.angle_deg
    out_e = []
    for e in entities:
        d = e.model_copy(deep=True)
        for attr in ("start", "end", "center", "at"):
            v = getattr(d, attr)
            if v is not None:
                setattr(d, attr, fm.point(v))
        if d.control_points:
            d.control_points = [fm.point(p) for p in d.control_points]
        if d.start_angle is not None:
            d.start_angle = round((d.start_angle + ang) % 360.0, 9)
        if d.end_angle is not None:
            d.end_angle = round((d.end_angle + ang) % 360.0, 9)
        out_e.append(d)

    quarter = ang / 90.0
    k = round(quarter)
    axis_ok = abs(quarter - k) < 1e-6
    swap = axis_ok and k % 2 == 1
    flip_hv = {"HORIZONTAL": "VERTICAL", "VERTICAL": "HORIZONTAL"}
    out_c = []
    for c in constraints:
        hv = c.type in flip_hv or (c.type == "DISTANCE" and c.direction in flip_hv)
        if hv and not axis_ok:
            notes.append(f"dropped {c.type} {c.id or ''} (sketch frame turned {ang:.3f} deg)".replace("  ", " "))
            continue
        d = c.model_copy(deep=True)
        if hv and swap:
            if d.type in flip_hv:
                d.type = flip_hv[d.type]
            else:
                d.direction = flip_hv[d.direction]
        out_c.append(d)
    return out_e, out_c, notes


# ---- target matching ----------------------------------------------------------

_MATCH_FS = """
function(context is Context, queries) {
    var P = %s;
    var R = %s;
    var out = { "plane" : "none", "refs" : {} };
    if (P != "none") {
        out.plane = "missing";
        var n = vector(P.normal);
        var o = vector(P.origin) * millimeter;
        var cands = evaluateQuery(context, qSketchFilter(qCoincidesWithPlane(qEverything(EntityType.FACE), plane(o, n)), SketchObject.NO));
        var bestScore = 0;
        for (var f in cands) {
            var pl = evPlane(context, { "face" : f });
            if (dot(pl.normal, n) < 0.9999) continue;
            // A sketch on a face takes the face plane's x axis and puts its
            // origin at the world origin projected onto the plane.
            var so = dot(pl.origin, pl.normal) * pl.normal;
            var score = 1;
            if (dot(pl.x, vector(P.x)) > 0.9999999) score = 2;
            if (score > bestScore) {
                bestScore = score;
                out.plane = {
                    "id" : transientQueriesToStrings(f),
                    "origin" : [so[0] / millimeter, so[1] / millimeter, so[2] / millimeter],
                    "normal" : [pl.normal[0], pl.normal[1], pl.normal[2]],
                    "x" : [pl.x[0], pl.x[1], pl.x[2]]
                };
            }
        }
    }
    for (var r in R) {
        out.refs[r.key] = "missing";
        try silent {
            var t = EntityType.BODY;
            if (r.kind == "face") t = EntityType.FACE;
            else if (r.kind == "edge") t = EntityType.EDGE;
            else if (r.kind == "vertex") t = EntityType.VERTEX;
            var p = vector(r.point) * millimeter;
            var q = qContainsPoint(qEverything(t), p);
            q = qSketchFilter(q, r.sketch ? SketchObject.YES : SketchObject.NO);
            if (r.kind == "body") q = qBodyType(q, BodyType.SOLID);
            var hits = [];
            for (var e in evaluateQuery(context, q)) {
                if (r.normal != "none") {
                    var d = evDistance(context, { "side0" : e, "side1" : p });
                    var nn = evFaceTangentPlane(context, { "face" : e, "parameter" : d.sides[0].parameter }).normal;
                    if (dot(nn, vector(r.normal)) < 0.999) continue;
                }
                hits = append(hits, e);
            }
            if (size(hits) == 1) out.refs[r.key] = transientQueriesToStrings(hits[0]);
            else if (size(hits) > 1) out.refs[r.key] = "ambiguous: " ~ size(hits) ~ " matches";
        }
    }
    return out;
}
"""


def _fs_literal(v: Any) -> str:
    """JSON is valid FeatureScript for maps/arrays/strings/numbers/booleans."""
    return json.dumps(v)


# ---- compiler ---------------------------------------------------------------


class FeatureListCompiler:
    def __init__(self, client: Any, featurescript: Any, document_id: str, workspace_id: str,
                 element_id: str, *, track_changes: bool = False,
                 state: Optional[CompileState] = None, state_path: Optional[str] = None):
        self.client = client
        self.fs = featurescript
        self.d, self.w, self.e = document_id, workspace_id, element_id
        self.track_changes = track_changes
        self.state = state or CompileState()
        self.state_path = state_path
        self.requests = 0
        self._rollback = -1  # [bbl-patch] match geometry before this target index (sync)

    # -- helpers --

    def _map_feature(self, fid: Optional[str]) -> Optional[str]:
        if fid is None:
            return None
        return self.state.id_map.get(fid, fid)

    async def _match(self, f: Any) -> Tuple[Optional[Dict[str, Any]], Dict[str, str]]:
        """One request: the target face for a face sketch and IDs for picked refs."""
        plane_spec: Any = "none"
        if f.type == "sketch" and f.plane.face is not None:
            plane_spec = {"origin": f.plane.origin_mm, "normal": f.plane.normal, "x": f.plane.x_dir}
        refs = [r for r in feature_refs(f) if not r.default]
        specs = []
        for i, r in enumerate(refs):
            specs.append({
                "key": str(i), "kind": r.kind or "body", "point": r.point_mm,
                "normal": r.normal if (r.kind == "face" and r.normal) else "none",
                "sketch": bool(r.in_sketch),
            })
        if plane_spec == "none" and not specs:
            return None, {}
        script = _MATCH_FS % (_fs_literal(plane_spec), _fs_literal(specs))
        if self._rollback >= 0:
            resp = await self.fs.evaluate(self.d, self.w, self.e, script,
                                          rollback_bar_index=self._rollback)
        else:
            resp = await self.fs.evaluate(self.d, self.w, self.e, script)
        self.requests += 1
        data = _unwrap_fsvalue((resp or {}).get("result"))
        if not isinstance(data, dict):
            errs = "; ".join(n.get("message", "") for n in (resp or {}).get("notices") or []
                             if n.get("level") == "ERROR")
            raise CompileError(f"matching geometry failed: {errs or 'no result'}")
        plane = data.get("plane")
        if plane_spec != "none" and not isinstance(plane, dict):
            raise CompileError("no face in the target lies on this sketch's plane")
        ids: Dict[int, str] = {}
        problems = []
        for i, r in enumerate(refs):
            got = (data.get("refs") or {}).get(str(i))
            if isinstance(got, str) and got and got != "missing" and not got.startswith("ambiguous"):
                ids[id(r)] = got
            else:
                problems.append(f"{r.kind} at {r.point_mm} mm: {got or 'missing'}")
        if problems:
            raise CompileError("could not match picked geometry: " + "; ".join(problems))
        return (plane if isinstance(plane, dict) else None), ids

    def _ref_ids(self, refs: List[EntityRef], matched: Dict[int, str]) -> List[str]:
        out = []
        for r in refs:
            out.extend(r.ids if r.default else [matched[id(r)]])
        return out

    # -- per feature payloads --

    async def _sketch_payload(self, f: Sketch) -> Tuple[Dict[str, Any], List[str]]:
        notes: List[str] = []
        entities, constraints = f.entities, f.constraints
        matched: Dict[int, str] = {}
        if f.plane.datum:
            plane_id = DATUM_IDS[f.plane.datum]
            enum = _DATUM_ENUM[f.plane.datum]
            if any(not r.default for c in constraints for r in c.external):
                _, matched = await self._match(f)
        else:
            plane, matched = await self._match(f)
            plane_id, enum = plane["id"], SketchPlane.FRONT
            fm = FrameMap.between(
                (f.plane.origin_mm, f.plane.normal, f.plane.x_dir),
                (plane["origin"], plane["normal"], plane["x"]),
            )
            if not fm.is_identity():
                entities, constraints, tnotes = transform_sketch(entities, constraints, fm)
                notes.append(f"sketch re-placed on the target face's frame (turned {fm.angle_deg:.3f} deg)")
                notes.extend(tnotes)

        builder = SketchBuilder(name=f.name, plane=enum, plane_id=plane_id)
        reversed_arcs = {e.id for e in entities if e.type == "arc" and e.reversed}
        for e in entities:
            spec = e.model_dump(exclude_none=True)
            spec.pop("reversed", None)
            builder.add_entity_spec(spec)

        def fix_ref(ref: str) -> str:
            base, _, sub = ref.rpartition(".")
            if base in reversed_arcs and sub in ("start", "end"):
                return f"{base}.{'end' if sub == 'start' else 'start'}"
            return ref

        for c in constraints:
            local = [fix_ref(r) for r in c.entities]
            if not c.external and c.slots is None:
                spec = {"type": c.type, "entities": local}
                if c.value is not None:
                    spec["value"] = c.value
                if c.direction is not None:
                    spec["direction"] = c.direction
                if c.id:
                    spec["id"] = c.id
                builder.add_constraint_spec(spec)
                continue
            ext_ids = [self._ref_ids([r], matched)[0] for r in c.external]
            slots = c.slots or (["localFirst", "localSecond"][: len(local)]
                                + ["externalFirst", "externalSecond"][: len(ext_ids)])
            wire = serialize(c.type, entities=[f"_{i}" for i in range(len(slots))],
                             value=c.value, direction=c.direction, constraint_id=c.id)
            params = [p for p in wire["parameters"] if p.get("parameterId") not in ("localFirst", "localSecond")]
            refs = local + ext_ids
            for slot, ref in zip(slots, refs):
                if slot.startswith("local"):
                    params.append(_ref_param(slot, ref))
                else:
                    params.append({
                        "btType": "BTMParameterQueryList-148", "parameterId": slot,
                        "queries": [{"btType": "BTMIndividualQuery-138", "deterministicIds": [ref]}],
                    })
            wire["parameters"] = params
            builder.constraints.append(wire)

        payload = builder.build()
        # Reference the plane by deterministic ID, whatever its length.
        for p in payload["feature"]["parameters"]:
            if p.get("parameterId") == "sketchPlane":
                p["queries"] = [{"btType": "BTMIndividualQuery-138", "deterministicIds": [plane_id]}]
        return payload, notes

    async def _extrude_payload(self, f: Any) -> Tuple[Dict[str, Any], List[str]]:
        payload, _ = plan_extrude(
            sketch_feature_id=self._map_feature(f.sketch),
            depth=f.depth, operation_type=f.operation, end_type=f.end_type, name=f.name,
            opposite_direction=f.opposite_direction,
            force_opposite_direction=f.opposite_direction,  # exact source direction, no auto-flip
        )
        if f.boolean_scope:
            _, matched = await self._match(f)
            payload["feature"]["parameters"] += [
                {"btType": "BTMParameterBoolean-144", "parameterId": "defaultScope", "value": False},
                {"btType": "BTMParameterQueryList-148", "parameterId": "booleanScope",
                 "queries": [{"btType": "BTMIndividualQuery-138",
                              "deterministicIds": self._ref_ids(f.boolean_scope, matched)}]},
            ]
        return payload, []

    def _variable_payload(self, f: Any) -> Tuple[Dict[str, Any], List[str]]:
        value_param = {"LENGTH": "lengthValue", "ANGLE": "angleValue",
                       "NUMBER": "numberValue", "ANY": "anyValue"}[f.variable_type]
        params = [
            {"id": "variableType", "type": "enum", "enumName": "VariableType", "value": f.variable_type},
            {"id": "name", "type": "string", "value": f.variable},
            {"id": value_param, "type": "quantity", "expression": f.expression},
        ]
        if f.description:
            params.append({"id": "description", "type": "string", "value": f.description})
        return build_native_feature("assignVariable", f.name, params), []

    def _native_spec(self, p: NativeParam, matched: Dict[int, str]) -> Dict[str, Any]:
        spec: Dict[str, Any] = {"id": p.id, "type": p.type}
        if p.type == "enum":
            spec.update(enumName=p.enumName, value=p.value)
        elif p.type == "quantity":
            spec["expression"] = p.expression
        elif p.type == "nullableQuantity":
            spec.update(expression=p.expression or "", isNull=bool(p.isNull))
        elif p.type in ("boolean", "string", "lookup"):
            spec["value"] = p.value
        elif p.type == "featureList":
            spec["featureIds"] = [self._map_feature(x) for x in p.feature_ids or []]
        elif p.type == "array":
            spec["items"] = [[self._native_spec(x, matched) for x in item] for item in p.items or []]
        elif p.type == "query":
            qs = []
            for q in p.queries or []:
                if q.kind == "sketch_regions":
                    qs.append({"sketchRegions": self._map_feature(q.feature),
                               "filterInnerLoops": bool(q.filter_inner_loops)})
                elif q.kind == "created_by":
                    cq: Dict[str, Any] = {"createdBy": self._map_feature(q.feature)}
                    if q.entity_type:
                        cq["entityType"] = q.entity_type
                    if q.body_type:
                        cq["bodyType"] = q.body_type
                    qs.append(cq)
                else:
                    qs.append({"deterministicIds": self._ref_ids(q.refs, matched)})
            spec["queries"] = qs
        return spec

    async def _native_payload(self, f: Any) -> Tuple[Dict[str, Any], List[str]]:
        matched: Dict[int, str] = {}
        if _needs_match(f):
            _, matched = await self._match(f)
        params = [self._native_spec(p, matched) for p in f.params]
        return build_native_feature(f.feature_type, f.name, params), []

    async def _payload(self, f: Any) -> Tuple[Dict[str, Any], List[str]]:
        if f.type == "sketch":
            return await self._sketch_payload(f)
        if f.type == "extrude":
            return await self._extrude_payload(f)
        if f.type == "variable":
            return self._variable_payload(f)
        if f.type == "native":
            return await self._native_payload(f)
        raise CompileError(f"{f.type} features can't be replayed")

    # -- run --

    async def apply(self, fl: FeatureList, *, verify: bool = True) -> Dict[str, Any]:
        p = plan(fl, track_changes=self.track_changes, verify=verify, state=self.state)
        if not p["ok"]:
            return {"ok": False, "stopped": "blocked", "plan": p, "built": [], "requests": 0}

        built: List[Dict[str, Any]] = []
        report: Dict[str, Any] = {"ok": True, "built": built}
        for f in fl.features:
            if f.id in self.state.done:
                continue
            step: Dict[str, Any] = {"id": f.id, "name": f.name, "type": f.type}
            try:
                payload, notes = await self._payload(f)
            except (CompileError, ValueError, KeyError) as exc:
                step.update(status="NOT_BUILT", error=str(exc))
                built.append(step)
                report.update(ok=False, stopped=f.id)
                break
            if f.suppressed:
                payload["feature"]["suppressed"] = True
            result = await apply_feature_and_check(
                self.client, self.d, self.w, self.e, payload, track_changes=self.track_changes,
            )
            self.requests += 1 + (2 if self.track_changes else 0)
            step.update(status=result.status, target_id=result.feature_id)
            if notes:
                step["notes"] = notes
            if result.error_message:
                step["error"] = result.error_message
            if self.track_changes and result.changes is not None:
                step["changes"] = result.changes
            built.append(step)
            if result.status in ("ERROR", "UNKNOWN") and not f.suppressed:
                report.update(ok=False, stopped=f.id)
                break
            self.state.id_map[f.id] = result.feature_id
            self.state.done.append(f.id)
            self.state.applied[f.id] = fingerprint(f)
            if self.state_path:
                self.state.save(self.state_path)

        if report["ok"] and verify and fl.check:
            actual = await geometry_check.measure(self.fs, self.d, self.w, self.e)
            self.requests += 1
            diffs = geometry_check.compare(fl.check, actual)
            report["check"] = {"expected": fl.check, "actual": actual, "match": not diffs}
            if diffs:
                report["check"]["differences"] = diffs
                report["ok"] = False
        report["requests"] = self.requests
        report["state"] = self.state.to_dict()
        return report

    # -- update an earlier replay --

    def _features_path(self) -> str:
        return f"/api/v9/partstudios/d/{self.d}/w/{self.w}/e/{self.e}/features"

    async def _verify(self, fl: FeatureList, report: Dict[str, Any]) -> None:
        actual = await geometry_check.measure(self.fs, self.d, self.w, self.e)
        self.requests += 1
        diffs = geometry_check.compare(fl.check, actual)
        report["check"] = {"expected": fl.check, "actual": actual, "match": not diffs}
        if diffs:
            report["check"]["differences"] = diffs
            report["ok"] = False

    async def sync(self, fl: FeatureList, *, verify: bool = True) -> Dict[str, Any]:
        """Bring a Part Studio built from an earlier version of `fl` up to date.

        Order: update changed features (matching geometry as it stands just
        before each one), delete removed ones, append new ones, then compare
        with the list's check. Stops at the first failure; the state is saved
        after every step, so a rerun continues.
        """
        d = diff(fl, self.state)
        if not d["ok"]:
            return {"ok": False, "stopped": "blocked", "diff": d, "steps": [], "requests": 0}
        steps: List[Dict[str, Any]] = []
        report: Dict[str, Any] = {"ok": True, "counts": d["counts"], "steps": steps}

        feats = await self.client.get(self._features_path())
        self.requests += 1
        index = {f.get("featureId"): i for i, f in enumerate((feats or {}).get("features") or [])}
        missing = [fid for fid, tid in self.state.id_map.items() if tid not in index]
        if missing:
            report.update(ok=False, stopped="missing",
                          error=f"features from the earlier run are gone from the Part Studio: {missing}")
            report["requests"] = self.requests
            return report

        rows = {r["id"]: r for r in d["features"]}
        by_id = {f.id: f for f in fl.features}

        async def run(f: Any, op: str) -> bool:
            step: Dict[str, Any] = {"id": f.id, "name": f.name, "type": f.type, "action": op}
            target = self.state.id_map.get(f.id)
            self._rollback = index.get(target, -1) if op == "update" else -1
            try:
                payload, notes = await self._payload(f)
            except (CompileError, ValueError, KeyError) as exc:
                step.update(status="NOT_BUILT", error=str(exc))
                steps.append(step)
                return False
            finally:
                self._rollback = -1
            if f.suppressed:
                payload["feature"]["suppressed"] = True
            if op == "update":
                payload["feature"]["featureId"] = target
                result = await apply_feature_and_check(
                    self.client, self.d, self.w, self.e, payload,
                    operation="update", feature_id=target, track_changes=self.track_changes,
                )
            else:
                result = await apply_feature_and_check(
                    self.client, self.d, self.w, self.e, payload, track_changes=self.track_changes,
                )
            self.requests += 1 + (2 if self.track_changes else 0)
            step.update(status=result.status, target_id=result.feature_id)
            if notes:
                step["notes"] = notes
            if result.error_message:
                step["error"] = result.error_message
            if self.track_changes and result.changes is not None:
                step["changes"] = result.changes
            steps.append(step)
            if result.status in ("ERROR", "UNKNOWN") and not f.suppressed:
                return False
            self.state.id_map[f.id] = result.feature_id or target
            if f.id not in self.state.done:
                self.state.done.append(f.id)
            self.state.applied[f.id] = fingerprint(f)
            if self.state_path:
                self.state.save(self.state_path)
            return True

        for f in fl.features:
            if rows[f.id]["status"] == "changed" and not await run(f, "update"):
                report.update(ok=False, stopped=f.id)
                break
        if report["ok"]:
            for r in reversed(d["removed"]):
                await self.client.delete(f"{self._features_path()}/featureid/{quote(r['target_id'], safe='')}")
                self.requests += 1
                steps.append({"id": r["id"], "action": "delete", "status": "DELETED",
                              "target_id": r["target_id"]})
                self.state.forget(r["id"])
                if self.state_path:
                    self.state.save(self.state_path)
        if report["ok"]:
            for f in fl.features:
                if rows[f.id]["status"] == "new" and not await run(by_id[f.id], "add"):
                    report.update(ok=False, stopped=f.id)
                    break
        if report["ok"] and verify and fl.check:
            await self._verify(fl, report)
        report["requests"] = self.requests
        report["state"] = self.state.to_dict()
        return report
