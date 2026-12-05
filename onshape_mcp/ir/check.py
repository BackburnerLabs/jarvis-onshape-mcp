"""[bbl-patch] Whole-Part-Studio geometry check: solid count, volume, bbox.

Measured once on export (the expected values) and once after replay (the
actual values), one FeatureScript request each.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from ..api.feature_apply import _unwrap_fsvalue

_CHECK_FS = """
function(context is Context, queries) {
    var solids = qAllModifiableSolidBodies();
    var n = size(evaluateQuery(context, solids));
    if (n == 0) return { "solids" : 0 };
    var bb = evBox3d(context, { "topology" : solids, "tight" : true });
    var v = evVolume(context, { "entities" : solids });
    return {
        "solids" : n,
        "volume" : v / (millimeter ^ 3),
        "min" : [bb.minCorner[0] / millimeter, bb.minCorner[1] / millimeter, bb.minCorner[2] / millimeter],
        "max" : [bb.maxCorner[0] / millimeter, bb.maxCorner[1] / millimeter, bb.maxCorner[2] / millimeter]
    };
}
"""


async def measure(featurescript: Any, document_id: str, workspace_id: str,
                  element_id: str) -> Optional[Dict[str, Any]]:
    """Return {solids, volume_mm3, bbox_mm: [minx, miny, minz, maxx, maxy, maxz]}."""
    resp = await featurescript.evaluate(document_id, workspace_id, element_id, _CHECK_FS)
    data = _unwrap_fsvalue((resp or {}).get("result"))
    if not isinstance(data, dict):
        return None
    out: Dict[str, Any] = {"solids": int(data.get("solids") or 0)}
    if out["solids"]:
        out["volume_mm3"] = round(float(data["volume"]), 6)
        out["bbox_mm"] = [round(float(v), 6) for v in list(data["min"]) + list(data["max"])]
    return out


# [bbl-patch] Blend corners differ between kernels by a few tenths of a percent.
APPROX_REL_VOLUME = 0.01


def compare(expected: Dict[str, Any], actual: Optional[Dict[str, Any]],
            *, rel_volume: float = 1e-6, bbox_tol_mm: float = 1e-3) -> List[str]:
    """Differences between two measurements; empty when they match.

    When either side is `approximate` (a local-kernel result with fillets or
    chamfers), volume may differ by up to `APPROX_REL_VOLUME`.
    """
    if expected.get("approximate") or (actual or {}).get("approximate"):
        rel_volume = max(rel_volume, APPROX_REL_VOLUME)
    if actual is None:
        return ["could not measure the result"]
    diffs: List[str] = []
    if expected.get("solids") != actual.get("solids"):
        diffs.append(f"solid count {actual.get('solids')} != expected {expected.get('solids')}")
    ev, av = expected.get("volume_mm3"), actual.get("volume_mm3")
    if ev is not None and av is not None and abs(av - ev) > rel_volume * max(abs(ev), 1.0):
        diffs.append(f"volume {av} mm3 != expected {ev} mm3")
    eb, ab = expected.get("bbox_mm"), actual.get("bbox_mm")
    if eb and ab and any(abs(a - b) > bbox_tol_mm for a, b in zip(ab, eb)):
        diffs.append(f"bbox {ab} != expected {eb}")
    return diffs
