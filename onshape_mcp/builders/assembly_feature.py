"""Generic assembly-feature builder (local addition, [bbl-patch]).

Assembly features (mate connectors, mates, groups, ...) take their
geometry references as BTMParameterQueryWithOccurrenceList-67 queries that
carry an occurrence path, not the plain Part Studio queries. This builder
reuses the native-feature parameter vocabulary and adds one parameter type:

  {"id": "...", "type": "occurrenceQuery", "queries": [OQ, ...]}

Occurrence query OQ:
  {"occurrence": ["instId", ...]}                          whole occurrence (instance)
  {"occurrence": [...], "deterministicIds": ["JHK", ...]}  faces/edges of that occurrence
  {"occurrence": [...], "deterministicIds": [...], "inference": "CENTROID"}
  {"mateConnector": "<featureId>"}                          a mate connector feature
  {"origin": true}                                          the assembly origin (verified
                                                            2026-12-04 from a UI origin mate)

Every other parameter type is passed to the native builder unchanged.
"""

from typing import Any, Dict, List

from .native_feature import build_param as _build_native_param


def build_occurrence_query(q: Dict[str, Any]) -> Dict[str, Any]:
    if q.get("origin"):
        # The UI writes the assembly origin as a feature query on "Origin"
        # with queryData ORIGIN_Z; an empty queryData does not resolve.
        return {
            "btType": "BTMFeatureQueryWithOccurrence-157",
            "featureId": "Origin",
            "path": [],
            "queryData": "ORIGIN_Z",
        }
    if "mateConnector" in q:
        return {
            "btType": "BTMFeatureQueryWithOccurrence-157",
            "featureId": q["mateConnector"],
            "path": list(q.get("occurrence", [])),
            "queryData": "",
        }
    if "occurrence" not in q:
        raise ValueError(f"Occurrence query needs 'occurrence' or 'mateConnector': {q}")
    path = list(q["occurrence"])
    if q.get("inference"):
        return {
            "btType": "BTMInferenceQueryWithOccurrence-1083",
            "inferenceType": q["inference"],
            "path": path,
            "deterministicIds": list(q.get("deterministicIds", [])),
        }
    if q.get("deterministicIds"):
        return {
            "btType": "BTMIndividualQueryWithOccurrence-811",
            "path": path,
            "deterministicIds": list(q["deterministicIds"]),
        }
    return {"btType": "BTMIndividualOccurrenceQuery-626", "path": path}


def build_assembly_param(p: Dict[str, Any]) -> Dict[str, Any]:
    if p.get("type") == "occurrenceQuery":
        return {
            "btType": "BTMParameterQueryWithOccurrenceList-67",
            "parameterId": p["id"],
            "queries": [build_occurrence_query(q) for q in p["queries"]],
        }
    if p.get("type") == "array":
        return {
            "btType": "BTMParameterArray-2025",
            "parameterId": p["id"],
            "items": [
                {"btType": "BTMArrayParameterItem-1843",
                 "parameters": [build_assembly_param(x) for x in item]}
                for item in p["items"]
            ],
        }
    return _build_native_param(p)


def build_assembly_feature(
    feature_type: str,
    name: str,
    params: List[Dict[str, Any]],
    bt_type: str = "BTMFeature-134",
) -> Dict[str, Any]:
    return {
        "feature": {
            "btType": bt_type,
            "featureType": feature_type,
            "name": name,
            "suppressed": False,
            "namespace": "",
            "parameters": [build_assembly_param(p) for p in params],
        }
    }


def build_assembly_group(name: str, instance_paths: List[List[str]]) -> Dict[str, Any]:
    """Rigid Group (BTMMateGroup-65) of occurrences.

    Parameter id verified against a Group built in the Onshape UI: it is
    `occurrencesQuery`. Posting `occurrences` is accepted but resolves to an
    empty group with featureStatus ERROR.
    """
    if len(instance_paths) < 2:
        raise ValueError("A group needs at least two occurrences")
    return build_assembly_feature(
        "mateGroup", name,
        [{"id": "occurrencesQuery", "type": "occurrenceQuery",
          "queries": [{"occurrence": list(p)} for p in instance_paths]}],
        bt_type="BTMMateGroup-65",
    )
