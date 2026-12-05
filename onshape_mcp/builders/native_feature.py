"""Generic native-feature builder (local addition).

Turns a compact, typed parameter list into a public-API BTMFeature-134 so any
standard Onshape feature (projectCurves, thicken, loft, fitSpline, ...) can be
created without a dedicated builder.

Parameter spec items:
  {"id": "...", "type": "enum", "enumName": "...", "value": "..."}
  {"id": "...", "type": "quantity", "expression": "1 mm"}   # or "value": 2 (real)
  {"id": "...", "type": "boolean", "value": true}
  {"id": "...", "type": "string", "value": "..."}
  {"id": "...", "type": "query", "queries": [Q, ...]}
  {"id": "...", "type": "array", "items": [[param, ...], ...]}
  {"id": "...", "type": "lookup", "value": {"standard": "ISO", ...}}   # lookup-table path
Query Q:
  {"sketchRegions": "<sketchFeatureId>"}
  {"createdBy": "<featureId>", "entityType": "EDGE"|"FACE"|"BODY"|"VERTEX"}
  {"deterministicIds": ["JHK", ...]}
"""

from typing import Any, Dict, List


def build_query(q: Dict[str, Any]) -> Dict[str, Any]:
    if "sketchRegions" in q:
        fid = q["sketchRegions"]
        return {
            "btType": "BTMIndividualSketchRegionQuery-140",
            "queryStatement": None,
            "filterInnerLoops": bool(q.get("filterInnerLoops", False)),
            "queryString": f'query = qSketchRegion(id + "{fid}", {str(bool(q.get("filterInnerLoops", False))).lower()});',
            "featureId": fid,
            "deterministicIds": [],
        }
    if "createdBy" in q:
        return {
            "btType": "BTMIndividualCreatedByQuery-137",
            "featureId": q["createdBy"],
            "entityType": q.get("entityType", "EDGE"),
            # Onshape defaults a missing bodyType to SOLID, which filters out sketch
            # wires/regions and datum-plane sheets. Sketch edges: WIRE; planes: SHEET.
            "bodyType": q.get("bodyType", "WIRE" if q.get("entityType", "EDGE") == "EDGE" else "SOLID"),
        }
    if "deterministicIds" in q:
        return {"btType": "BTMIndividualQuery-138", "deterministicIds": list(q["deterministicIds"])}
    raise ValueError(f"Unrecognized query spec: {q}")


def build_param(p: Dict[str, Any]) -> Dict[str, Any]:
    t = p["type"]
    pid = p["id"]
    if t == "enum":
        return {"btType": "BTMParameterEnum-145", "namespace": "", "enumName": p["enumName"],
                "value": p["value"], "parameterId": pid}
    if t == "quantity":
        if "expression" in p:
            return {"btType": "BTMParameterQuantity-147", "isInteger": False, "value": 0.0,
                    "units": "", "expression": str(p["expression"]), "parameterId": pid}
        return {"btType": "BTMParameterQuantity-147", "isInteger": isinstance(p["value"], int),
                "value": p["value"], "units": "", "expression": str(p["value"]), "parameterId": pid}
    if t == "nullableQuantity":
        # e.g. mate limits (limitZMin/limitZMax): a plain quantity is rejected
        # with "does not match its feature spec". [bbl-patch]
        is_null = bool(p.get("isNull", False))
        return {"btType": "BTMParameterNullableQuantity-807", "isInteger": False, "value": 0.0,
                "units": "", "expression": "" if is_null else str(p["expression"]),
                "isNull": is_null, "nullValue": "", "parameterId": pid}
    if t == "lookup":
        # Lookup-table path, e.g. the hole standard {"standard": "ISO", "type": "Tapped",
        # "size": "M16", "pitch": "2.00 mm", "engagement": "75%"}. [bbl-patch]
        return {"btType": "BTMParameterLookupTablePath-1419", "namespace": "",
                "value": dict(p["value"]), "parameterId": pid}
    if t == "boolean":
        return {"btType": "BTMParameterBoolean-144", "value": bool(p["value"]), "parameterId": pid}
    if t == "string":
        return {"btType": "BTMParameterString-149", "value": str(p["value"]), "parameterId": pid}
    if t == "query":
        return {"btType": "BTMParameterQueryList-148", "parameterId": pid,
                "queries": [build_query(q) for q in p["queries"]]}
    if t == "featureList":  # [bbl-patch] e.g. pattern/mirror "instanceFunction"
        return {"btType": "BTMParameterFeatureList-1749", "parameterId": pid,
                "featureIds": list(p["featureIds"])}
    if t == "array":
        return {"btType": "BTMParameterArray-2025", "parameterId": pid,
                "items": [{"btType": "BTMArrayParameterItem-1843",
                           "parameters": [build_param(x) for x in item]} for item in p["items"]]}
    raise ValueError(f"Unknown parameter type {t!r}")


def build_native_feature(feature_type: str, name: str, params: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "btType": "BTFeatureDefinitionCall-1406",
        "feature": {
            "btType": "BTMFeature-134",
            "featureType": feature_type,
            "name": name,
            "suppressed": False,
            "namespace": "",
            "parameters": [build_param(p) for p in params],
        },
    }
