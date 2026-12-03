"""Placement math for inserting N instances of one part. [bbl-patch]

Onshape's public API cannot create assembly Linear/Circular patterns
(BTMAssemblyPatternFeature-2241 POSTs return "Not yet supported"), so
repeated parts are inserted as separate instances of the SAME part and
positioned explicitly. The BOM still shows one line with a quantity.

A placement is {x, y, z} (bare numbers mm, or unit strings) plus an optional
rotation {axis: "X"|"Y"|"Z", angleDeg}. Rotation is applied about the part's
origin, then the translation. `linear_placements` expands start + step x count.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Sequence

from ..builders._units import parse_length


def _m(v: Any) -> float:
    return parse_length(v).meters


def placement_matrix(p: Dict[str, Any]) -> List[float]:
    """16-element row-major transform (meters) for one placement."""
    axis = str(p.get("axis", "Z")).upper()
    a = math.radians(float(p.get("angleDeg", 0.0) or 0.0))
    c, s = math.cos(a), math.sin(a)
    if abs(c) < 1e-12:
        c = 0.0
    if abs(s) < 1e-12:
        s = 0.0
    if axis == "X":
        r = [[1, 0, 0], [0, c, -s], [0, s, c]]
    elif axis == "Y":
        r = [[c, 0, s], [0, 1, 0], [-s, 0, c]]
    elif axis == "Z":
        r = [[c, -s, 0], [s, c, 0], [0, 0, 1]]
    else:
        raise ValueError(f"axis must be X, Y or Z, got {axis!r}")
    tx, ty, tz = _m(p.get("x", 0)), _m(p.get("y", 0)), _m(p.get("z", 0))
    return [
        r[0][0], r[0][1], r[0][2], tx,
        r[1][0], r[1][1], r[1][2], ty,
        r[2][0], r[2][1], r[2][2], tz,
        0.0, 0.0, 0.0, 1.0,
    ]


def linear_placements(
    count: int, start: Sequence[Any], step: Sequence[Any], **rotation: Any
) -> List[Dict[str, Any]]:
    """count placements at start + i*step (mm unless unit strings)."""
    if count < 1:
        raise ValueError("count must be >= 1")
    s = [_m(v) * 1000.0 for v in start]
    d = [_m(v) * 1000.0 for v in step]
    out = []
    for i in range(count):
        p = {"x": s[0] + i * d[0], "y": s[1] + i * d[1], "z": s[2] + i * d[2]}
        p.update({k: v for k, v in rotation.items() if v is not None})
        out.append(p)
    return out


def resolve_placements(args: Dict[str, Any]) -> List[Dict[str, Any]]:
    """From tool args: explicit `placements`, or `count` + `start` + `step`."""
    if args.get("placements"):
        return list(args["placements"])
    if args.get("count"):
        return linear_placements(
            int(args["count"]),
            args.get("start", [0, 0, 0]),
            args.get("step", [0, 0, 0]),
            axis=args.get("axis"),
            angleDeg=args.get("angleDeg"),
        )
    raise ValueError("Pass `placements` or `count` (+ `start`, `step`).")
