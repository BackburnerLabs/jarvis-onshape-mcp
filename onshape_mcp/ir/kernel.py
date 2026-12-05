"""[bbl-patch] Build a FeatureList locally with OpenCascade (build123d), free.

Gives the expected result of each feature (solid count, volume, bbox) without
any Onshape request, so a design can be iterated locally and replay can be
checked against it. Needs the optional extra: `uv sync --extra kernel`.

Supported: variables, sketches (lines, arcs, circles; datum planes or a
measured face frame), typed extrudes (NEW/ADD/REMOVE/INTERSECT, BLIND/
SYMMETRIC), and native fillet / chamfer (equal offsets) on edges picked by
point. Anything else stops the simulation; features before it keep their
expected values and the result says where it stopped.

Fillets and chamfers are approximate: where a blend meets another blend,
OpenCascade and Onshape's kernel finish the corner differently (a few
tenths of a percent of volume), so results after one carry
`approximate: true` and `compare` widens its volume tolerance.

Region rule: a sketch's closed loops fill even-odd (a loop inside a loop is a
hole), which matches Onshape's whole-sketch extrude for nested loops.
"""

from __future__ import annotations

import ast
import math
import operator
import re
from typing import Any, Dict, List, Optional, Tuple

from .schema import FeatureList

# Onshape datum planes: (origin, sketch x, normal)
DATUM_FRAMES = {
    "Top": ((0, 0, 0), (1, 0, 0), (0, 0, 1)),
    "Front": ((0, 0, 0), (1, 0, 0), (0, -1, 0)),
    "Right": ((0, 0, 0), (0, 1, 0), (1, 0, 0)),
}

_LENGTH_MM = {"mm": 1.0, "millimeter": 1.0, "cm": 10.0, "m": 1000.0, "meter": 1000.0,
              "in": 25.4, "inch": 25.4, "ft": 304.8, "um": 0.001}
_ANGLE_DEG = {"deg": 1.0, "degree": 1.0, "rad": 180.0 / math.pi, "radian": 180.0 / math.pi}


class KernelUnavailable(RuntimeError):
    pass


class NotSimulated(Exception):
    """The kernel can't build this feature."""


def _bd():
    try:
        import build123d as bd  # noqa: WPS433
    except ImportError as exc:  # pragma: no cover - depends on the extra
        raise KernelUnavailable(
            "the local kernel needs build123d: run `uv sync --extra kernel` "
            "in the MCP server folder, then restart the server"
        ) from exc
    return bd


# ---- expressions ------------------------------------------------------------

_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
        ast.Div: operator.truediv, ast.Pow: operator.pow, ast.USub: operator.neg, ast.UAdd: operator.pos}


