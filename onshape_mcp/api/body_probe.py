"""[bbl-patch] One-request body snapshot for feature `changes` diffs.

Replaces the `/bodydetails` + `/massproperties` pair (two GETs per snapshot,
four per feature on a cache miss) with a single FeatureScript evaluation.
The probe returns per-body faces, edges, vertices and volume, reshaped here
into the `/bodydetails` + `/massproperties` layout that
`geometry_diff.compute_diff` already consumes, so the diff output is unchanged
in shape.

Face/edge ids are transient-query strings, the same ids `/bodydetails` and
`list_entities` report.
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

from .client import OnshapeClient

# Rows come back as comma-separated strings (meters), parsed into these fields:
#   face: [id, type, ox, oy, oz, nx, ny, nz, radius]   (radius -1 = none)
#   edge: [id, type, sx, sy, sz, ex, ey, ez, length]   (length -1 = unknown)
#   vertex: [x, y, z]
# Sketch regions and construction planes are left out, as in /bodydetails.
# Plane faces report a point on the face and its outward normal; curved faces
# report their axis origin/direction (as /bodydetails does).
BODY_PROBE_FS = """
function(context is Context, queries) {
    var bodyQ = qSketchFilter(qConstructionFilter(
        qModifiableEntityFilter(qBodyType(qEverything(EntityType.BODY), [BodyType.SOLID, BodyType.SHEET])),
        ConstructionObject.NO), SketchObject.NO);
    // One string per row keeps the response small: Onshape wraps every array
    // element in its own JSON object, strings included, so a row costs one
    // wrapper instead of nine.
    var joinRow = function(r) {
        var out = "" ~ r[0];
        for (var k = 1; k < size(r); k += 1) {
            out = out ~ "," ~ r[k];
        }
        return out;
    };
    var bodies = evaluateQuery(context, bodyQ);
    var out = makeArray(size(bodies));
    for (var bi = 0; bi < size(bodies); bi += 1) {
        var body = bodies[bi];
        var vol = -1;
        try silent {
            vol = evVolume(context, {"entities": body}) / (meter ^ 3);
        }

        var faces = evaluateQuery(context, qOwnedByBody(body, EntityType.FACE));
        var faceRows = makeArray(size(faces));
        for (var i = 0; i < size(faces); i += 1) {
            var f = faces[i];
            var row = [transientQueriesToStrings(f), "OTHER", 0, 0, 0, 0, 0, 0, -1];
            try silent {
                var s = evSurfaceDefinition(context, {"face": f});
                var cs = undefined;
                if (s is Plane) {
                    row[1] = "PLANE";
                    var tp = evFaceTangentPlane(context, {"face": f, "parameter": vector(0.5, 0.5)});
                    var o = tp.origin / meter;
                    row[2] = o[0]; row[3] = o[1]; row[4] = o[2];
                    row[5] = tp.normal[0]; row[6] = tp.normal[1]; row[7] = tp.normal[2];
                } else if (s is Cylinder) {
                    row[1] = "CYLINDER"; cs = s.coordSystem; row[8] = s.radius / meter;
                } else if (s is Cone) {
                    row[1] = "CONE"; cs = s.coordSystem;
                } else if (s is Sphere) {
                    row[1] = "SPHERE"; cs = s.coordSystem; row[8] = s.radius / meter;
                } else if (s is Torus) {
                    row[1] = "TORUS"; cs = s.coordSystem; row[8] = s.radius / meter;
                } else {
                    if (s.surfaceType != undefined) { row[1] = toString(s.surfaceType); }
                    var tp2 = evFaceTangentPlane(context, {"face": f, "parameter": vector(0.5, 0.5)});
                    var o2 = tp2.origin / meter;
                    row[2] = o2[0]; row[3] = o2[1]; row[4] = o2[2];
                    row[5] = tp2.normal[0]; row[6] = tp2.normal[1]; row[7] = tp2.normal[2];
                }
                if (cs != undefined) {
                    var co = cs.origin / meter;
                    row[2] = co[0]; row[3] = co[1]; row[4] = co[2];
                    row[5] = cs.zAxis[0]; row[6] = cs.zAxis[1]; row[7] = cs.zAxis[2];
                }
            }
            faceRows[i] = joinRow(row);
        }

        var edges = evaluateQuery(context, qOwnedByBody(body, EntityType.EDGE));
        var edgeRows = makeArray(size(edges));
        for (var i = 0; i < size(edges); i += 1) {
            var ed = edges[i];
            var row = [transientQueriesToStrings(ed), "OTHER", 0, 0, 0, 0, 0, 0, -1];
            try silent {
                var c = evCurveDefinition(context, {"edge": ed});
                if (c is Line) {
                    row[1] = "LINE";
                } else if (c is Circle) {
                    row[1] = "CIRCLE";
                } else if (c is Ellipse) {
                    row[1] = "ELLIPSE";
                } else {
                    if (c.curveType != undefined) { row[1] = toString(c.curveType); }
                }
            }
            try silent {
                row[8] = evLength(context, {"entities": ed}) / meter;
            }
            try silent {
                var ends = evEdgeTangentLines(context, {"edge": ed, "parameters": [0, 1]});
                var p0 = ends[0].origin / meter;
                var p1 = ends[1].origin / meter;
                row[2] = p0[0]; row[3] = p0[1]; row[4] = p0[2];
                row[5] = p1[0]; row[6] = p1[1]; row[7] = p1[2];
            }
            edgeRows[i] = joinRow(row);
        }

        var verts = evaluateQuery(context, qOwnedByBody(body, EntityType.VERTEX));
        var vertRows = makeArray(size(verts));
        for (var i = 0; i < size(verts); i += 1) {
            var vr = [0, 0, 0];
            try silent {
                var p = evVertexPoint(context, {"vertex": verts[i]}) / meter;
                vr = [p[0], p[1], p[2]];
            }
            vertRows[i] = joinRow(vr);
        }

        out[bi] = {"id": transientQueriesToStrings(body), "volume": vol,
                   "faces": faceRows, "edges": edgeRows, "verts": vertRows};
    }
    return out;
}
""".strip()


def _row(raw: Any, text_fields: int) -> List[Any] | None:
    """A probe row: a "a,b,1.0,..." string (current probe) or a list (older shape)."""
    if isinstance(raw, list):
        return raw
    if not isinstance(raw, str):
        return None
    parts = raw.split(",")
    out: List[Any] = parts[:text_fields]
    for v in parts[text_fields:]:
        try:
            out.append(float(v))
        except ValueError:
            out.append(None)
    return out


def _pt(x: Any, y: Any, z: Any) -> Dict[str, float]:
    return {"x": float(x), "y": float(y), "z": float(z)}


def _face(row: List[Any]) -> Dict[str, Any]:
    fid, ftype, ox, oy, oz, nx, ny, nz, radius = (list(row) + [None] * 9)[:9]
    ftype = str(ftype or "OTHER").lower()
    surface: Dict[str, Any] = {"type": ftype, "origin": _pt(ox or 0, oy or 0, oz or 0)}
    axis = _pt(nx or 0, ny or 0, nz or 0)
    surface["normal" if ftype == "plane" else "axis"] = axis
    if radius is not None and float(radius) >= 0:
        surface["radius"] = float(radius)
    return {"id": fid, "surface": surface}


def _edge(row: List[Any]) -> Dict[str, Any]:
    eid, etype, sx, sy, sz, ex, ey, ez, length = (list(row) + [None] * 9)[:9]
    geometry: Dict[str, Any] = {
        "startPoint": _pt(sx or 0, sy or 0, sz or 0),
        "endPoint": _pt(ex or 0, ey or 0, ez or 0),
    }
    if length is not None and float(length) >= 0:
        geometry["length"] = float(length)  # true arc length; closed edges too
    return {"id": eid, "curve": {"type": str(etype or "OTHER").lower()}, "geometry": geometry}


def parse_body_probe(result: Any) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Turn the unwrapped probe result into (`bodies`, `mass_properties`) in
    the `/bodydetails` and `/massproperties` layouts."""
    bodies: List[Dict[str, Any]] = []
    total_volume = 0.0
    have_volume = False
    for b in result or []:
        if not isinstance(b, dict):
            continue
        bodies.append({
            "id": b.get("id"),
            "faces": [_face(r) for r in (_row(x, 2) for x in b.get("faces") or []) if r],
            "edges": [_edge(r) for r in (_row(x, 2) for x in b.get("edges") or []) if r],
            "vertices": [
                {"point": _pt(*(c or 0 for c in v[:3]))}
                for v in (_row(x, 0) for x in b.get("verts") or [])
                if v and len(v) >= 3
            ],
        })
        vol = b.get("volume")
        if isinstance(vol, (int, float)) and vol >= 0:
            total_volume += float(vol)
            have_volume = True
    mass: Dict[str, Any] = (
        {"bodies": {"-all-": {"volume": [total_volume]}}} if have_volume else {}
    )
    return bodies, mass


async def probe_bodies(
    client: OnshapeClient, document_id: str, workspace_id: str, element_id: str
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Snapshot every solid/sheet body of a Part Studio in one request."""
    from .feature_apply import _unwrap_fsvalue  # local: avoid import cycle

    path = (
        f"/api/v8/partstudios/d/{document_id}/w/{workspace_id}/e/{element_id}/featurescript"
    )
    resp = await client.post(path, data={"script": BODY_PROBE_FS})
    result = (resp or {}).get("result")
    if result is None:
        raise RuntimeError("body probe returned no result")
    return parse_body_probe(_unwrap_fsvalue(result))
