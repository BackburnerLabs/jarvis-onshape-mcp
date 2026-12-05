"""[bbl-patch] Pure conversion helpers for the Fusion 360 feature-list exporter.

No `adsk` imports: the Fusion script (FeatureListExport.py) reads the design
and hands plain values here, already in mm and model space. That keeps this
part unit-testable outside Fusion.

Output is the feature-list format that `apply_feature_list` replays
(onshape_mcp/ir/schema.py): mm and degrees, typed sketch / extrude /
variable features, `native` features with Onshape parameter IDs, and
`unsupported` entries that block replay instead of being skipped.

Coordinates stay in Fusion's world frame. A Y-up Fusion design therefore
arrives in Onshape (Z-up) lying on its back, the same as a STEP import would.
"""

from __future__ import annotations

import math
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

CM_TO_MM = 10.0
TOL = 1e-6

# Onshape default planes: (deterministic id, sketch x, sketch y, normal)
DATUMS = {
    "Top": ("JDC", (1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)),
    "Front": ("JCC", (1.0, 0.0, 0.0), (0.0, 0.0, 1.0), (0.0, -1.0, 0.0)),
    "Right": ("JEC", (0.0, 1.0, 0.0), (0.0, 0.0, 1.0), (1.0, 0.0, 0.0)),
}

EXTRUDE_OPS = {
    "NewBodyFeatureOperation": "NEW",
    "JoinFeatureOperation": "ADD",
    "CutFeatureOperation": "REMOVE",
    "IntersectFeatureOperation": "INTERSECT",
}

Vec = Tuple[float, float, float]


# ---- vectors ----------------------------------------------------------------


