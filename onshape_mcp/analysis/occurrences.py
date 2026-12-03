"""Flatten an assembly definition into compact world-space occurrence rows.

[bbl-patch] `get_assembly(raw=true)` dumps Onshape's assembly definition
verbatim, with every 4x4 transform pretty-printed one number per line. That
is fine for a handful of parts and unusable for a few thousand. This module
turns the same definition into one short line per leaf occurrence (names,
part id, world origin in mm, rotation summary), or groups identical parts
with a count, so large nested assemblies fit in a model's context.

`rootAssembly.occurrences` already carries world transforms for every
occurrence at every depth (paths of instance ids); names live on the
instances of the root assembly and of each entry in `subAssemblies`, so a
path is resolved one level at a time.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple

_IDENTITY = [1.0, 0, 0, 0, 0, 1.0, 0, 0, 0, 0, 1.0, 0, 0, 0, 0, 1.0]

_AXES = {
    (1, 0, 0): "+X", (-1, 0, 0): "-X",
    (0, 1, 0): "+Y", (0, -1, 0): "-Y",
    (0, 0, 1): "+Z", (0, 0, -1): "-Z",
}


def _sub_key(d: Dict[str, Any]) -> Tuple[str, str, str]:
    return (d.get("documentId", ""), d.get("elementId", ""), d.get("configuration", "") or "")


def _index_subassemblies(definition: Dict[str, Any]) -> Dict[Tuple[str, str, str], List[Dict[str, Any]]]:
    index: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
    for sa in definition.get("subAssemblies", []) or []:
        index[_sub_key(sa)] = sa.get("instances", []) or []
        # Some responses omit configuration on the instance side; keep a
        # configuration-less alias so lookups still resolve.
        index.setdefault((sa.get("documentId", ""), sa.get("elementId", ""), ""), sa.get("instances", []) or [])
    return index


def resolve_path(
    path: List[str],
    root_instances: List[Dict[str, Any]],
    sub_index: Dict[Tuple[str, str, str], List[Dict[str, Any]]],
) -> List[Optional[Dict[str, Any]]]:
    """Return the instance dict for each id in `path` (None when unresolvable)."""
    resolved: List[Optional[Dict[str, Any]]] = []
    level = root_instances
    for inst_id in path:
        inst = next((i for i in level if i.get("id") == inst_id), None)
        resolved.append(inst)
        if inst is None:
            level = []
            continue
        if inst.get("type") == "Assembly":
            level = sub_index.get(_sub_key(inst)) or sub_index.get(
                (inst.get("documentId", ""), inst.get("elementId", ""), ""), []
            )
        else:
            level = []
    return resolved


def _strip_instance_suffix(name: str) -> str:
    # "Bracket <2>" -> "Bracket"
    if name.endswith(">") and " <" in name:
        return name[: name.rfind(" <")]
    return name


def rotation_summary(t: List[float]) -> str:
    """Describe the rotation part of a 16-element row-major transform.

    Returns "I" for identity, axis mapping like "x->-X z->-Z" when the
    rotation is axis-aligned, otherwise "rot <deg> about (ax, ay, az)".
    """
    r = [[t[0], t[1], t[2]], [t[4], t[5], t[6]], [t[8], t[9], t[10]]]
    if all(abs(r[i][j] - (1.0 if i == j else 0.0)) < 1e-6 for i in range(3) for j in range(3)):
        return "I"
    cols = [tuple(round(r[i][j]) for i in range(3)) for j in range(3)]
    if all(c in _AXES for c in cols) and all(
        abs(r[i][j] - cols[j][i]) < 1e-6 for i in range(3) for j in range(3)
    ):
        return f"x->{_AXES[cols[0]]} z->{_AXES[cols[2]]}"
    trace = r[0][0] + r[1][1] + r[2][2]
    angle = math.acos(max(-1.0, min(1.0, (trace - 1) / 2)))
    s = 2 * math.sin(angle) or 1.0
    axis = ((r[2][1] - r[1][2]) / s, (r[0][2] - r[2][0]) / s, (r[1][0] - r[0][1]) / s)
    return "rot {:.1f}deg about ({:.3f}, {:.3f}, {:.3f})".format(math.degrees(angle), *axis)


def flatten_occurrences(definition: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Leaf (part) occurrences with resolved names and world placement in mm."""
    root = definition.get("rootAssembly", {}) or {}
    root_instances = root.get("instances", []) or []
    sub_index = _index_subassemblies(definition)
    rows: List[Dict[str, Any]] = []
    for occ in root.get("occurrences", []) or []:
        path = occ.get("path", []) or []
        resolved = resolve_path(path, root_instances, sub_index)
        leaf = resolved[-1] if resolved else None
        if leaf is None or leaf.get("type") == "Assembly":
            continue
        t = occ.get("transform") or _IDENTITY
        rows.append({
            "path": path,
            "names": [_strip_instance_suffix((i or {}).get("name", "?")) for i in resolved],
            "instance": (leaf or {}).get("name", "?"),
            "partId": leaf.get("partId", ""),
            "elementId": leaf.get("elementId", ""),
            "documentId": leaf.get("documentId", ""),
            "configuration": leaf.get("configuration", "") or "",
            "origin_mm": [round(t[3] * 1000, 3), round(t[7] * 1000, 3), round(t[11] * 1000, 3)],
            "rotation": rotation_summary(t),
            "hidden": bool(occ.get("hidden", False)),
            "suppressed": bool(leaf.get("suppressed", False)),
        })
    return rows


def _fmt_xyz(v: List[float]) -> str:
    return "({:.2f}, {:.2f}, {:.2f})".format(*v)


def format_compact(rows: List[Dict[str, Any]], *, max_rows: int = 2000) -> str:
    lines = [f"{len(rows)} part occurrence(s). Origins in mm, world frame. Columns: path | partId | origin | rotation"]
    for r in rows[:max_rows]:
        flags = "".join([" [hidden]" if r["hidden"] else "", " [suppressed]" if r["suppressed"] else ""])
        lines.append(
            f"{' / '.join(r['names'])} | {r['partId']} | {_fmt_xyz(r['origin_mm'])} | {r['rotation']}{flags}"
        )
    if len(rows) > max_rows:
        lines.append(f"... {len(rows) - max_rows} more (raise maxRows or use groupByPart)")
    return "\n".join(lines)


def group_by_part(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    groups: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
    for r in rows:
        key = (r["documentId"], r["elementId"], r["partId"], r["configuration"])
        g = groups.setdefault(key, {
            "name": r["names"][-1], "partId": r["partId"], "elementId": r["elementId"],
            "count": 0, "placements": [],
        })
        g["count"] += 1
        g["placements"].append((r["origin_mm"], r["rotation"]))
    return sorted(groups.values(), key=lambda g: g["name"])


def format_grouped(groups: List[Dict[str, Any]], *, max_placements: int = 50) -> str:
    total = sum(g["count"] for g in groups)
    lines = [f"{len(groups)} unique part(s), {total} occurrence(s). Origins in mm, world frame."]
    for g in groups:
        lines.append(f"{g['count']} x {g['name']}  (partId {g['partId']}, element {g['elementId']})")
        for origin, rot in g["placements"][:max_placements]:
            lines.append(f"    {_fmt_xyz(origin)} {rot}")
        if len(g["placements"]) > max_placements:
            lines.append(f"    ... {len(g['placements']) - max_placements} more")
    return "\n".join(lines)
