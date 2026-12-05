"""[bbl-patch] Fusion 360 script: export the active design as a feature list.

Run it from Fusion (Utilities > Add-Ins > Scripts > + > this folder). It walks
the timeline of the root component and writes `<design>.featurelist.json`
next to a path you pick. Replay that file in Onshape with the MCP tools:
`simulate_feature_list` (free, local), then `apply_feature_list`.

Exported natively: user parameters (as variables), sketches (lines, arcs,
circles, points, non-rational splines), offset construction planes, extrudes
(one side or symmetric, distance), constant-radius fillets and equal-distance
chamfers. Everything else is written as `unsupported`, which blocks replay so
nothing is skipped silently. Form (T-spline) features, base (direct-edit)
features and a direct-modeling design are reported as warnings.

All geometry is read in model space (mm). See fl_convert.py.
"""

import json
import os
import sys
import traceback

import adsk.core
import adsk.fusion

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fl_convert as fc  # noqa: E402


def _p(pt):
    return fc.cm((pt.x, pt.y, pt.z))


def _v(vec):
    return (vec.x, vec.y, vec.z)


class Exporter:
    def __init__(self, design):
        self.design = design
        self.root = design.rootComponent
        self.units = design.unitsManager.defaultLengthUnits  # e.g. "mm"
        self.user_params = [design.userParameters.item(i) for i in range(design.userParameters.count)]
        self.user_names = {p.name for p in self.user_params}
        self.features = []
        self.warnings = []
        self.ids = {}          # Fusion entityToken -> feature id
        self.flipped = {}      # sketch feature id -> plane flipped
        self.sketch_profiles = {}  # sketch feature id -> profile count
        self.n = 0

    # -- helpers --

    def _id(self, prefix, entity=None):
        self.n += 1
        fid = f"{prefix}{self.n}"
        if entity is not None:
            try:
                self.ids[entity.entityToken] = fid
            except Exception:
                pass
        return fid

    def _expr(self, param, angle=False):
        value = param.value * (180.0 / 3.141592653589793 if angle else fc.CM_TO_MM)
        return fc.convert_expression(param.expression, value, self.user_names, self.units, angle=angle)

    def _face_ref(self, face):
        ok, normal = face.evaluator.getNormalAtPoint(face.pointOnFace)
        return {"ids": [], "kind": "face", "point_mm": _p(face.pointOnFace),
                "normal": list(fc.unit(_v(normal))), "resolved": True}

    # -- curves --

    def _curves_of_sketch(self, sk):
        out = []
        curves = sk.sketchCurves
        for ln in curves.sketchLines:
            g = ln.worldGeometry
            out.append({"type": "line", "construction": ln.isConstruction,
                        "start": _p(g.startPoint), "end": _p(g.endPoint)})
        for c in curves.sketchCircles:
            g = c.worldGeometry
            out.append({"type": "circle", "construction": c.isConstruction,
                        "center": _p(g.center), "radius": g.radius * fc.CM_TO_MM})
        for a in curves.sketchArcs:
            out.append(self._arc(a.worldGeometry, a.isConstruction))
        for s in curves.sketchFittedSplines:
            out.append(self._spline(s.worldGeometry, s.isConstruction))
        for s in curves.sketchFixedSplines:
            out.append(self._spline(s.worldGeometry, s.isConstruction))
        for s in curves.sketchControlPointSplines:
            out.append(self._spline(s.worldGeometry, s.isConstruction))
        if curves.sketchEllipses.count or curves.sketchEllipticalArcs.count or curves.sketchConicCurves.count:
            out.append({"type": "ellipse/conic"})
        for pt in sk.sketchPoints:
            if pt.connectedEntities and pt.connectedEntities.count:
                continue  # endpoints and centers are part of their curves
            if pt == sk.originPoint:
                continue
            out.append({"type": "point", "at": _p(pt.worldGeometry)})
        return out

    def _arc(self, g, construction=False):
        # Arc3D in model space; CCW about g.normal from start to end
        return {"type": "arc", "construction": construction, "center": _p(g.center),
                "radius": g.radius * fc.CM_TO_MM, "start": _p(g.startPoint), "end": _p(g.endPoint),
                "normal": _v(g.normal)}

    def _spline(self, g, construction=False):
        ok, pts, degree, knots, rational, weights, periodic = g.getData()
        return {"type": "spline", "construction": construction, "control_points": [_p(p) for p in pts],
                "degree": degree, "knots": [k * fc.CM_TO_MM for k in knots], "rational": rational or periodic}

    def _curves_of_profiles(self, profiles):
        out = []
        for prof in profiles:
            for loop in prof.profileLoops:
                for pc in loop.profileCurves:
                    g = pc.geometry  # sketch space
                    sk = prof.parentSketch
                    t = pc.geometryType
                    if t == adsk.core.Curve3DTypes.Line3DCurveType:
                        out.append({"type": "line", "start": _p(sk.sketchToModelSpace(g.startPoint)),
                                    "end": _p(sk.sketchToModelSpace(g.endPoint))})
                    elif t == adsk.core.Curve3DTypes.Circle3DCurveType:
                        out.append({"type": "circle", "center": _p(sk.sketchToModelSpace(g.center)),
                                    "radius": g.radius * fc.CM_TO_MM})
                    elif t == adsk.core.Curve3DTypes.Arc3DCurveType:
                        g2 = g.copy()
                        g2.transformBy(sk.transform)
                        out.append(self._arc(g2))
                    elif t == adsk.core.Curve3DTypes.NurbsCurve3DCurveType:
                        g2 = g.copy()
                        g2.transformBy(sk.transform)
                        out.append(self._spline(g2))
                    else:
                        out.append({"type": f"curve type {t}"})
        return out

    # -- features --

    def sketch(self, sk, name=None, curves=None, entity=None):
        fid = self._id("s", entity if entity is not None else sk)
        frame = sk.transform.getAsCoordinateSystem()  # (ok, origin, x, y, z)
        _, origin, xaxis, _, zaxis = frame
        ref = sk.referencePlane
        face = None
        if adsk.fusion.BRepFace.cast(ref):
            face = self._face_ref(adsk.fusion.BRepFace.cast(ref))
        feat, flipped = fc.sketch_feature(
            fid, name or sk.name, curves if curves is not None else self._curves_of_sketch(sk),
            origin_mm=_p(origin), normal=_v(zaxis), x_dir=_v(xaxis), face=face,
        )
        self.features.append(feat)
        self.flipped[fid] = flipped
        self.sketch_profiles[fid] = sk.profiles.count
        return fid

    def construction_plane(self, cp):
        fid = self._id("p", cp)
        d = cp.definition
        off = adsk.fusion.ConstructionPlaneOffsetDefinition.cast(d)
        if not off:
            self.features.append(fc.unsupported(fid, cp.name, "constructionPlane", type(d).__name__))
            return
        base_ent = off.planarEntity
        base = None
        if adsk.fusion.BRepFace.cast(base_ent):
            face = adsk.fusion.BRepFace.cast(base_ent)
            base = self._face_ref(face)
        else:
            plane = adsk.fusion.ConstructionPlane.cast(base_ent)
            if plane == self.root.xYConstructionPlane:
                base = {"datum": "Top"}
            elif plane == self.root.xZConstructionPlane:
                base = {"datum": "Front"}
            elif plane == self.root.yZConstructionPlane:
                base = {"datum": "Right"}
        if base is None:
            self.features.append(fc.unsupported(fid, cp.name, "constructionPlane", "offset from another plane"))
            return
        self.features.append(fc.cplane_feature(fid, cp.name, _p(cp.geometry.origin), base))

    def extrude(self, ex):
        fid = self._id("x", ex)
        if ex.extentType == adsk.fusion.FeatureExtentTypes.TwoSidesFeatureExtentType:
            return self.features.append(fc.unsupported(fid, ex.name, "extrude", "two-sided extent"))
        if ex.taperAngleOne and abs(ex.taperAngleOne.value) > 1e-12:
            return self.features.append(fc.unsupported(fid, ex.name, "extrude", "taper angle"))
        if not adsk.fusion.ProfilePlaneStartDefinition.cast(ex.startExtent):
            return self.features.append(fc.unsupported(fid, ex.name, "extrude", "offset start"))
        symmetric = ex.extentType == adsk.fusion.FeatureExtentTypes.SymmetricFeatureExtentType
        ext = ex.extentOne
        if symmetric:
            sym = adsk.fusion.SymmetricExtentDefinition.cast(ext)
            if not sym:
                return self.features.append(fc.unsupported(fid, ex.name, "extrude", "symmetric non-distance"))
            depth = self._expr(sym.distance)
            if not sym.isFullLength:
                depth = f"2 * ({depth})"
            negative = False
        else:
            dist = adsk.fusion.DistanceExtentDefinition.cast(ext)
            if not dist:
                return self.features.append(fc.unsupported(fid, ex.name, "extrude", type(ext).__name__))
            depth = self._expr(dist.distance)
            negative = dist.distance.value < 0
        if ex.participantBodies and ex.participantBodies.count:
            self.warnings.append(f"{ex.name}: participant bodies ignored (Onshape default scope)")

        profiles = ex.profile
        plist = [profiles.item(i) for i in range(profiles.count)] if hasattr(profiles, "count") else [profiles]
        plist = [adsk.fusion.Profile.cast(p) for p in plist]
        if not plist or any(p is None for p in plist):
            return self.features.append(fc.unsupported(fid, ex.name, "extrude", "non-profile input (face/text)"))
        sk = plist[0].parentSketch
        if any(p.parentSketch != sk for p in plist):
            return self.features.append(fc.unsupported(fid, ex.name, "extrude", "profiles from several sketches"))
        sid = self.ids.get(sk.entityToken)
        if sid is None or len(plist) != self.sketch_profiles.get(sid):
            # a subset of the sketch's regions: write those loops as their own sketch
            sid = self.sketch(sk, name=f"{ex.name} profile", curves=self._curves_of_profiles(plist),
                              entity=None)
        self.features.append(fc.extrude_feature(
            fid, ex.name, sid, operation=_op_name(ex.operation),
            depth_expr=depth, symmetric=symmetric, negative=negative, flipped=self.flipped.get(sid, False),
        ))

    def fillet(self, ft):
        fid = self._id("f", ft)
        sets = ft.edgeSets
        if sets.count != 1 or not adsk.fusion.ConstantRadiusFilletEdgeSet.cast(sets.item(0)):
            return self.features.append(fc.unsupported(fid, ft.name, "fillet", "not one constant-radius set"))
        es = adsk.fusion.ConstantRadiusFilletEdgeSet.cast(sets.item(0))
        pts = [_p(e.pointOnEdge) for e in _edges(es.edges)]
        self.features.append(fc.edge_feature(fid, ft.name, "fillet", pts, self._expr(es.radius)))

    def chamfer(self, ft):
        fid = self._id("c", ft)
        sets = ft.edgeSets
        es = adsk.fusion.EqualDistanceChamferEdgeSet.cast(sets.item(0)) if sets.count == 1 else None
        if not es:
            return self.features.append(fc.unsupported(fid, ft.name, "chamfer", "not one equal-distance set"))
        pts = [_p(e.pointOnEdge) for e in _edges(es.edges)]
        self.features.append(fc.edge_feature(fid, ft.name, "chamfer", pts, self._expr(es.distance)))

    # -- run --

    def run(self):
        if self.design.designType != adsk.fusion.DesignTypes.ParametricDesignType:
            self.warnings.append("direct-modeling design: no timeline to export")
            return
        for p in self.user_params:
            unit = p.unit or ""
            angle = unit in ("deg", "rad")
            value = p.value * (57.29577951308232 if angle else fc.CM_TO_MM)
            self.features.append(fc.variable_feature(
                self._id("v"), p.name, fc.convert_expression(p.expression, value, self.user_names,
                                                             self.units, angle=angle),
                angle=angle, description=p.comment or ""))
        tl = self.design.timeline
        try:
            for i in range(tl.count):
                item = tl.item(i)
                if item.isGroup:
                    continue
                ent = item.entity
                if item.isSuppressed:
                    self.warnings.append(f"{_name(ent)}: suppressed in Fusion, not exported")
                    continue
                item.rollTo(True)  # inputs (edges, profiles) as they were before this feature
                self.one(ent)
        finally:
            tl.moveToEnd()
        self.warnings.extend(self.non_root_warnings())

    def one(self, ent):
        for cls, fn in ((adsk.fusion.Sketch, self.sketch), (adsk.fusion.ExtrudeFeature, self.extrude),
                        (adsk.fusion.FilletFeature, self.fillet), (adsk.fusion.ChamferFeature, self.chamfer),
                        (adsk.fusion.ConstructionPlane, self.construction_plane)):
            obj = cls.cast(ent)
            if obj:
                return fn(obj)
        kind = getattr(ent, "objectType", type(ent).__name__).split("::")[-1]
        if kind in ("FormFeature", "BaseFeature"):
            self.warnings.append(f"{_name(ent)}: {kind} (T-spline / direct edit) can't be rebuilt natively")
        self.features.append(fc.unsupported(self._id("u", ent), _name(ent), kind, "not exported yet"))

    def non_root_warnings(self):
        if self.root.occurrences.count:
            return ["design has components: only the root component's timeline geometry is exported; "
                    "assemblies are a separate step"]
        return []

    def check(self):
        bodies = []
        for b in self.root.bRepBodies:
            if not b.isSolid:
                continue
            bb = b.boundingBox
            bodies.append({"volume_mm3": b.volume * 1000.0, "min_mm": _p(bb.minPoint), "max_mm": _p(bb.maxPoint)})
        return fc.check_from(bodies)


