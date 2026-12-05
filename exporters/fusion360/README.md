# Fusion 360 feature-list exporter

A Fusion 360 script that writes the active design's timeline as a feature list
(the JSON format in `onshape_mcp/ir/schema.py`). The MCP server rebuilds it in
Onshape as native features, instead of importing a STEP file.

## Install

In Fusion: **Utilities > Add-Ins > Scripts and Add-Ins**, then **+** next to
*My Scripts*, and pick the `FeatureListExport` folder. Run it with a design
open and choose where to save `<design>.featurelist.json`.

## Replay in Onshape

1. `simulate_feature_list` with `inputPath`: builds it locally, no Onshape
   requests. It shows where anything would stop.
2. `apply_feature_list` with `mode: plan`: lists the steps, the request count
   and anything that blocks replay.
3. `apply_feature_list` with `mode: apply` and a `statePath`. After editing
   the design in Fusion, export again and use `mode: diff`, then `mode: sync`
   with the same `statePath` to update the Part Studio in place.

## What is exported

| Fusion | Feature list |
|---|---|
| User parameters | variables (`#name` in expressions) |
| Sketches: lines, arcs, circles, points, non-rational splines | sketch on a default plane or a face/plane frame, endpoints joined with COINCIDENT |
| Offset construction planes (from a root plane or a face) | `cPlane` native feature |
| Extrude, one side or symmetric, distance | extrude (NEW / ADD / REMOVE / INTERSECT) |
| Constant-radius fillet, equal-distance chamfer | native fillet / chamfer, edges picked by a point on them |

Anything else is written as `unsupported`, so replay stops there rather than
skipping it. Sketch constraints and dimensions are not exported: sketches are
written as their solved geometry. Model parameters (`d1`, `d2`...) are written
as values; user parameters stay linked.

## Limits

- Coordinates are kept as they are. A Y-up Fusion design arrives in Onshape
  (Z-up) lying on its back, the same as a STEP import.
- Only the root component's timeline is exported. Components and joints
  (assemblies) are not.
- Form (T-spline) and base (direct-edit) features can't be rebuilt natively
  and are reported as warnings.
- An extrude that uses some of a sketch's regions gets its own sketch built
  from those region loops.

`fl_convert.py` holds the conversion logic and has no Fusion imports, so it is
tested in `tests/exporters/`. `FeatureListExport.py` only reads the design
and has to be tried inside Fusion.
