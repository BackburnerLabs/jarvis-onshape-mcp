"""Native Onshape Hole feature builder. [bbl-patch]

Builds the std `hole` feature (simple / counterbore / countersink; through,
blind or up-to-next; clearance, tapped or drilled) placed on sketch points.

Why the builder fills in every size field: the hole's standard (e.g. ISO,
Tapped, M16, 2.00 mm) is stored as a lookup-table path, but Onshape only
derives the diameters from it in the UI's editing logic, which does not run
for REST-created features. A tapped hole posted with only the standard path
fails with REGEN_ERROR, and the cut diameter always comes from `holeDiameter`
(the tap drill size for a tapped hole). So the builder writes the diameters
itself: from built-in ISO metric tables when it can, otherwise from the
caller's `diameter`. Each size field is written under its legacy, V2 and V3
parameter id, matching what the UI stores for a V3 hole.

Locations are sketch points (point entities and circle centres): pass the
sketch feature id (all its points) or vertex deterministic ids. Onshape also
evaluates the hidden depth / counterbore / countersink fields whatever the
style, so they are always written (REGEN_ERROR otherwise). The merge scope is
required by Onshape; the server fills in every part of the studio when the
caller gives none.
"""

from typing import Any, Dict, List, Optional, Union

from ._units import parse_angle, parse_length
from .native_feature import build_native_feature

Number = Union[int, float, str]

# ISO 261 coarse pitches (mm), keyed by nominal size "M<d>".
ISO_COARSE_PITCH = {
    "M1.6": 0.35, "M2": 0.4, "M2.5": 0.45, "M3": 0.5, "M4": 0.7, "M5": 0.8,
    "M6": 1.0, "M8": 1.25, "M10": 1.5, "M12": 1.75, "M14": 2.0, "M16": 2.0,
    "M18": 2.5, "M20": 2.5, "M22": 2.5, "M24": 3.0, "M27": 3.0, "M30": 3.5,
    "M33": 3.5, "M36": 4.0,
}

# ISO 273 clearance holes (mm): Close = fine, Normal = medium, Loose = coarse.
ISO_CLEARANCE = {
    "Close": {"M1.6": 1.7, "M2": 2.2, "M2.5": 2.7, "M3": 3.2, "M4": 4.3, "M5": 5.3,
              "M6": 6.4, "M8": 8.4, "M10": 10.5, "M12": 13, "M14": 15, "M16": 17,
              "M18": 19, "M20": 21, "M22": 23, "M24": 25, "M27": 28, "M30": 31,
              "M33": 34, "M36": 37},
    "Normal": {"M1.6": 1.8, "M2": 2.4, "M2.5": 2.9, "M3": 3.4, "M4": 4.5, "M5": 5.5,
               "M6": 6.6, "M8": 9, "M10": 11, "M12": 13.5, "M14": 15.5, "M16": 17.5,
               "M18": 20, "M20": 22, "M22": 24, "M24": 26, "M27": 30, "M30": 33,
               "M33": 36, "M36": 39},
    "Loose": {"M1.6": 2, "M2": 2.6, "M2.5": 3.1, "M3": 3.6, "M4": 4.8, "M5": 5.8,
              "M6": 7, "M8": 10, "M10": 12, "M12": 14.5, "M14": 16.5, "M16": 18.5,
              "M18": 21, "M20": 24, "M22": 26, "M24": 28, "M27": 32, "M30": 35,
              "M33": 38, "M36": 42},
}

STYLES = ("SIMPLE", "C_BORE", "C_SINK")
END_STYLES = ("THROUGH", "BLIND", "UP_TO_NEXT")
HOLE_TYPES = ("Clearance", "Tapped", "Drilled")


def _fmt_mm(v: float) -> str:
    return f"{v:g} mm"


def _iso_major(size: str) -> float:
    if not size.upper().startswith("M"):
        raise ValueError(f"ISO size must look like 'M16', got {size!r}")
    return float(size[1:])


