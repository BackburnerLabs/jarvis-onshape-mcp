"""Native Loft feature builder (local addition).

Builds a public-API `loft` feature from an ordered list of profiles. Each
profile is either a sketch (all of its regions) or a planar face picked by
deterministic ID. Optional guide curves are sketch features whose edges
steer the loft between profiles.
"""

from typing import Any, Dict, List, Optional


def _sketch_region_query(sketch_feature_id: str) -> Dict[str, Any]:
    return {
        "btType": "BTMIndividualSketchRegionQuery-140",
        "queryStatement": None,
        "filterInnerLoops": False,
        "queryString": f'query = qSketchRegion(id + "{sketch_feature_id}", false);',
        "featureId": sketch_feature_id,
        "deterministicIds": [],
    }


def _face_query(face_id: str) -> Dict[str, Any]:
    return {"btType": "BTMIndividualQuery-138", "deterministicIds": [face_id]}


def _sketch_edges_query(sketch_feature_id: str) -> Dict[str, Any]:
    return {
        "btType": "BTMIndividualCreatedByQuery-137",
        "featureId": sketch_feature_id,
        "entityType": "EDGE",
        "bodyType": "WIRE",
    }


class LoftBuilder:
    """Builder for a native Onshape loft feature."""

    def __init__(
        self,
        name: str = "Loft",
        operation_type: str = "NEW",
        body_type: str = "SOLID",
    ):
        self.name = name
        self.operation_type = operation_type
        self.body_type = body_type
        self.profiles: List[Dict[str, Any]] = []
        self.guides: List[Dict[str, Any]] = []

    def add_sketch_profile(self, sketch_feature_id: str) -> "LoftBuilder":
        self.profiles.append(_sketch_region_query(sketch_feature_id))
        return self

    def add_face_profile(self, face_id: str) -> "LoftBuilder":
        self.profiles.append(_face_query(face_id))
        return self

    def add_sketch_guide(self, sketch_feature_id: str) -> "LoftBuilder":
        self.guides.append(_sketch_edges_query(sketch_feature_id))
        return self

    @staticmethod
    def _array(parameter_id: str, item_param_id: str, queries: List[Dict[str, Any]]) -> Dict[str, Any]:
        return {
            "btType": "BTMParameterArray-2025",
            "parameterId": parameter_id,
            "items": [
                {
                    "btType": "BTMArrayParameterItem-1843",
                    "parameters": [
                        {
                            "btType": "BTMParameterQueryList-148",
                            "parameterId": item_param_id,
                            "queries": [q],
                        }
                    ],
                }
                for q in queries
            ],
        }

    def build(self) -> Dict[str, Any]:
        if len(self.profiles) < 2:
            raise ValueError("A loft needs at least two profiles")
        surface = self.body_type == "SURFACE"
        params: List[Dict[str, Any]] = [
            {
                "btType": "BTMParameterEnum-145",
                "namespace": "",
                "enumName": "ExtendedToolBodyType",
                "value": self.body_type,
                "parameterId": "bodyType",
            },
            {
                "btType": "BTMParameterEnum-145",
                "namespace": "",
                "enumName": "NewBodyOperationType",
                "value": self.operation_type,
                "parameterId": "operationType",
            },
            self._array(
                "wireProfilesArray" if surface else "sheetProfilesArray",
                "wireProfileEntities" if surface else "sheetProfileEntities",
                self.profiles,
            ),
            {"btType": "BTMParameterBoolean-144", "value": True, "parameterId": "defaultScope"},
        ]
        if self.guides:
            params.append({"btType": "BTMParameterBoolean-144", "value": True, "parameterId": "addGuides"})
            params.append(self._array("guidesArray", "guideEntities", self.guides))
        return {
            "btType": "BTFeatureDefinitionCall-1406",
            "feature": {
                "btType": "BTMFeature-134",
                "featureType": "loft",
                "name": self.name,
                "suppressed": False,
                "namespace": "",
                "parameters": params,
            },
        }
