"""[bbl-patch] Request-count budgets: read cache, batch features, mate naming."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from onshape_mcp import server
from onshape_mcp.api.client import OnshapeClient, OnshapeCredentials
from onshape_mcp.api.feature_apply import FeatureApplyResult

D, W, E = "a" * 24, "b" * 24, "c" * 24
FEATURES = f"/api/v9/partstudios/d/{D}/w/{W}/e/{E}/features"
FS = f"/api/v8/partstudios/d/{D}/w/{W}/e/{E}/featurescript"


def _client(ttl="120", monkeypatch=None):
    if monkeypatch is not None:
        monkeypatch.setenv("ONSHAPE_READ_CACHE_TTL", ttl)
    c = OnshapeClient(OnshapeCredentials(access_key="k", secret_key="s"))
    http = MagicMock()

    def _resp(payload):
        r = MagicMock()
        r.status_code = 200
        r.content = b"x"
        r.json = MagicMock(return_value=payload)
        r.raise_for_status = MagicMock()
        return r

    http.get = AsyncMock(side_effect=lambda url, **kw: _resp({"url": url, "n": http.get.await_count}))
    http.post = AsyncMock(side_effect=lambda url, **kw: _resp({"posted": url}))
    http.delete = AsyncMock(side_effect=lambda url, **kw: _resp({}))
    c._client = http
    c._ensure_client = lambda: None
    return c, http


# --- read cache ---------------------------------------------------------------

@pytest.mark.asyncio
async def test_repeat_model_read_is_served_from_cache(monkeypatch):
    c, http = _client(monkeypatch=monkeypatch)
    first = await c.get(FEATURES)
    second = await c.get(FEATURES)
    assert first == second
    assert http.get.await_count == 1
    assert c.usage_summary()["total"] == 1
    assert c.usage_summary()["cache_hits"] == 1


@pytest.mark.asyncio
async def test_a_write_invalidates_cached_reads(monkeypatch):
    c, http = _client(monkeypatch=monkeypatch)
    await c.get(FEATURES)
    await c.post(FEATURES, data={"feature": {}})
    await c.get(FEATURES)
    assert http.get.await_count == 2


@pytest.mark.asyncio
async def test_cached_value_is_a_copy(monkeypatch):
    c, _ = _client(monkeypatch=monkeypatch)
    first = await c.get(FEATURES)
    first["n"] = "mutated"
    assert (await c.get(FEATURES))["n"] != "mutated"


@pytest.mark.asyncio
async def test_ttl_zero_disables_cache(monkeypatch):
    c, http = _client(ttl="0", monkeypatch=monkeypatch)
    await c.get(FEATURES)
    await c.get(FEATURES)
    assert http.get.await_count == 2


@pytest.mark.asyncio
async def test_polling_endpoints_are_not_cached(monkeypatch):
    c, http = _client(monkeypatch=monkeypatch)
    path = "/api/v6/translations/" + "f" * 24
    await c.get(path)
    await c.get(path)
    assert http.get.await_count == 2


@pytest.mark.asyncio
async def test_featurescript_eval_is_cached_per_script(monkeypatch):
    c, http = _client(monkeypatch=monkeypatch)
    await c.post(FS, data={"script": "function(context is Context, queries) { return 1; }"})
    await c.post(FS, data={"script": "function(context is Context, queries) { return 1; }"})
    await c.post(FS, data={"script": "function(context is Context, queries) { return 2; }"})
    assert http.post.await_count == 2
    assert c.write_seq == 0  # evaluations are not writes


# --- build_features -------------------------------------------------------------

def test_resolve_step_refs():
    refs = {"0": "F0", "base": "FB"}
    out = server._resolve_step_refs(
        {"a": "$0", "b": ["$base", "x$0"], "c": {"d": "$base"}, "e": 3}, refs
    )
    assert out == {"a": "F0", "b": ["FB", "x$0"], "c": {"d": "FB"}, "e": 3}
    with pytest.raises(KeyError):
        server._resolve_step_refs("$missing", refs)


def _ok(fid, ok=True):
    return FeatureApplyResult(
        ok=ok, status="OK" if ok else "ERROR", feature_id=fid,
        feature_name=fid, feature_type="x", error_message=None if ok else "boom",
    )


@pytest.mark.asyncio
async def test_build_features_chains_refs_and_diffs_once():
    applied = []

    async def fake_apply(client, d, w, e, payload, **kw):
        applied.append((payload, kw))
        return _ok(f"F{len(applied) - 1}")

    with patch("onshape_mcp.server.apply_feature_and_check", new=AsyncMock(side_effect=fake_apply)), \
         patch("onshape_mcp.server.batch_snapshot_before", new=AsyncMock(return_value=([], {}))) as before, \
         patch("onshape_mcp.server.batch_changes", new=AsyncMock(return_value={"summary": "volume +1.0 mm³"})) as after:
        out = await server.call_tool("build_features", {
            "documentId": D, "workspaceId": W, "elementId": E,
            "steps": [
                {"tool": "create_native_feature", "ref": "body",
                 "args": {"featureType": "extrude", "name": "A", "parameters": []}},
                {"tool": "create_native_feature",
                 "args": {"featureType": "fillet", "name": "B", "parameters": [
                     {"id": "entities", "type": "query", "queries": [{"createdBy": "$body", "entityType": "EDGE"}]},
                 ]}},
            ],
        })
    payload = json.loads(out[0].text)
    assert payload["ok"] is True
    assert [s["feature_id"] for s in payload["steps"]] == ["F0", "F1"]
    assert payload["changes"]["summary"].startswith("volume")
    assert all(kw["track_changes"] is False for _, kw in applied)
    assert "F0" in json.dumps(applied[1][0])  # $body resolved
    before.assert_awaited_once()
    after.assert_awaited_once()


@pytest.mark.asyncio
async def test_build_features_stops_at_first_failure():
    results = iter([_ok("F0", ok=False), _ok("F1")])

    with patch("onshape_mcp.server.apply_feature_and_check", new=AsyncMock(side_effect=lambda *a, **k: next(results))), \
         patch("onshape_mcp.server.batch_snapshot_before", new=AsyncMock(return_value=None)), \
         patch("onshape_mcp.server.batch_changes", new=AsyncMock(return_value=None)):
        out = await server.call_tool("build_features", {
            "documentId": D, "workspaceId": W, "elementId": E,
            "steps": [
                {"tool": "create_native_feature", "args": {"featureType": "a", "name": "A", "parameters": []}},
                {"tool": "create_native_feature", "args": {"featureType": "b", "name": "B", "parameters": []}},
            ],
        })
    payload = json.loads(out[0].text)
    assert payload["ok"] is False
    assert len(payload["steps"]) == 1
    assert payload["stopped_at"] == 0


@pytest.mark.asyncio
async def test_build_features_rejects_non_feature_tools():
    out = await server.call_tool("build_features", {
        "documentId": D, "workspaceId": W, "elementId": E,
        "steps": [{"tool": "delete_document", "args": {}}],
    })
    assert "not batchable" in json.loads(out[0].text)["error"]


# --- mate naming ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_default_namer_is_reused_across_successful_calls(monkeypatch):
    server._NAMER_CACHE.clear()
    server._NAMERS_IN_USE.clear()
    fake_client = MagicMock()
    fake_client.write_seq = 5
    monkeypatch.setattr(server, "client", fake_client)
    am = MagicMock()
    am.get_assembly_definition = AsyncMock(return_value={"rootAssembly": {"features": [{"name": "Fastened 2"}]}})
    monkeypatch.setattr(server, "assembly_manager", am)

    namer = await server._default_namer(D, W, E)
    fake_client.write_seq = 8  # the mate call's own writes
    server._settle_namers([server.TextContent(type="text", text='{"ok": true}')])

    again = await server._default_namer(D, W, E)
    assert again is namer
    assert am.get_assembly_definition.await_count == 1

    server._settle_namers([server.TextContent(type="text", text='{"ok": false}')])
    await server._default_namer(D, W, E)
    assert am.get_assembly_definition.await_count == 2  # failure dropped it
    server._NAMER_CACHE.clear()
    server._NAMERS_IN_USE.clear()


@pytest.mark.asyncio
async def test_default_namer_rereads_after_foreign_write(monkeypatch):
    server._NAMER_CACHE.clear()
    server._NAMERS_IN_USE.clear()
    fake_client = MagicMock()
    fake_client.write_seq = 1
    monkeypatch.setattr(server, "client", fake_client)
    am = MagicMock()
    am.get_assembly_definition = AsyncMock(return_value={})
    monkeypatch.setattr(server, "assembly_manager", am)

    await server._default_namer(D, W, E)
    server._settle_namers([server.TextContent(type="text", text='{"ok": true}')])
    fake_client.write_seq = 2  # some other tool wrote
    await server._default_namer(D, W, E)
    assert am.get_assembly_definition.await_count == 2
    server._NAMER_CACHE.clear()
    server._NAMERS_IN_USE.clear()
