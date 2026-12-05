"""[bbl-patch] Tests for the one-request body probe used by feature diffs."""

from onshape_mcp.api.body_probe import parse_body_probe
from onshape_mcp.api.feature_apply import _unwrap_fsvalue
from onshape_mcp.api.geometry_diff import compute_diff


def _num(x):
    return {"btType": "BTFSValueNumber", "value": x}


def _str(x):
    return {"btType": "BTFSValueString", "value": x}


def _arr(items):
    return {"btType": "BTFSValueArray", "value": items}


def _map(d):
    return {"btType": "BTFSValueMap", "value": [{"key": _str(k), "value": v} for k, v in d.items()]}


def _body(volume, faces, edges, verts):
    return _map({
        "id": _str("JHD"),
        "volume": _num(volume),
        "faces": _arr([_arr([_str(r[0]), _str(r[1])] + [_num(v) for v in r[2:]]) for r in faces]),
        "edges": _arr([_arr([_str(r[0]), _str(r[1])] + [_num(v) for v in r[2:]]) for r in edges]),
        "verts": _arr([_arr([_num(v) for v in p]) for p in verts]),
    })


def test_parse_body_probe_matches_bodydetails_layout():
    raw = _arr([_body(
        1e-6,
        [["JHC", "PLANE", 0.005, 0.005, 0.01, 0, 0, 1, -1],
         ["JHG", "CYLINDER", 0, 0, 0, 0, 0, 1, 0.002]],
        [["JHK", "LINE", 0, 0, 0, 0.01, 0, 0]],
        [[0, 0, 0], [0.01, 0.01, 0.01]],
    )])
    bodies, mass = parse_body_probe(_unwrap_fsvalue(raw))

    assert len(bodies) == 1
    plane, cyl = bodies[0]["faces"]
    assert plane["surface"]["type"] == "plane"
    assert plane["surface"]["normal"] == {"x": 0.0, "y": 0.0, "z": 1.0}
    assert "radius" not in plane["surface"]
    assert cyl["surface"]["radius"] == 0.002
    edge = bodies[0]["edges"][0]
    assert edge["geometry"]["endPoint"]["x"] == 0.01
    assert mass == {"bodies": {"-all-": {"volume": [1e-6]}}}


def test_probe_snapshots_feed_compute_diff():
    before_raw = _arr([_body(1e-6, [["JHC", "PLANE", 0, 0, 0.01, 0, 0, 1, -1]], [], [[0, 0, 0], [0.01, 0.01, 0.01]])])
    after_raw = _arr([_body(
        2e-6,
        [["JHC", "PLANE", 0, 0, 0.01, 0, 0, 1, -1], ["JIC", "PLANE", 0, 0, 0.02, 0, 0, 1, -1]],
        [],
        [[0, 0, 0], [0.01, 0.01, 0.02]],
    )])
    b_bodies, b_mass = parse_body_probe(_unwrap_fsvalue(before_raw))
    a_bodies, a_mass = parse_body_probe(_unwrap_fsvalue(after_raw))
    diff = compute_diff(b_bodies, a_bodies, mass_before=b_mass, mass_after=a_mass)

    assert round(diff["volume_delta_mm3"], 6) == 1000.0
    assert [f["id"] for f in diff["faces_added"]] == ["JIC"]
    assert "normal +Z" in diff["faces_added"][0]["description"]
    assert diff["bbox_after_mm"]["z_max_mm"] == 20.0


def test_parse_body_probe_empty_studio():
    assert parse_body_probe([]) == ([], {})


def test_closed_edge_reports_measured_length():
    raw = _arr([_body(1e-6, [], [["JPB", "CIRCLE", 0.15, 0.01, 0, 0.15, 0.01, 0, 0.0503]], [])])
    bodies, _ = parse_body_probe(_unwrap_fsvalue(raw))
    diff = compute_diff([], bodies)
    assert round(diff["edges_added"][0]["length_mm"], 1) == 50.3


def test_parse_body_probe_accepts_string_rows():
    raw = _map({
        "id": _str("JHD"),
        "volume": _num(2e-6),
        "faces": _arr([_str("JHC,PLANE,0,0,0.01,0,0,1,-1"), _str("JHG,CYLINDER,0,0,0,0,0,1,0.002")]),
        "edges": _arr([_str("JHK,LINE,0,0,0,0.01,0,0,0.01")]),
        "verts": _arr([_str("0,0,0"), _str("0.01,0.01,0.02")]),
    })
    bodies, mass = parse_body_probe(_unwrap_fsvalue(_arr([raw])))
    plane, cyl = bodies[0]["faces"]
    assert plane["id"] == "JHC" and plane["surface"]["normal"]["z"] == 1.0
    assert cyl["surface"]["radius"] == 0.002
    assert bodies[0]["edges"][0]["geometry"]["length"] == 0.01
    assert bodies[0]["vertices"][1]["point"]["z"] == 0.02
    assert mass == {"bodies": {"-all-": {"volume": [2e-6]}}}
