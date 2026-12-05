"""[bbl-patch] Feature-list format: a portable, Onshape-shaped Part Studio history.

A feature list is an ordered list of native features (sketches, extrudes,
variables...) with lengths in mm and angles in degrees. It is written by
readers (Onshape today; Fusion or a local kernel later) and replayed by a
compiler that creates the same native features in a Part Studio.

Design rules:
- Shaped after Onshape's feature model, since Onshape is the target.
- Sketch entities and constraints use the same shape `create_sketch` takes
  (constraint-first), so a compiler can pass them straight through, and
  entity IDs survive the round trip.
- References to model geometry (`EntityRef`) keep the source's entity IDs and,
  when resolved, a geometric selector (point + normal) that can be matched in
  a different Part Studio.
- Anything a reader can't represent becomes an `unsupported` feature with a
  reason, never a silent drop.
"""

from __future__ import annotations

from typing import Annotated, Any, Dict, List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field

FORMAT_NAME = "feature-list"
FORMAT_VERSION = 1


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EntityRef(_Model):
    """A face/edge/body in the model, outside the sketch that uses it."""

    ids: List[str] = Field(
        default_factory=list,
        description="Source entity IDs (Onshape deterministic IDs). Only valid in the source Part Studio.",
    )
    point_mm: Optional[List[float]] = Field(
        None, description="A point on the entity, in mm. Geometric selector for replay."
    )
    normal: Optional[List[float]] = Field(
        None, description="Unit outward normal at point_mm (planar faces)."
    )
    kind: Optional[Literal["face", "edge", "vertex", "body"]] = None
    resolved: bool = Field(
        False, description="True once point_mm (and normal for faces) were measured."
    )
    default: bool = Field(
        False,
        description="Entity of a default feature (origin, Front/Top/Right): same IDs in every Part Studio.",
    )
    in_sketch: bool = Field(False, description="The entity belongs to a sketch (e.g. a sketch region).")


class PlaneRef(_Model):
    """Where a sketch sits: a default datum plane or a model face.

    For a face, the sketch's own coordinate frame is measured (`origin_mm`,
    `normal`, `x_dir`): sketch coordinates are relative to it, so replay must
    pick a face with the same frame or re-place the sketch to match.
    """

    datum: Optional[Literal["Front", "Top", "Right"]] = None
    face: Optional[EntityRef] = None
    origin_mm: Optional[List[float]] = None
    normal: Optional[List[float]] = None
    x_dir: Optional[List[float]] = None


# ---- sketch -----------------------------------------------------------------


class SketchEntity(_Model):
    """One sketch entity, in `create_sketch` constraint-first shape.

    line:   start, end
    circle: center, radius
    arc:    center, radius, start_angle, end_angle (deg, CCW from start to end)
    point:  at
    spline: control_points, degree, knots
    """

    type: Literal["line", "circle", "arc", "point", "spline"]
    id: str
    construction: bool = False
    start: Optional[List[float]] = None
    end: Optional[List[float]] = None
    center: Optional[List[float]] = None
    radius: Optional[float] = None
    start_angle: Optional[float] = None
    end_angle: Optional[float] = None
    short_arc: Optional[bool] = Field(
        None, description="Always false from readers: angles are exact, not a short-way guess."
    )
    reversed: Optional[bool] = Field(
        None,
        description=(
            "Arc only: the source arc runs clockwise, so its `.start`/`.end` "
            "sub-points are this arc's CCW end/start."
        ),
    )
    at: Optional[List[float]] = None
    control_points: Optional[List[List[float]]] = None
    degree: Optional[int] = None
    knots: Optional[List[float]] = None


class SketchConstraint(_Model):
    """One sketch constraint, in `create_sketch` shape.

    `entities` holds local refs (`id`, `id.start`, `id.end`, `id.center`).
    `external` holds refs to model geometry outside the sketch.
    """

    type: str
    id: Optional[str] = None
    entities: List[str] = Field(default_factory=list)
    value: Optional[str] = Field(None, description="Dimension expression, e.g. '10 mm' or '#width'.")
    direction: Optional[Literal["MINIMUM", "HORIZONTAL", "VERTICAL"]] = None
    external: List[EntityRef] = Field(default_factory=list)
    slots: Optional[List[str]] = Field(
        None,
        description=(
            "Parameter slot of each ref, local refs first then external "
            "(localFirst/localSecond/externalFirst/externalSecond). None means "
            "local refs fill localFirst, localSecond in order."
        ),
    )