def _iso_pitch(size: str, pitch: Optional[Number]) -> float:
    if pitch is not None:
        return parse_length(pitch).meters * 1000.0
    if size not in ISO_COARSE_PITCH:
        raise ValueError(f"No coarse pitch known for {size}; pass `pitch`")
    return ISO_COARSE_PITCH[size]


def _unified_major(size: str) -> Optional[float]:
    """Nominal major diameter (mm) of a Unified (ANSI) screw size. [bbl-patch]

    Numbered sizes: #N = 0.060 + 0.013*N in (#0..#12). Fractional sizes like
    '1/4', '5/16"', '1-1/2'; decimal inches like '0.25'. None if unparseable.
    """
    t = size.strip().lower().replace('"', "").replace("in", "").strip()
    if "/" not in t and t.count("-") == 1:  # "10-24": drop the tpi suffix
        t = t.split("-")[0]
    try:
        if t.startswith("#") or (t.isdigit() and int(t) <= 12 and "/" not in t):
            n = int(t.lstrip("#"))
            if 0 <= n <= 12:
                return round((0.060 + 0.013 * n) * 25.4, 4)
            return None
        whole = 0.0
        if "-" in t:  # 1-1/2
            w, t = t.split("-", 1)
            whole = float(w)
        if "/" in t:
            num, den = t.split("/", 1)
            return round((whole + float(num) / float(den)) * 25.4, 4)
        return round(float(t) * 25.4, 4)
    except ValueError:
        return None


def _pitch_label(p_mm: float) -> str:
    return f"{p_mm:.2f} mm"


def resolve_standard(
    standard: str,
    hole_type: str,
    size: Optional[str],
    *,
    pitch: Optional[Number] = None,
    fit: str = "Normal",
    engagement: str = "75%",
    diameter: Optional[Number] = None,
) -> Dict[str, Any]:
    """Return {lookup, holeDiameter_mm, majorDiameter_mm, tapped, notes}.

    `diameter` always wins for the cut diameter. Without it, ISO metric
    clearance (ISO 273) and tapped holes at 75% engagement (tap drill = D - P)
    are computed; anything else raises and asks for `diameter`.
    """
    notes: List[str] = []
    if hole_type not in HOLE_TYPES:
        raise ValueError(f"holeType must be one of {HOLE_TYPES}")
    override = parse_length(diameter).meters * 1000.0 if diameter is not None else None
    tapped = hole_type == "Tapped"

    if standard == "Custom":
        if override is None:
            raise ValueError("standard 'Custom' needs `diameter`")
        return {"lookup": {"standard": "Custom"}, "holeDiameter": override,
                "majorDiameter": override, "tapped": False, "notes": notes}

    if not size:
        raise ValueError(f"standard {standard!r} needs `size` (e.g. 'M16', '1/4')")
    lookup: Dict[str, Any] = {"standard": standard, "type": hole_type}

    if standard != "ISO":
        # ANSI / DIN / PEM: pass the path through; sizes must come from the caller.
        if override is None:
            raise ValueError(f"{standard} sizes are not tabulated here; pass `diameter` "
                             "(the tap drill size for a tapped hole)")
        lookup["size"] = size
        if tapped:
            if pitch is None:
                raise ValueError(f"{standard} tapped holes need `pitch` (e.g. '20 tpi')")
            lookup["pitch"] = str(pitch)
            lookup["engagement"] = engagement
        elif hole_type == "Clearance":
            lookup["fit"] = fit
        # [bbl-patch] the thread major is the screw's nominal size, not the drill.
        major = _unified_major(size) if standard == "ANSI" else None
        if major is None:
            major = override
            if tapped:
                notes.append(f"thread major for {standard} {size} not tabulated; "
                             f"using the cut diameter {override:g} mm")
        return {"lookup": lookup, "holeDiameter": override, "majorDiameter": major,
                "tapped": tapped, "notes": notes}

    if hole_type == "Drilled":
        d = override if override is not None else float(size.lstrip("Mm"))
        lookup["size"] = f"{d:g}"
        return {"lookup": lookup, "holeDiameter": d, "majorDiameter": d,
                "tapped": False, "notes": notes}

    major = _iso_major(size)
    lookup["size"] = size
    if hole_type == "Clearance":
        if fit not in ISO_CLEARANCE:
            raise ValueError("fit must be Close | Normal | Loose")
        lookup["fit"] = fit
        d = override if override is not None else ISO_CLEARANCE[fit].get(size)
        if d is None:
            raise ValueError(f"No ISO 273 clearance for {size}; pass `diameter`")
        return {"lookup": lookup, "holeDiameter": d, "majorDiameter": major,
                "tapped": False, "notes": notes}

    # Tapped
    p = _iso_pitch(size, pitch)
    lookup["pitch"] = _pitch_label(p)
    lookup["engagement"] = engagement
    if override is not None:
        d = override
    elif engagement == "75%":
        d = round(major - p, 3)
        notes.append(f"tap drill {d:g} mm = D - P (ISO standard drill for {size}x{p:g})")
    else:
        raise ValueError(f"engagement {engagement}: pass `diameter` (tap drill size)")
    return {"lookup": lookup, "holeDiameter": d, "majorDiameter": major,
            "tapped": True, "notes": notes}