def _eval_ast(node: ast.AST) -> float:
    if isinstance(node, ast.Expression):
        return _eval_ast(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return float(node.value)
    if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
        return _OPS[type(node.op)](_eval_ast(node.left), _eval_ast(node.right))
    if isinstance(node, ast.UnaryOp) and type(node.op) in _OPS:
        return _OPS[type(node.op)](_eval_ast(node.operand))
    raise ValueError("unsupported expression")


def evaluate(expr: Any, variables: Dict[str, float], *, angle: bool = False) -> float:
    """Evaluate an Onshape-style expression to mm (or degrees with angle=True).

    Handles numbers with units ("10 mm", "0.5 in", "30 deg"), #variables and
    + - * / ^ with parentheses. A bare number is mm (or deg).
    """
    if isinstance(expr, (int, float)):
        return float(expr)
    text = str(expr).strip()
    units = _ANGLE_DEG if angle else _LENGTH_MM

    def var(m: re.Match) -> str:
        name = m.group(1)
        if name not in variables:
            raise ValueError(f"unknown variable #{name}")
        return f"({variables[name]!r})"

    text = re.sub(r"#([A-Za-z_]\w*)", var, text)

    def unit(m: re.Match) -> str:
        num, u = m.group(1), m.group(2)
        if u not in units:
            raise ValueError(f"unknown unit {u!r}")
        return f"({float(num) * units[u]!r})"

    text = re.sub(r"(\d+(?:\.\d*)?(?:[eE][-+]?\d+)?|\.\d+)\s*([A-Za-z]+)\b", unit, text)
    text = text.replace("^", "**")
    try:
        return _eval_ast(ast.parse(text, mode="eval"))
    except (SyntaxError, ValueError, ZeroDivisionError) as exc:
        raise ValueError(f"cannot evaluate {expr!r}: {exc}") from None


# ---- geometry helpers -------------------------------------------------------


def _frame(f: Any) -> Tuple[Tuple[float, ...], Tuple[float, ...], Tuple[float, ...]]:
    if f.plane.datum:
        return DATUM_FRAMES[f.plane.datum]
    if f.plane.origin_mm and f.plane.x_dir and f.plane.normal:
        return tuple(f.plane.origin_mm), tuple(f.plane.x_dir), tuple(f.plane.normal)
    raise NotSimulated("sketch plane frame not measured")


def _to3d(frame, p) -> Tuple[float, float, float]:
    o, x, n = frame
    y = (n[1] * x[2] - n[2] * x[1], n[2] * x[0] - n[0] * x[2], n[0] * x[1] - n[1] * x[0])
    return tuple(o[i] + p[0] * x[i] + p[1] * y[i] for i in range(3))


def _point(ents: Dict[str, Any], ref: str) -> Optional[Tuple[float, float]]:
    eid, _, part = ref.partition(".")
    e = ents.get(eid)
    if e is None:
        return None
    if part in ("start", "end") and e.type == "line":
        return tuple(getattr(e, part))
    if part == "center" and e.type in ("circle", "arc"):
        return tuple(e.center)
    if part in ("start", "end") and e.type == "arc":
        a = math.radians(e.start_angle if part == "start" else e.end_angle)
        return (e.center[0] + e.radius * math.cos(a), e.center[1] + e.radius * math.sin(a))
    if not part and e.type == "point":
        return tuple(e.at)
    return None


def _check_dimensions(f: Any, variables: Dict[str, float]) -> None:
    """[bbl-patch] The kernel builds sketches from their coordinates and does not
    solve constraints. Stop when a dimension disagrees with the coordinates
    (e.g. a variable changed but the sketch wasn't redrawn) instead of
    returning a wrong result."""
    ents = {e.id: e for e in f.entities if e.id}
    for c in f.constraints:
        if c.value is None or c.external:
            continue
        measured = None
        if c.type in ("DISTANCE", "HORIZONTAL_DISTANCE", "VERTICAL_DISTANCE") and len(c.entities) == 2:
            a, b = (_point(ents, r) for r in c.entities)
            if a is not None and b is not None:
                dx, dy = abs(b[0] - a[0]), abs(b[1] - a[1])
                axis = c.type.split("_")[0] if c.type != "DISTANCE" else (c.direction or "")
                measured = {"HORIZONTAL": dx, "VERTICAL": dy}.get(axis, math.hypot(dx, dy))
        elif c.type == "LENGTH" and len(c.entities) == 1:
            e = ents.get(c.entities[0])
            if e is not None and e.type == "line":
                measured = math.dist(e.start, e.end)
        elif c.type in ("RADIUS", "DIAMETER") and len(c.entities) == 1:
            e = ents.get(c.entities[0])
            if e is not None and e.type in ("circle", "arc"):
                measured = e.radius * (2 if c.type == "DIAMETER" else 1)
        if measured is None:
            continue
        want = evaluate(c.value, variables)
        if abs(want - measured) > 1e-6 * max(1.0, abs(want)):
            raise NotSimulated(
                f"sketch dimension {c.type} {c.entities} = {want:g} mm but the drawn geometry "
                f"measures {measured:g} mm; the local kernel doesn't solve constraints, "
                "so redraw the sketch coordinates to match"
            )


def _sketch_faces(bd, f: Any) -> List[Any]:
    """Closed loops of a sketch as planar faces, filled even-odd."""
    frame = _frame(f)
    o, x, n = frame
    edges = []
    for e in f.entities:
        if e.construction or e.type == "point":
            continue
        if e.type == "line":
            edges.append(bd.Edge.make_line(_to3d(frame, e.start), _to3d(frame, e.end)))
        elif e.type == "circle":
            plane = bd.Plane(origin=_to3d(frame, e.center), x_dir=x, z_dir=n)
            edges.append(bd.Edge.make_circle(e.radius, plane))
        elif e.type == "arc":
            a0 = math.radians(e.start_angle)
            sweep = (e.end_angle - e.start_angle) % 360.0 or 360.0
            pts = [
                _to3d(frame, (e.center[0] + e.radius * math.cos(a), e.center[1] + e.radius * math.sin(a)))
                for a in (a0, a0 + math.radians(sweep) / 2, a0 + math.radians(sweep))
            ]
            edges.append(bd.Edge.make_three_point_arc(*pts))
        else:
            raise NotSimulated(f"sketch entity type {e.type}")
    if not edges:
        return []
    wires = [w for w in bd.Wire.combine(edges) if w.is_closed]
    faces = sorted((bd.Face(w) for w in wires), key=lambda fc: -fc.area)
    # nesting depth: how many larger faces contain this face's center
    depth = []
    for i, fc in enumerate(faces):
        c = fc.center()
        depth.append(sum(1 for big in faces[:i] if big.distance_to(c) < 1e-7))
    out = []
    for i, fc in enumerate(faces):
        if depth[i] % 2:
            continue
        for j in range(i + 1, len(faces)):
            if depth[j] == depth[i] + 1 and fc.distance_to(faces[j].center()) < 1e-7:
                fc = fc - faces[j]
        out.extend(fc.faces() if hasattr(fc, "faces") else [fc])
    return out


def _measure(bd, bodies: List[Any]) -> Dict[str, Any]:
    solids = [s for b in bodies for s in b.solids()]
    out: Dict[str, Any] = {"solids": len(solids)}
    if solids:
        comp = bd.Compound(solids)
        bb = comp.bounding_box()
        out["volume_mm3"] = round(sum(s.volume for s in solids), 6)
        out["bbox_mm"] = [round(v, 6) for v in (bb.min.X, bb.min.Y, bb.min.Z, bb.max.X, bb.max.Y, bb.max.Z)]
    return out


def _param(f: Any, pid: str) -> Any:
    return next((p for p in f.params if p.id == pid), None)


def _picked_edges(bd, bodies, f: Any) -> List[Any]:
    q = _param(f, "entities")
    if q is None or not q.queries:
        raise NotSimulated("no picked edges")
    picked = []
    for query in q.queries:
        if query.kind != "refs":
            raise NotSimulated(f"{query.kind} edge selection")
        for r in query.refs:
            if r.point_mm is None:
                raise NotSimulated("edge not measured")
            p = bd.Vector(*r.point_mm)
            hits = [e for b in bodies for e in b.edges() if e.distance_to(p) < 1e-6]
            if len(hits) != 1:
                raise NotSimulated(f"edge at {r.point_mm} matched {len(hits)} edges")
            picked.append(hits[0])
    return picked


# ---- simulation -------------------------------------------------------------


def simulate(fl: FeatureList, *, export_path: Optional[str] = None) -> Dict[str, Any]:
    """Build the list locally. Returns per-feature expected results.

    {"complete": bool, "stopped": {id, name, reason} | None,
     "features": [{id, name, expect}], "check": {...}}
    """
    bd = _bd()
    variables: Dict[str, float] = {}
    sketches: Dict[str, List[Any]] = {}
    bodies: List[Any] = []
    steps: List[Dict[str, Any]] = []
    stopped = None
    approximate = False

    for f in fl.features:
        try:
            if f.suppressed:
                steps.append({"id": f.id, "name": f.name, "expect": _measure(bd, bodies), "suppressed": True})
                continue
            if f.type == "variable":
                variables[f.variable] = evaluate(f.expression, variables, angle=f.variable_type == "ANGLE")
            elif f.type == "sketch":
                _check_dimensions(f, variables)
                sketches[f.id] = (_sketch_faces(bd, f), _frame(f)[2])
            elif f.type == "extrude":
                bodies = _extrude(bd, f, sketches, bodies, variables)
            elif f.type == "native" and f.feature_type in ("fillet", "chamfer"):
                bodies = _edge_feature(bd, f, bodies, variables)
                approximate = True
            else:
                raise NotSimulated(f"{getattr(f, 'feature_type', f.type)} is not simulated")
        except (NotSimulated, ValueError) as exc:
            stopped = {"id": f.id, "name": f.name, "reason": str(exc)}
            break
        except Exception as exc:  # kernel failure (OpenCascade)
            stopped = {"id": f.id, "name": f.name, "reason": f"kernel error: {exc}"}
            break
        expect = _measure(bd, bodies)
        if approximate:
            expect["approximate"] = True
        steps.append({"id": f.id, "name": f.name, "expect": expect})

    result = {
        "complete": stopped is None,
        "stopped": stopped,
        "features": steps,
        "check": (steps[-1]["expect"] if steps else _measure(bd, bodies)) if stopped is None else None,
        "variables": variables,
    }
    if export_path and bodies:
        solids = [s for b in bodies for s in b.solids()]
        if export_path.lower().endswith((".stl",)):
            bd.export_stl(bd.Compound(solids), export_path)
        else:
            bd.export_step(bd.Compound(solids), export_path)
        result["exported"] = export_path
    return result


def _extrude(bd, f: Any, sketches: Dict[str, List[Any]], bodies: List[Any], variables) -> List[Any]:
    if f.boolean_scope:
        raise NotSimulated("explicit boolean scope")
    built = sketches.get(f.sketch)
    if built is None:
        raise NotSimulated(f"sketch {f.sketch} not built")
    faces, normal = built
    if not faces:
        raise ValueError("sketch has no closed region")
    depth = evaluate(f.depth, variables)
    tools = []
    # Extrude along the sketch plane normal (not the face's own normal,
    # which follows its loop direction); flip when asked.
    sign = -1.0 if f.opposite_direction else 1.0
    direction = bd.Vector(*normal) * sign
    for fc in faces:
        if f.end_type == "SYMMETRIC":
            tools.append(bd.extrude(fc, amount=depth / 2.0, dir=direction, both=True))
        else:
            tools.append(bd.extrude(fc, amount=depth, dir=direction))
    tool = tools[0]
    for t in tools[1:]:
        tool = tool + t
    if f.operation == "NEW":
        return bodies + list(tool.solids())
    if f.operation == "ADD":
        hit = [b for b in bodies if (b & tool).volume > 1e-9]
        rest = [b for b in bodies if b not in hit]
        merged = tool
        for b in hit:
            merged = merged + b
        return rest + list(merged.solids())
    if f.operation == "REMOVE":
        out = []
        for b in bodies:
            out.extend((b - tool).solids())
        return out
    if f.operation == "INTERSECT":
        out = []
        for b in bodies:
            out.extend((b & tool).solids())
        return out
    raise NotSimulated(f"operation {f.operation}")


def _edge_feature(bd, f: Any, bodies: List[Any], variables) -> List[Any]:
    edges = _picked_edges(bd, bodies, f)
    out = []
    for b in bodies:
        mine = [e for e in edges if any(e.is_same(x) for x in b.edges())]
        if not mine:
            out.append(b)
            continue
        if f.feature_type == "fillet":
            radius = _param(f, "radius")
            if radius is None:
                raise NotSimulated("fillet without a radius")
            out.extend(b.fillet(evaluate(radius.expression, variables), mine).solids())
        else:
            ctype = _param(f, "chamferType")
            if ctype is not None and ctype.value != "EQUAL_OFFSETS":
                raise NotSimulated(f"chamfer type {ctype.value}")
            width = _param(f, "width")
            if width is None:
                raise NotSimulated("chamfer without a width")
            out.extend(b.chamfer(evaluate(width.expression, variables), None, mine).solids())
    return out