class Sketch(_Model):
    type: Literal["sketch"] = "sketch"
    id: str
    name: str
    suppressed: bool = False
    plane: PlaneRef
    entities: List[SketchEntity] = Field(default_factory=list)
    constraints: List[SketchConstraint] = Field(default_factory=list)


# ---- solid features ---------------------------------------------------------


class Extrude(_Model):
    type: Literal["extrude"] = "extrude"
    id: str
    name: str
    suppressed: bool = False
    sketch: str = Field(description="id of the sketch feature whose regions are extruded")
    operation: Literal["NEW", "ADD", "REMOVE", "INTERSECT"] = "NEW"
    end_type: Literal["BLIND", "SYMMETRIC"] = "BLIND"
    depth: str = Field(description="Depth expression, e.g. '10 mm' or '#depth'.")
    opposite_direction: bool = False
    boolean_scope: Optional[List[EntityRef]] = Field(
        None, description="Explicit parts for ADD/REMOVE/INTERSECT. None = Onshape default scope."
    )


class Variable(_Model):
    """A Part Studio variable feature (#name = expression)."""

    type: Literal["variable"] = "variable"
    id: str
    name: str
    suppressed: bool = False
    variable: str
    variable_type: Literal["LENGTH", "ANGLE", "NUMBER", "ANY"] = "LENGTH"
    expression: str
    description: Optional[str] = None


class NativeQuery(_Model):
    """One query inside a native feature parameter.

    refs:           picked model entities (matched by geometry on replay)
    sketch_regions: all regions of a sketch feature (`feature` is its id)
    created_by:     entities a feature created (`feature`, `entity_type`, `body_type`)
    """

    kind: Literal["refs", "sketch_regions", "created_by"]
    refs: List[EntityRef] = Field(default_factory=list)
    feature: Optional[str] = None
    entity_type: Optional[str] = None
    body_type: Optional[str] = None
    filter_inner_loops: Optional[bool] = None


class NativeParam(_Model):
    """One parameter, in the shape `create_native_feature` takes, with query
    params made portable (`queries`) and feature-list params (`feature_ids`)."""

    id: str
    type: Literal[
        "enum", "quantity", "nullableQuantity", "boolean", "string",
        "query", "array", "lookup", "featureList",
    ]
    enumName: Optional[str] = None
    value: Any = None
    expression: Optional[str] = None
    isNull: Optional[bool] = None
    queries: Optional[List[NativeQuery]] = None
    items: Optional[List[List["NativeParam"]]] = None
    feature_ids: Optional[List[str]] = None


class NativeFeature(_Model):
    """Any standard Onshape feature, replayed with its exact parameters."""

    type: Literal["native"] = "native"
    id: str
    name: str
    suppressed: bool = False
    feature_type: str
    params: List[NativeParam] = Field(default_factory=list)


class Unsupported(_Model):
    """A feature the reader can't represent yet. Kept so nothing is lost silently."""

    type: Literal["unsupported"] = "unsupported"
    id: str
    name: str
    suppressed: bool = False
    feature_type: str
    reason: str
    params: Dict[str, Any] = Field(default_factory=dict)


Feature = Annotated[
    Union[Sketch, Extrude, Variable, NativeFeature, Unsupported],
    Field(discriminator="type"),
]


class FeatureList(_Model):
    format: Literal["feature-list"] = FORMAT_NAME
    version: int = FORMAT_VERSION
    units: Dict[str, str] = Field(default_factory=lambda: {"length": "mm", "angle": "deg"})
    source: Dict[str, Any] = Field(default_factory=dict)
    features: List[Feature] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    check: Optional[Dict[str, Any]] = Field(
        None,
        description="Expected result: {solids, volume_mm3, bbox_mm}. Replay compares against it.",
    )

    def summary(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for f in self.features:
            counts[f.type] = counts.get(f.type, 0) + 1
        return counts


NativeParam.model_rebuild()