def _q(pid: str, expression: str) -> Dict[str, Any]:
    return {"id": pid, "type": "quantity", "expression": expression}


def _all_versions(base: str, expression: str, versions=("", "V2", "V3")) -> List[Dict[str, Any]]:
    return [_q(base + v, expression) for v in versions]


def build_hole(
    *,
    name: str = "Hole",
    location_sketch_ids: Optional[List[str]] = None,
    location_vertex_ids: Optional[List[str]] = None,
    scope_part_ids: List[str],
    standard: str = "Custom",
    hole_type: str = "Clearance",
    size: Optional[str] = None,
    pitch: Optional[Number] = None,
    fit: str = "Normal",
    engagement: str = "75%",
    diameter: Optional[Number] = None,
    style: str = "SIMPLE",
    end_style: str = "THROUGH",
    depth: Optional[Number] = None,
    tapped_depth: Optional[Number] = None,
    cbore_diameter: Optional[Number] = None,
    cbore_depth: Optional[Number] = None,
    csink_diameter: Optional[Number] = None,
    csink_angle: Number = 90,
    tip_angle: Number = 118,
    opposite_direction: bool = False,
) -> Dict[str, Any]:
    """Return {payload, resolved} for a native `hole` feature."""
    if style not in STYLES:
        raise ValueError(f"style must be one of {STYLES}")
    if end_style not in END_STYLES:
        raise ValueError(f"endStyle must be one of {END_STYLES}")
    if not (location_sketch_ids or location_vertex_ids):
        raise ValueError("Give locationSketchIds (sketch with point entities) or locationVertexIds")
    if not scope_part_ids:
        raise ValueError("scope_part_ids is empty: the hole needs parts to cut")
    if end_style == "BLIND" and depth is None:
        raise ValueError("endStyle BLIND needs `depth`")
    if style == "C_BORE" and (cbore_diameter is None or cbore_depth is None):
        raise ValueError("style C_BORE needs cBoreDiameter and cBoreDepth")
    if style == "C_SINK" and csink_diameter is None:
        raise ValueError("style C_SINK needs cSinkDiameter")

    res = resolve_standard(standard, hole_type, size, pitch=pitch, fit=fit,
                           engagement=engagement, diameter=diameter)
    hole_d = res["holeDiameter"]

    queries: List[Dict[str, Any]] = []
    for sid in location_sketch_ids or []:
        queries.append({"createdBy": sid, "entityType": "VERTEX", "bodyType": "POINT"})
    if location_vertex_ids:
        queries.append({"deterministicIds": list(location_vertex_ids)})

    params: List[Dict[str, Any]] = [
        {"id": "holeVersion", "type": "enum", "enumName": "HoleVersion", "value": "V3"},
        {"id": "style", "type": "enum", "enumName": "HoleStyle", "value": style},
        {"id": "styleV2", "type": "enum", "enumName": "HoleStyle", "value": style},
        {"id": "endStyle", "type": "enum", "enumName": "HoleEndStyle", "value": end_style},
        {"id": "endStyleV2", "type": "enum", "enumName": "HoleEndStyleV2", "value": end_style},
        {"id": "oppositeDirection", "type": "boolean", "value": bool(opposite_direction)},
        {"id": "standardTappedOrClearance", "type": "lookup", "value": res["lookup"]},
        {"id": "locations", "type": "query", "queries": queries},
        {"id": "scope", "type": "query", "queries": [{"deterministicIds": list(scope_part_ids)}]},
        _q("majorDiameter", _fmt_mm(res["majorDiameter"])),
    ]
    if standard in ("ISO", "DIN"):
        params += [{"id": "threadStandard", "type": "enum", "enumName": "ThreadStandard", "value": "ISO"},
                   {"id": "unitsSystem", "type": "enum", "enumName": "UnitsSystem", "value": "METRIC"}]
    elif standard == "ANSI":
        params += [{"id": "threadStandard", "type": "enum", "enumName": "ThreadStandard", "value": "ANSI"},
                   {"id": "unitsSystem", "type": "enum", "enumName": "UnitsSystem", "value": "INCH"}]
    else:
        params.append({"id": "unitsSystem", "type": "enum", "enumName": "UnitsSystem", "value": "METRIC"})

    params += _all_versions("holeDiameter", _fmt_mm(hole_d))
    params += _all_versions("tapDrillDiameter", _fmt_mm(hole_d))
    params += _all_versions("tipAngle", parse_angle(tip_angle).expression, ("", "V3"))

    # Onshape evaluates the depth / counterbore / countersink fields even when the
    # chosen style or termination hides them (a THROUGH hole with no holeDepth
    # fails with REGEN_ERROR), so always write them, using the caller's values
    # or UI-like defaults scaled from the hole diameter.
    major = res["majorDiameter"]
    depth_expr = parse_length(depth).expression if depth is not None else _fmt_mm(2 * major)
    params += _all_versions("holeDepth", depth_expr, ("", "V3"))
    if res["tapped"]:
        if tapped_depth is not None:
            params.append({"id": "isTappedThrough", "type": "boolean", "value": False})
            params += _all_versions("tappedDepth", parse_length(tapped_depth).expression, ("", "V3"))
        elif end_style == "THROUGH":
            params.append({"id": "isTappedThrough", "type": "boolean", "value": True})
            params += _all_versions("tappedDepth", depth_expr, ("", "V3"))
        else:
            raise ValueError("A blind tapped hole needs `tappedDepth`")
    else:
        params += _all_versions("tappedDepth", depth_expr, ("", "V3"))
    cb_d = parse_length(cbore_diameter).expression if cbore_diameter is not None else _fmt_mm(round(1.8 * major, 2))
    cb_h = parse_length(cbore_depth).expression if cbore_depth is not None else _fmt_mm(major)
    cs_d = parse_length(csink_diameter).expression if csink_diameter is not None else _fmt_mm(2 * major)
    params += _all_versions("cBoreDiameter", cb_d, ("", "V3"))
    params += _all_versions("cBoreDepth", cb_h, ("", "V3"))
    params += _all_versions("cSinkDiameter", cs_d, ("", "V3"))
    params += _all_versions("cSinkAngle", parse_angle(csink_angle).expression, ("", "V3"))

    return {"payload": build_native_feature("hole", name, params), "resolved": res}