def _op_name(op):
    for name in fc.EXTRUDE_OPS:
        if op == getattr(adsk.fusion.FeatureOperations, name, None):
            return name
    return str(op)


def _edges(coll):
    return [adsk.fusion.BRepEdge.cast(coll.item(i)) for i in range(coll.count)]


def _name(ent):
    return getattr(ent, "name", None) or "feature"


def run(context):
    ui = None
    try:
        app = adsk.core.Application.get()
        ui = app.userInterface
        design = adsk.fusion.Design.cast(app.activeProduct)
        if not design:
            ui.messageBox("Open a design first.")
            return
        dlg = ui.createFileDialog()
        dlg.title = "Save feature list"
        dlg.filter = "Feature list (*.json)"
        dlg.initialFilename = f"{design.rootComponent.name}.featurelist.json"
        if dlg.showSave() != adsk.core.DialogResults.DialogOK:
            return
        ex = Exporter(design)
        ex.run()
        doc = fc.feature_list(ex.features, source={"app": "fusion360", "design": design.rootComponent.name,
                                                    "length_units": ex.units},
                              warnings=ex.warnings, check=ex.check())
        with open(dlg.filename, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=2)
        blocked = sum(1 for f in ex.features if f["type"] == "unsupported")
        ui.messageBox(f"Wrote {len(ex.features)} features ({blocked} unsupported) to\n{dlg.filename}"
                      + ("\n\nWarnings:\n" + "\n".join(ex.warnings) if ex.warnings else ""))
    except Exception:
        if ui:
            ui.messageBox("Export failed:\n" + traceback.format_exc())
