"""[bbl-patch] Assembly lists: instances placed by transform, mates in place.

An `assembly-list` names the parts (an existing Part Studio / part / sub-
assembly, or a feature list to build first), the instances with their world
transforms, and the mates as a type plus a world point and axis.

Replay inserts every instance, moves it to its exact transform, then adds
each mate with part-origin connectors shifted onto the mate's world point
(`analysis/mate_in_place`). Both connectors of a mate already coincide, so
the solver moves nothing: positions come from the transforms, mates only add
the degrees of freedom. A final read compares the positions.

`read_assembly` turns an Onshape assembly definition into this format.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Literal, Optional, Tuple, Union

from pydantic import BaseModel, ConfigDict, Field

from ..analysis.default_names import DEFINITION_PARAMS, DefaultNamer
from ..analysis.mate_in_place import (
    MATE_TYPES,
    choose_frame,
    connector_offset,
    connector_payload,
    mate_payload,
    occurrence_transforms,
)
from ..api.feature_apply import apply_assembly_feature_and_check
from .schema import FeatureList

ASSEMBLY_FORMAT = "assembly-list"
IDENTITY = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
_AXES = {"X": (1.0, 0.0, 0.0), "Y": (0.0, 1.0, 0.0), "Z": (0.0, 0.0, 1.0)}


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PartSource(_Model):
    key: str
    name: Optional[str] = None
    document_id: Optional[str] = Field(None, description="Source document; omit for the target document.")
    version_id: Optional[str] = Field(None, description="Needed when the source is another document.")
    element_id: Optional[str] = Field(None, description="Existing Part Studio or Assembly element.")
    part_id: Optional[str] = None
    is_assembly: bool = False
    feature_list: Optional[Union[str, Dict[str, Any]]] = Field(
        None, description="Feature list (path or inline) to build in a new Part Studio first.")


class Instance(_Model):
    id: str
    part: str
    name: Optional[str] = None
    rotation: List[List[float]] = Field(default_factory=lambda: [r[:] for r in IDENTITY])
    translation_mm: List[float] = Field(default_factory=lambda: [0.0, 0.0, 0.0])
    fixed: bool = False


class Mate(_Model):
    id: str
    name: str
    type: str
    first: List[str] = Field(description="Occurrence path: list instance id, then ids inside a subassembly.")
    second: List[str]
    point_mm: List[float]
    axis: Optional[Literal["X", "Y", "Z"]] = None
    limits: Optional[List[float]] = None
    unsupported: Optional[str] = None


class AssemblyList(_Model):
    format: Literal["assembly-list"] = ASSEMBLY_FORMAT
    version: int = 1
    units: Dict[str, str] = Field(default_factory=lambda: {"length": "mm", "angle": "deg"})
    source: Dict[str, Any] = Field(default_factory=dict)
    parts: List[PartSource] = Field(default_factory=list)
    instances: List[Instance] = Field(default_factory=list)
    mates: List[Mate] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)

    def summary(self) -> Dict[str, int]:
        return {"parts": len(self.parts), "instances": len(self.instances), "mates": len(self.mates)}


def is_assembly_list(doc: Any) -> bool:
    return isinstance(doc, dict) and doc.get("format") == ASSEMBLY_FORMAT


# ---- math -------------------------------------------------------------------


def _split(m: List[float]) -> Tuple[List[List[float]], List[float]]:
    rot = [[m[0], m[1], m[2]], [m[4], m[5], m[6]], [m[8], m[9], m[10]]]
    return rot, [m[3] * 1000.0, m[7] * 1000.0, m[11] * 1000.0]


def _matrix(rot: List[List[float]], t_mm: List[float]) -> List[float]:
    return [rot[0][0], rot[0][1], rot[0][2], t_mm[0] / 1000.0,
            rot[1][0], rot[1][1], rot[1][2], t_mm[1] / 1000.0,
            rot[2][0], rot[2][1], rot[2][2], t_mm[2] / 1000.0,
            0.0, 0.0, 0.0, 1.0]


def _mv(r, v):
    return [sum(r[i][k] * v[k] for k in range(3)) for i in range(3)]


def _mm(a, b):
    return [[sum(a[i][k] * b[k][j] for k in range(3)) for j in range(3)] for i in range(3)]


def _clean(x: float) -> float:
    x = round(x, 9)
    return 0.0 if x == 0 else x


def _axis_letter(v: List[float]) -> Optional[str]:
    for name, a in _AXES.items():
        if abs(abs(sum(x * y for x, y in zip(v, a))) - 1.0) < 1e-6:
            return name
    return None


def _is_identity(inst: Instance) -> bool:
    return (all(abs(inst.rotation[i][j] - IDENTITY[i][j]) < 1e-12 for i in range(3) for j in range(3))
            and all(abs(v) < 1e-9 for v in inst.translation_mm))


# ---- reader -----------------------------------------------------------------


def read_assembly(definition: Dict[str, Any], document_id: Optional[str] = None) -> AssemblyList:
    """Onshape assembly definition (with mate features) -> AssemblyList. Pure."""
    root = definition.get("rootAssembly", {}) or {}
    occ = occurrence_transforms(definition)
    fixed = {tuple(o.get("path") or []): bool(o.get("fixed")) for o in root.get("occurrences", []) or []}
    al = AssemblyList(source={"app": "onshape", "document_id": document_id,
                              "element_id": root.get("elementId")})
    keys: Dict[Tuple[Any, ...], str] = {}
    for inst in root.get("instances", []) or []:
        if inst.get("suppressed"):
            al.warnings.append(f"{inst.get('name')}: suppressed, not exported")
            continue
        is_asm = inst.get("type") == "Assembly"
        doc = inst.get("documentId")
        sig = (doc, inst.get("elementId"), inst.get("partId"), inst.get("documentVersion"), is_asm,
               inst.get("configuration"))
        if inst.get("configuration") not in (None, "default"):
            al.warnings.append(f"{inst.get('name')}: configuration {inst.get('configuration')!r} not exported")
        if inst.get("isStandardContent"):
            al.warnings.append(f"{inst.get('name')}: standard content, inserted from its source document")
        if sig not in keys:
            keys[sig] = f"p{len(keys) + 1}"
            al.parts.append(PartSource(
                key=keys[sig], name=inst.get("name"),
                document_id=None if doc == document_id else doc,
                version_id=inst.get("documentVersion") if doc != document_id else None,
                element_id=inst.get("elementId"), part_id=inst.get("partId"), is_assembly=is_asm))
        rot, t = occ.get((inst["id"],), (IDENTITY, [0.0, 0.0, 0.0]))
        al.instances.append(Instance(
            id=inst["id"], part=keys[sig], name=inst.get("name"),
            rotation=[[_clean(v) for v in row] for row in rot], translation_mm=[_clean(v) for v in t],
            fixed=fixed.get((inst["id"],), False)))
    kept = {i.id for i in al.instances}
    for f in root.get("features", []) or []:
        ftype = f.get("featureType")
        if ftype == "mateConnector":
            continue  # connectors are rebuilt per mate
        data = f.get("featureData", {}) or {}
        name = data.get("name") or f.get("id")
        if ftype != "mate":
            al.warnings.append(f"{name}: {ftype} not exported")
            continue
        if f.get("suppressed"):
            al.warnings.append(f"{name}: suppressed, not exported")
            continue
        ents = data.get("matedEntities") or []
        if len(ents) != 2:
            continue
        paths = [list(e.get("matedOccurrence") or []) for e in ents]
        mtype = data.get("mateType", "")
        cs = ents[0].get("matedCS") or {}
        rot, t = occ.get(tuple(paths[0]), (IDENTITY, [0.0, 0.0, 0.0]))
        point = [_clean(v) for v in [a + b for a, b in zip(_mv(rot, [c * 1000.0 for c in cs.get("origin", [0, 0, 0])]), t)]]
        z = _mv(rot, cs.get("zAxis", [0, 0, 1]))
        axis = None if mtype == "FASTENED" else _axis_letter(z)
        why = None
        if mtype not in MATE_TYPES:
            why = f"mate type {mtype}"
        elif mtype != "FASTENED" and axis is None:
            why = f"axis {[round(v, 6) for v in z]} is not along world X, Y or Z"
        elif any(p[0] not in kept for p in paths if p):
            why = "mates a suppressed or missing instance"
        limits = None
        if data.get("mateLimits") and why is None:
            limits, note = _limits(mtype, data["mateLimits"], ents, paths, occ, z, axis)
            if note:
                al.warnings.append(f"{name}: {note}")
        al.mates.append(Mate(id=f.get("id") or name, name=name, type=mtype, first=paths[0], second=paths[1],
                             point_mm=point, axis=axis, limits=limits, unsupported=why))
    return al


def _limits(mtype, raw, ents, paths, occ, z, axis) -> Tuple[Optional[List[float]], Optional[str]]:
    """Mate limits along +axis (deg for revolute, mm for slider), or a note why not.

    Replay puts both connectors together in the current pose, so limits only
    carry over when the mate sits at its zero now."""
    import math

    if mtype == "REVOLUTE":
        ids, scale = ("limitAxialZMin", "limitAxialZMax"), 180.0 / math.pi
    elif mtype == "SLIDER":
        ids, scale = ("limitZMin", "limitZMax"), 1000.0
    else:
        return None, "limits not exported for this mate type"
    if raw.get(ids[0]) is None or raw.get(ids[1]) is None:
        return None, "one-sided limits not exported"
    world = []
    for e, path in zip(ents, paths):
        rot, t = occ.get(tuple(path), (IDENTITY, [0.0, 0.0, 0.0]))
        cs = e.get("matedCS") or {}
        o = [a + b for a, b in zip(_mv(rot, [c * 1000.0 for c in cs.get("origin", [0, 0, 0])]), t)]
        world.append((o, _mv(rot, cs.get("xAxis", [1, 0, 0]))))
    (o1, x1), (o2, x2) = world
    cx = [x2[1] * x1[2] - x2[2] * x1[1], x2[2] * x1[0] - x2[0] * x1[2], x2[0] * x1[1] - x2[1] * x1[0]]
    angle = math.atan2(sum(a * b for a, b in zip(cx, z)), sum(a * b for a, b in zip(x2, x1)))
    shift = sum((a - b) * c for a, b, c in zip(o1, o2, z))
    if abs(angle) > 1e-6 or abs(shift) > 1e-6:
        return None, "limits not exported: the mate is not at its zero position"
    lo, hi = raw[ids[0]] * scale, raw[ids[1]] * scale
    if sum(a * b for a, b in zip(z, _AXES[axis])) < 0:
        lo, hi = -hi, -lo
    return [_clean(lo), _clean(hi)], None


# ---- plan -------------------------------------------------------------------


def _part_blockers(p: PartSource, target_document: Optional[str]) -> List[str]:
    if p.feature_list is None and not p.element_id:
        return ["no element_id and no feature_list"]
    if p.document_id and p.document_id != target_document and not p.version_id:
        return ["part from another document needs version_id"]
    return []


def plan_assembly(al: AssemblyList, *, target_document: Optional[str] = None,
                  state: Optional["AssemblyState"] = None) -> Dict[str, Any]:
    """Steps, request estimate and blockers. Makes no requests.

    Feature-list parts count 1 request (new Part Studio) plus their own
    `apply_feature_list` plan.
    """
    st = state or AssemblyState()
    blocked: List[Dict[str, Any]] = []
    total = 0
    parts = {p.key: p for p in al.parts}
    for p in al.parts:
        why = _part_blockers(p, target_document)
        if why:
            blocked.append({"part": p.key, "reasons": why})
        if p.feature_list is not None and p.key not in st.parts:
            from .compiler import plan as plan_features
            sub = plan_features(_load_feature_list(p.feature_list))
            total += 1 + sub["requests"]
            if not sub["ok"]:
                blocked.append({"part": p.key, "reasons": [f"feature list: {b}" for b in sub["blocked"]]})
    todo = [i for i in al.instances if i.id not in st.instances]
    for i in al.instances:
        if i.part not in parts:
            blocked.append({"instance": i.id, "reasons": [f"unknown part {i.part}"]})
    if todo:
        total += 2 + len(todo)  # definition before/after + one insert each
        total += sum(1 for i in todo if not _is_identity(i))
    mates = [m for m in al.mates if m.id not in st.mates]
    for m in mates:
        if m.unsupported:
            blocked.append({"mate": m.id, "name": m.name, "reasons": [m.unsupported]})
    total += 3 * len(mates)  # at most two connectors and the mate
    if mates and not todo:
        total += 1  # definition for subassembly frames
    total += 1  # final position check
    fixed = [i.id for i in al.instances if i.fixed]
    notes = [f"fixed instances are not fixed on replay (place only): {fixed}"] if fixed else []
    return {"ok": not blocked, "requests_max": total, "blocked": blocked, "notes": notes,
            **al.summary()}


def _load_feature_list(src: Union[str, Dict[str, Any]]) -> FeatureList:
    if isinstance(src, str):
        with open(src, encoding="utf-8") as fh:
            return FeatureList.model_validate(json.load(fh))
    return FeatureList.model_validate(src)


# ---- compile ----------------------------------------------------------------


@dataclass
class AssemblyState:
    parts: Dict[str, str] = field(default_factory=dict)         # part key -> built Part Studio id
    part_states: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    instances: Dict[str, str] = field(default_factory=dict)     # list id -> new instance id
    mates: Dict[str, str] = field(default_factory=dict)         # list id -> mate feature id

    def to_dict(self) -> Dict[str, Any]:
        return {"parts": self.parts, "part_states": self.part_states,
                "instances": self.instances, "mates": self.mates}

    @classmethod
    def load(cls, path: Optional[str]) -> "AssemblyState":
        if not path:
            return cls()
        try:
            with open(path, encoding="utf-8") as fh:
                d = json.load(fh)
        except FileNotFoundError:
            return cls()
        return cls(parts=dict(d.get("parts") or {}), part_states=dict(d.get("part_states") or {}),
                   instances=dict(d.get("instances") or {}), mates=dict(d.get("mates") or {}))

    def save(self, path: Optional[str]) -> None:
        if path:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(self.to_dict(), fh, indent=2)


class AssemblyCompiler:
    def __init__(self, client: Any, assemblies: Any, partstudios: Any, featurescript: Any,
                 document_id: str, workspace_id: str, element_id: str, *,
                 state: Optional[AssemblyState] = None, state_path: Optional[str] = None):
        self.client = client
        self.asm = assemblies
        self.ps = partstudios
        self.fs = featurescript
        self.d, self.w, self.e = document_id, workspace_id, element_id
        self.state = state or AssemblyState()
        self.state_path = state_path
        self.requests = 0

    async def _definition(self) -> Dict[str, Any]:
        self.requests += 1
        return await self.asm.get_assembly_definition(self.d, self.w, self.e, params=DEFINITION_PARAMS)

    def _save(self) -> None:
        self.state.save(self.state_path)

    async def _build_part(self, p: PartSource, report: Dict[str, Any]) -> Optional[str]:
        from .compiler import CompileState, FeatureListCompiler

        eid = self.state.parts.get(p.key)
        if not eid:
            res = await self.ps.create_part_studio(self.d, self.w, p.name or p.key)
            self.requests += 1
            eid = (res or {}).get("id") or ""
            if not eid:
                report["error"] = f"could not create a Part Studio for {p.key}"
                return None
            self.state.parts[p.key] = eid
            self._save()
        fl = _load_feature_list(p.feature_list)
        sub = FeatureListCompiler(self.client, self.fs, self.d, self.w, eid,
                                  state=CompileState.from_dict(self.state.part_states.get(p.key)))
        out = await sub.apply(fl)
        self.requests += out.get("requests", 0)
        self.state.part_states[p.key] = sub.state.to_dict()
        self._save()
        report.setdefault("parts", []).append({"key": p.key, "element_id": eid, "ok": out["ok"],
                                               **({"stopped": out.get("stopped")} if not out["ok"] else {})})
        return eid if out["ok"] else None

    async def apply(self, al: AssemblyList) -> Dict[str, Any]:
        p = plan_assembly(al, target_document=self.d, state=self.state)
        if not p["ok"]:
            return {"ok": False, "stopped": "blocked", "plan": p, "requests": 0}
        report: Dict[str, Any] = {"ok": True, "notes": p["notes"]}
        parts = {pt.key: pt for pt in al.parts}

        # 1. parts built from feature lists
        source: Dict[str, Tuple[str, Optional[str], Optional[str]]] = {}
        for pt in al.parts:
            if pt.feature_list is not None:
                eid = await self._build_part(pt, report)
                if not eid:
                    report.update(ok=False, stopped=f"part {pt.key}")
                    return self._finish(report)
                source[pt.key] = (eid, None, None)
            else:
                doc = pt.document_id if pt.document_id and pt.document_id != self.d else None
                source[pt.key] = (pt.element_id, doc, pt.version_id if doc else None)

        # 2. insert instances, then map their new ids in insertion order
        todo = [i for i in al.instances if i.id not in self.state.instances]
        definition: Optional[Dict[str, Any]] = None
        if todo:
            before = await self._definition()
            known = {i.get("id") for i in before.get("rootAssembly", {}).get("instances", []) or []}
            for inst in todo:
                pt = parts[inst.part]
                eid, doc, ver = source[inst.part]
                await self.asm.add_instance(
                    document_id=self.d, workspace_id=self.w, element_id=self.e,
                    part_studio_element_id=eid, part_id=pt.part_id, is_assembly=pt.is_assembly,
                    source_document_id=doc, source_version_id=ver,
                )
                self.requests += 1
            definition = await self._definition()
            new = [i for i in definition.get("rootAssembly", {}).get("instances", []) or []
                   if i.get("id") not in known]
            for inst in todo:
                eid = source[inst.part][0]
                pid = parts[inst.part].part_id
                hit = next((n for n in new if n.get("elementId") == eid
                            and (pid is None or n.get("partId") == pid)), None)
                if hit is None:
                    report.update(ok=False, stopped=f"instance {inst.id}",
                                  error=f"inserted instance of {inst.part} not found")
                    return self._finish(report)
                new.remove(hit)
                self.state.instances[inst.id] = hit["id"]
            if new:
                report.update(ok=False, stopped="instances",
                              error=f"{len(new)} extra instances appeared (a whole Part Studio with "
                                    "several parts?): give part_id")
                self._save()
                return self._finish(report)
            self._save()
            # 3. place them
            for inst in todo:
                if _is_identity(inst):
                    continue
                await self.asm.transform_occurrences(
                    self.d, self.w, self.e,
                    [{"path": [self.state.instances[inst.id]], "transform": _matrix(inst.rotation, inst.translation_mm)}],
                    is_relative=False,
                )
                self.requests += 1

        # 4. mates, in place
        mates = [m for m in al.mates if m.id not in self.state.mates]
        results = []
        if mates:
            if definition is None:
                definition = await self._definition()
            nested = occurrence_transforms(definition)  # nested parts: local to their subassembly
            by_id = {i.id: i for i in al.instances}
            namer = DefaultNamer.from_definition(definition)
            connectors: Dict[Any, str] = {}

            def frame_of(path: List[str]) -> Tuple[Tuple[str, ...], Any, Any]:
                inst = by_id[path[0]]
                new_path = (self.state.instances[path[0]],) + tuple(path[1:])
                rot, t = inst.rotation, inst.translation_mm
                if len(path) > 1:
                    lrot, lt = nested[new_path]  # subassembly inserted at identity
                    rot, t = _mm(rot, lrot), [a + b for a, b in zip(_mv(rot, lt), t)]
                return new_path, rot, t

            for m in mates:
                entry: Dict[str, Any] = {"id": m.id, "name": m.name}
                try:
                    p1, r1, t1 = frame_of(m.first)
                    p2, r2, t2 = frame_of(m.second)
                    frame, flipped = choose_frame([r1, r2], m.axis or "Z", any_axis=m.type == "FASTENED")
                    limits = m.limits
                    if flipped and limits is not None:
                        limits = [-limits[1], -limits[0]]
                    ids = []
                    for path, rot, t in ((p1, r1, t1), (p2, r2, t2)):
                        key = (path, tuple(m.point_mm), tuple(v for row in frame for v in row))
                        if key not in connectors:
                            local, rotation = connector_offset(rot, t, m.point_mm, frame=frame)
                            res = await apply_assembly_feature_and_check(
                                self.client, self.d, self.w, self.e,
                                connector_payload(list(path), namer.connector(), local, rotation))
                            self.requests += 1
                            if not res.ok:
                                raise RuntimeError(f"connector failed: {res.status} {res.error_message}")
                            connectors[key] = res.feature_id
                        ids.append(connectors[key])
                    res = await apply_assembly_feature_and_check(
                        self.client, self.d, self.w, self.e, mate_payload(m.name, m.type, ids[0], ids[1], limits))
                    self.requests += 1
                    entry.update(ok=res.ok, status=res.status, feature_id=res.feature_id)
                    if res.error_message:
                        entry["error"] = res.error_message
                    if res.ok:
                        self.state.mates[m.id] = res.feature_id
                        self._save()
                except Exception as exc:  # noqa: BLE001 - reported per mate
                    entry.update(ok=False, status="EXCEPTION", error=str(exc))
                results.append(entry)
                if not entry.get("ok"):
                    report.update(ok=False, stopped=f"mate {m.id}")
                    break
        report["mates"] = results

        # 5. positions after mating
        if report["ok"]:
            final = await self._definition()
            occ = occurrence_transforms(final)
            moved = []
            for inst in al.instances:
                got = occ.get((self.state.instances.get(inst.id),))
                if got is None:
                    moved.append({"id": inst.id, "problem": "missing"})
                    continue
                rot, t = got
                dr = max(abs(rot[i][j] - inst.rotation[i][j]) for i in range(3) for j in range(3))
                dt = max(abs(a - b) for a, b in zip(t, inst.translation_mm))
                if dr > 1e-6 or dt > 1e-3:
                    moved.append({"id": inst.id, "translation_error_mm": round(dt, 6),
                                  "rotation_error": round(dr, 9)})
            report["positions"] = {"match": not moved, **({"differences": moved} if moved else {})}
            if moved:
                report["ok"] = False
        return self._finish(report)

    def _finish(self, report: Dict[str, Any]) -> Dict[str, Any]:
        report["requests"] = self.requests
        report["state"] = self.state.to_dict()
        return report
