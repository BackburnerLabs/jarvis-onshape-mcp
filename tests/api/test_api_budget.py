"""[bbl-patch] Tests for Onshape API request accounting and call reduction."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from onshape_mcp.api import feature_apply
from onshape_mcp.api.client import OnshapeClient, OnshapeCredentials, current_tool
from onshape_mcp.api.describe import DescribeManager, _split_probe_response
from onshape_mcp.api.feature_apply import apply_feature_and_check

D, W, E = "a" * 24, "b" * 24, "c" * 24


def _client() -> OnshapeClient:
    return OnshapeClient(OnshapeCredentials(access_key="k", secret_key="s"))


def test_normalize_path_collapses_ids():
    path = f"/api/v9/partstudios/d/{D}/w/{W}/e/{E}/features/featureid/Fx1"
    assert (
        OnshapeClient._normalize_path(path)
        == "/api/v9/partstudios/d/{id}/w/{id}/e/{id}/features/featureid/{fid}"
    )


@pytest.mark.parametrize("node_id", ["MP08F+5HLfqrt1bo+", "M2mWpmx/rXEgYvKKa"])
def test_normalize_path_collapses_instance_node_ids(node_id):
    # [bbl-patch] every instance delete groups under one endpoint, whatever the id holds
    path = f"/api/v9/assemblies/d/{D}/w/{W}/e/{E}/instance/nodeid/{node_id}"
    assert (
        OnshapeClient._normalize_path(path)
        == "/api/v9/assemblies/d/{id}/w/{id}/e/{id}/instance/nodeid/{nid}"
    )


def test_normalize_path_feature_id_with_slash_and_query():
    path = f"/api/v9/assemblies/d/{D}/w/{W}/e/{E}/features/featureid/M/oGcjeGI1ZNk99hX?x=1"
    assert (
        OnshapeClient._normalize_path(path)
        == "/api/v9/assemblies/d/{id}/w/{id}/e/{id}/features/featureid/{fid}?x=1"
    )


def test_usage_summary_counts_by_tool_and_endpoint_and_resets():
    c = _client()
    token = current_tool.set("create_extrude")
    try:
        c._record_call("POST", f"/api/v9/partstudios/d/{D}/w/{W}/e/{E}/features")
        c._record_call("GET", f"/api/v9/partstudios/d/{D}/w/{W}/e/{E}/bodydetails")
    finally:
        current_tool.reset(token)
    c._record_call("GET", f"/api/v9/partstudios/d/{D}/w/{W}/e/{E}/bodydetails")

    usage = c.usage_summary(reset=True)
    assert usage["total"] == 3
    assert usage["by_tool"] == {"create_extrude": 2, "(none)": 1}
    assert usage["by_endpoint"]["GET /api/v9/partstudios/d/{id}/w/{id}/e/{id}/bodydetails"] == 2
    assert c.usage_summary()["total"] == 0


def test_split_probe_response_wraps_each_section():
    resp = {
        "result": {
            "value": [
                {"key": {"value": "bbox"}, "value": {"value": ["box"]}},
                {"key": {"value": "areas"}, "value": {"value": []}},
            ]
        }
    }
    out = _split_probe_response(resp)
    assert out == {
        "bbox": {"result": {"value": ["box"]}},
        "areas": {"result": {"value": []}},
    }
    assert _split_probe_response({}) == {}


@pytest.mark.asyncio
async def test_describe_defaults_to_one_view_and_one_probe():
    entities = MagicMock()
    entities.list_entities = AsyncMock(return_value={"bodies": []})
    renderer = MagicMock()
    renderer.render_part_studio_views = AsyncMock(return_value=[])
    fs = MagicMock()
    fs.evaluate = AsyncMock(return_value={"result": {"value": []}})
    fs.get_bounding_box = AsyncMock()
    measurements = MagicMock()
    measurements.mass_properties_part_studio = AsyncMock(return_value={})
    partstudio = MagicMock()
    partstudio.get_features = AsyncMock(return_value={})

    dm = DescribeManager(
        MagicMock(), entities=entities, renderer=renderer,
        measurements=measurements, featurescript=fs, partstudio=partstudio,
    )
    await dm.describe_part_studio(D, W, E)
    assert renderer.render_part_studio_views.await_args.kwargs["views"] == ["iso"]
    assert fs.evaluate.await_count == 1
    fs.get_bounding_box.assert_not_awaited()

    renderer.render_part_studio_views.reset_mock()
    await dm.describe_part_studio(D, W, E, views=[])
    renderer.render_part_studio_views.assert_not_awaited()


def _probe_client():
    """Fake client: feature POSTs bump write_seq, FS probes return one box body."""
    client = MagicMock()
    client.write_seq = 0
    client.probe_calls = 0

    async def post(path, data=None, params=None):
        if path.endswith("/featurescript"):
            client.probe_calls += 1
            return {"result": {"btType": "BTFSValueArray", "value": []}}
        client.write_seq += 1
        return {"featureState": {"featureStatus": "OK"}, "feature": {"featureId": "F"}}

    client.post = AsyncMock(side_effect=post)
    client.get = AsyncMock(return_value={})
    return client


@pytest.mark.asyncio
async def test_track_changes_uses_one_probe_per_snapshot_and_reuses_it():
    feature_apply._SNAPSHOT_CACHE.clear()
    client = _probe_client()

    await apply_feature_and_check(client, D, W, E, {"feature": {}}, track_changes=True)
    assert client.probe_calls == 2  # before + after
    client.get.assert_not_awaited()  # no bodydetails / massproperties

    client.probe_calls = 0
    await apply_feature_and_check(client, D, W, E, {"feature": {}}, track_changes=True)
    assert client.probe_calls == 1  # after only; before came from cache

    client.probe_calls = 0
    client.write_seq += 1  # some other write happened
    await apply_feature_and_check(client, D, W, E, {"feature": {}}, track_changes=True)
    assert client.probe_calls == 2
    feature_apply._SNAPSHOT_CACHE.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("feature", [
    {"btType": "BTMSketch-151", "featureType": "newSketch"},
    {"btType": "BTMFeature-134", "featureType": "cPlane"},
])
async def test_creating_sketch_or_plane_keeps_snapshot_current(feature):
    feature_apply._SNAPSHOT_CACHE.clear()
    client = _probe_client()
    await apply_feature_and_check(client, D, W, E, {"feature": {}}, track_changes=True)

    await apply_feature_and_check(client, D, W, E, {"feature": feature})
    client.probe_calls = 0
    await apply_feature_and_check(client, D, W, E, {"feature": {}}, track_changes=True)
    assert client.probe_calls == 1  # sketch/plane didn't invalidate the snapshot
    feature_apply._SNAPSHOT_CACHE.clear()


@pytest.mark.asyncio
async def test_updating_a_sketch_invalidates_snapshot():
    feature_apply._SNAPSHOT_CACHE.clear()
    client = _probe_client()
    await apply_feature_and_check(client, D, W, E, {"feature": {}}, track_changes=True)

    sketch = {"feature": {"btType": "BTMSketch-151", "featureType": "newSketch"}}
    await apply_feature_and_check(client, D, W, E, sketch, operation="update", feature_id="S")
    client.probe_calls = 0
    await apply_feature_and_check(client, D, W, E, {"feature": {}}, track_changes=True)
    assert client.probe_calls == 2  # edited sketch may move downstream solids
    feature_apply._SNAPSHOT_CACHE.clear()