def dot(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def cross(a: Sequence[float], b: Sequence[float]) -> Vec:
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def unit(v: Sequence[float]) -> Vec:
    n = math.sqrt(dot(v, v))
    return tuple(x / n for x in v)  # type: ignore[return-value]


def cm(v: Iterable[float]) -> List[float]:
    """Fusion internal cm -> mm."""
    return [x * CM_TO_MM for x in v]


def _r(x: float) -> float:
    x = round(x, 9)
    return 0.0 if x == 0 else x


# ---- expressions ------------------------------------------------------------

_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_UNITS = {"mm", "cm", "m", "in", "ft", "deg", "rad", "um", "inch", "meter", "millimeter",
          "degree", "radian", "sqrt", "sin", "cos", "tan", "asin", "acos", "atan", "abs",
          "floor", "ceil", "round", "min", "max", "PI", "pi", "e"}
_PLAIN_NUMBER = re.compile(r"^\s*[-+]?(\d+(\.\d*)?|\.\d+)([eE][-+]?\d+)?\s*$")


def convert_expression(expr: str, value_mm: float, user_params: Iterable[str],
                       default_unit: str = "mm", *, angle: bool = False) -> str:
    """A Fusion parameter expression as an Onshape expression.

    User parameters become `#name`. A bare number gets the design's default
    unit (Onshape reads unitless lengths differently). Anything that refers to
    a model parameter (d1, d2...) or another unknown name is replaced by its
    evaluated value, since those don't exist in Onshape.
    """
    user = set(user_params)
    fallback = f"{_r(value_mm):g} {'deg' if angle else 'mm'}"
    text = (expr or "").strip()
    if not text:
        return fallback
    if _PLAIN_NUMBER.match(text):
        return f"{text} {'deg' if angle else default_unit}"
    names = _IDENT.findall(text)
    if any(n not in user and n not in _UNITS for n in names):
        return fallback
    return _IDENT.sub(lambda m: "#" + m.group(0) if m.group(0) in user else m.group(0), text)


def negate_expression(expr: str) -> Tuple[str, bool]:
    """Strip a leading minus. Returns (expression, was_negative)."""
    t = expr.strip()
    if t.startswith("-"):
        return t[1:].strip(), True
    return t, False


# ---- planes -----------------------------------------------------------------


def datum_of(origin_mm: Sequence[float], normal: Sequence[float]) -> Optional[Tuple[str, bool]]:
    """(datum name, flipped) when the plane is a default plane, else None."""
    n = unit(normal)
    if abs(dot(origin_mm, n)) > TOL:
        return None
    for name, (_, _, _, dn) in DATUMS.items():
        d = dot(n, dn)
        if abs(abs(d) - 1.0) < TOL:
            return name, d < 0
    return None


class Frame:
    """2D sketch frame in model space (mm)."""

    def __init__(self, origin: Sequence[float], x: Sequence[float], normal: Sequence[float]):
        self.o = tuple(origin)
        self.n = unit(normal)
        self.x = unit(x)
        self.y = cross(self.n, self.x)

    def to2d(self, p: Sequence[float]) -> List[float]:
        d = [p[i] - self.o[i] for i in range(3)]
        return [_r(dot(d, self.x)), _r(dot(d, self.y))]


def sketch_plane(origin_mm: Sequence[float], normal: Sequence[float], x_dir: Sequence[float],
                 face: Optional[Dict[str, Any]] = None) -> Tuple[Dict[str, Any], Frame, bool]:
    """Plane spec, the 2D frame to write coordinates in, and whether the
    Onshape plane normal is opposite to the Fusion sketch normal."""
    dat = None if face else datum_of(origin_mm, normal)
    if dat:
        name, flipped = dat
        _, dx, _, dn = DATUMS[name]
        return {"datum": name}, Frame((0, 0, 0), dx, dn), flipped
    n = unit(normal)
    o = tuple(dot(origin_mm, n) * c for c in n)  # world origin projected onto the plane
    x = unit(x_dir)
    plane = {
        "face": face or {"ids": [], "kind": "face", "point_mm": [_r(c) for c in origin_mm],
                         "normal": [_r(c) for c in n]},
        "origin_mm": [_r(c) for c in o], "normal": [_r(c) for c in n], "x_dir": [_r(c) for c in x],
    }
    return plane, Frame(o, x, n), False


def cplane_feature(fid: str, name: str, plane_origin_mm: Sequence[float],
                   base: Dict[str, Any]) -> Dict[str, Any]:
    """Offset plane. `base` is {"datum": "Top"} or a face ref with point_mm/normal.

    The offset is measured from the plane's actual position, so Fusion's
    sign conventions don't matter.
    """
    if "datum" in base:
        did, _, _, dn = DATUMS[base["datum"]]
        ref = {"ids": [did], "default": True}
        dist = dot(plane_origin_mm, dn)
    else:
        ref = {"ids": [], "kind": "face", "point_mm": base["point_mm"], "normal": base["normal"],
               "resolved": True}
        dist = dot([plane_origin_mm[i] - base["point_mm"][i] for i in range(3)], base["normal"])
    return {"type": "native", "id": fid, "name": name, "feature_type": "cPlane", "params": [
        {"id": "cplaneType", "type": "enum", "enumName": "CPlaneType", "value": "OFFSET"},
        {"id": "entities", "type": "query", "queries": [{"kind": "refs", "refs": [ref]}]},
        {"id": "offset", "type": "quantity", "expression": f"{_r(abs(dist)):g} mm"},
        {"id": "oppositeDirection", "type": "boolean", "value": dist < 0},
    ]}


# ---- sketches ---------------------------------------------------------------


def _angle(c: Sequence[float], p: Sequence[float]) -> float:
    return _r(math.degrees(math.atan2(p[1] - c[1], p[0] - c[0])))


def sketch_entities(curves: List[Dict[str, Any]], frame: Frame) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Model-space curves (mm) -> IR sketch entities in `frame`.

    Curve dicts: line {start, end}, circle {center, radius}, arc {center,
    radius, start, end, normal (model-space arc axis, CCW about it)}, point
    {at}, spline {control_points, degree, knots, rational}; any may carry
    `construction`. Returns (entities, problems).
    """
    out, problems = [], []
    for i, c in enumerate(curves):
        eid = c.get("id") or f"e{i}"
        base = {"id": eid, "construction": bool(c.get("construction"))}
        t = c["type"]
        if t == "line":
            out.append({**base, "type": "line", "start": frame.to2d(c["start"]), "end": frame.to2d(c["end"])})
        elif t == "circle":
            out.append({**base, "type": "circle", "center": frame.to2d(c["center"]), "radius": _r(c["radius"])})
        elif t == "arc":
            ctr, s, e = frame.to2d(c["center"]), frame.to2d(c["start"]), frame.to2d(c["end"])
            if dot(c.get("normal", frame.n), frame.n) < 0:
                s, e = e, s  # clockwise in this frame: swap so it runs CCW
            out.append({**base, "type": "arc", "center": ctr, "radius": _r(c["radius"]),
                        "start_angle": _angle(ctr, s), "end_angle": _angle(ctr, e), "short_arc": False})
        elif t == "point":
            out.append({**base, "type": "point", "at": frame.to2d(c["at"])})
        elif t == "spline":
            if c.get("rational"):
                problems.append(f"{eid}: rational spline")
                continue
            out.append({**base, "type": "spline", "control_points": [frame.to2d(p) for p in c["control_points"]],
                        "degree": int(c["degree"]), "knots": list(c["knots"])})
        else:
            problems.append(f"{eid}: {t}")
    return out, problems


def _endpoints(e: Dict[str, Any]) -> List[Tuple[str, List[float]]]:
    if e["type"] == "line":
        return [(e["id"] + ".start", e["start"]), (e["id"] + ".end", e["end"])]
    if e["type"] == "arc":
        out = []
        for part, a in (("start", e["start_angle"]), ("end", e["end_angle"])):
            r = math.radians(a)
            out.append((f"{e['id']}.{part}",
                        [e["center"][0] + e["radius"] * math.cos(r), e["center"][1] + e["radius"] * math.sin(r)]))
        return out
    return []


def coincidences(entities: List[Dict[str, Any]], tol: float = 1e-4) -> List[Dict[str, Any]]:
    """COINCIDENT constraints joining endpoints that meet, so chains stay
    connected in Onshape (unconstrained entities become separate wires)."""
    pts = [p for e in entities if not e.get("construction") for p in _endpoints(e)]
    out, used = [], set()
    for i, (ra, pa) in enumerate(pts):
        if ra in used:
            continue
        for rb, pb in pts[i + 1:]:
            if rb in used or ra.split(".")[0] == rb.split(".")[0]:
                continue
            if math.dist(pa, pb) < tol:
                out.append({"type": "COINCIDENT", "entities": [ra, rb]})
                used.add(rb)
    return out


def sketch_feature(fid: str, name: str, curves: List[Dict[str, Any]], *, origin_mm, normal, x_dir,
                   face: Optional[Dict[str, Any]] = None) -> Tuple[Dict[str, Any], bool]:
    """(feature, flipped). An unsupported entry when a curve can't be written."""
    plane, frame, flipped = sketch_plane(origin_mm, normal, x_dir, face)
    ents, problems = sketch_entities(curves, frame)
    if problems:
        return unsupported(fid, name, "sketch", "curves not exported: " + ", ".join(problems)), flipped
    return {"type": "sketch", "id": fid, "name": name, "plane": plane, "entities": ents,
            "constraints": coincidences(ents)}, flipped


# ---- solid features ---------------------------------------------------------


def extrude_feature(fid: str, name: str, sketch_id: str, *, operation: str, depth_expr: str,
                    symmetric: bool = False, negative: bool = False, flipped: bool = False) -> Dict[str, Any]:
    """`negative`: Fusion distance < 0. `flipped`: the Onshape plane normal is
    opposite to the Fusion sketch normal. Either one reverses the direction."""
    op = EXTRUDE_OPS.get(operation)
    if op is None:
        return unsupported(fid, name, "extrude", f"operation {operation}")
    depth, neg = negate_expression(depth_expr)
    return {"type": "extrude", "id": fid, "name": name, "sketch": sketch_id, "operation": op,
            "end_type": "SYMMETRIC" if symmetric else "BLIND", "depth": depth,
            "opposite_direction": (not symmetric) and ((negative or neg) != flipped)}


def edge_feature(fid: str, name: str, kind: str, edge_points_mm: List[Sequence[float]],
                 size_expr: str) -> Dict[str, Any]:
    """Constant-radius fillet or equal-distance chamfer on edges picked by point."""
    refs = [{"ids": [], "kind": "edge", "point_mm": [_r(c) for c in p], "resolved": True}
            for p in edge_points_mm]
    query = {"id": "entities", "type": "query", "queries": [{"kind": "refs", "refs": refs}]}
    if kind == "fillet":
        params = [query, {"id": "radius", "type": "quantity", "expression": size_expr}]
    else:
        params = [query, {"id": "chamferType", "type": "enum", "enumName": "ChamferType",
                          "value": "EQUAL_OFFSETS"},
                  {"id": "width", "type": "quantity", "expression": size_expr}]
    return {"type": "native", "id": fid, "name": name, "feature_type": kind, "params": params}


def variable_feature(fid: str, name: str, expression: str, *, angle: bool = False,
                     description: str = "") -> Dict[str, Any]:
    out = {"type": "variable", "id": fid, "name": name, "variable": name, "expression": expression,
           "variable_type": "ANGLE" if angle else "LENGTH"}
    if description:
        out["description"] = description
    return out


def unsupported(fid: str, name: str, feature_type: str, reason: str) -> Dict[str, Any]:
    return {"type": "unsupported", "id": fid, "name": name, "feature_type": feature_type, "reason": reason}


def check_from(bodies: List[Dict[str, Any]]) -> Dict[str, Any]:
    """bodies: [{volume_mm3, min_mm, max_mm}] -> list `check`."""
    if not bodies:
        return {"solids": 0}
    lo = [min(b["min_mm"][i] for b in bodies) for i in range(3)]
    hi = [max(b["max_mm"][i] for b in bodies) for i in range(3)]
    return {"solids": len(bodies), "volume_mm3": round(sum(b["volume_mm3"] for b in bodies), 6),
            "bbox_mm": [round(v, 6) for v in lo + hi]}


def feature_list(features: List[Dict[str, Any]], *, source: Dict[str, Any],
                 warnings: List[str], check: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    return {"format": "feature-list", "version": 1, "units": {"length": "mm", "angle": "deg"},
            "source": source, "features": features, "warnings": warnings, "check": check}
