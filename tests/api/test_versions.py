"""[bbl-patch] Unit tests for VersionManager (change summary + version creation)."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from onshape_mcp.api.versions import (
    VersionManager,
    _feature_index,
    diff_features,
    next_version_name,
)


def _feat(fid, name, params=None, suppressed=False, ftype="extrude"):
    return {
        "message": {
            "featureId": fid,
            "name": name,
            "featureType": ftype,
            "suppressed": suppressed,
            "parameters": params or [],
        }
    }


class TestDiffFeatures:
    def test_detects_all_change_kinds(self):
        old = _feature_index({"features": [
            _feat("F1", "Extrude 1", [{"value": 1}]),
            _feat("F2", "Fillet 1"),
            _feat("F3", "Sketch 1"),
            _feat("F4", "Chamfer 1"),
        ]})
        new = _feature_index({"features": [
            _feat("F1", "Extrude 1", [{"value": 2}]),
            _feat("F3", "Base Sketch"),
            _feat("F4", "Chamfer 1", suppressed=True),
            _feat("F5", "Shell 1"),
        ]})
        d = diff_features(old, new)
        assert d == {
            "added": ["Shell 1"],
            "removed": ["Fillet 1"],
            "renamed": ["Sketch 1 -> Base Sketch"],
            "edited": ["Extrude 1"],
            "suppressed": ["Chamfer 1"],
        }

    def test_node_ids_are_not_edits(self):
        old = _feature_index({"features": [_feat("F1", "E", [{"nodeId": "a", "v": 1}])]})
        new = _feature_index({"features": [_feat("F1", "E", [{"nodeId": "b", "v": 1}])]})
        assert diff_features(old, new) == {}


class TestNextVersionName:
    def test_start_only(self):
        assert next_version_name([{"name": "Start"}]) == "V1"

    def test_follows_highest_v_number(self):
        assert next_version_name([{"name": "Start"}, {"name": "V1"}, {"name": "V7"}]) == "V8"

    def test_custom_names_count(self):
        assert next_version_name([{"name": "Start"}, {"name": "Release A"}]) == "V2"


def _client(routes):
    """Mock client whose get() answers by path suffix match."""
    client = MagicMock()

    async def get(path, params=None):
        for suffix, value in routes.items():
            if path.endswith(suffix):
                return value
        raise AssertionError(f"unexpected GET {path}")

    client.get = AsyncMock(side_effect=get)
    client.post = AsyncMock(return_value={"id": "VNEW", "name": "V1"})
    return client


VERSION = {"id": "V0", "name": "Start", "createdAt": "2026-01-01T00:00:00.000+00:00",
           "microversion": "MV0", "description": ""}


def _routes(history):
    ps = {"id": "E1", "name": "Body", "type": "Part Studio"}
    return {
        "/versions": [VERSION],
        "/workspaces/W": {"parent": "V0"},
        "/w/W/documenthistory": history,
        "/v/V0/elements": [ps],
        "/w/W/elements": [{**ps, "name": "Body Renamed"},
                          {"id": "E2", "name": "Notes", "type": "Blob"}],
        "/v/V0/e/E1/features": {"features": [_feat("F1", "Extrude 1")]},
        "/w/W/e/E1/features": {"features": [_feat("F1", "Extrude 1"), _feat("F2", "Fillet 1")]},
    }


class TestSummarizeChanges:
    @pytest.mark.asyncio
    async def test_summary_and_draft(self):
        history = [
            {"date": "2026-01-02T00:00:02.000+00:00", "microversionId": "MV2",
             "description": "Rename part : Bracket"},
            {"date": "2026-01-02T00:00:01.000+00:00", "microversionId": "MV1",
             "description": "Body :: Add feature : Fillet 1"},
            {"date": "2026-01-01T00:00:00.000+00:00", "microversionId": "MV0",
             "description": "Body :: Add feature : Extrude 1"},
        ]
        mgr = VersionManager(_client(_routes(history)))
        s = await mgr.summarize_changes("D", "W")
        assert s["last_version"]["name"] == "Start"
        assert s["suggested_name"] == "V1"
        assert s["has_changes"] is True
        assert [h["description"] for h in s["history"]] == [
            "Rename part : Bracket", "Body :: Add feature : Fillet 1"]
        assert s["elements"] == {"added": ["Notes (Blob)"], "renamed": ["Body -> Body Renamed"]}
        assert s["element_changes"] == {"Body Renamed (Part Studio)": {"added": ["Fillet 1"]}}
        assert s["history_truncated"] is False

        draft = VersionManager.draft_description(s)
        assert "Body Renamed: added Fillet 1." in draft
        assert "Other: Rename part : Bracket." in draft
        assert "Add feature" not in draft

    @pytest.mark.asyncio
    async def test_no_changes(self):
        routes = _routes([{"date": VERSION["createdAt"], "microversionId": "MV0",
                           "description": "x"}])
        routes["/w/W/elements"] = routes["/v/V0/elements"]
        routes["/w/W/e/E1/features"] = routes["/v/V0/e/E1/features"]
        s = await VersionManager(_client(routes)).summarize_changes("D", "W")
        assert s["has_changes"] is False
        assert VersionManager.draft_description(s) == "No model changes since the last version."

    @pytest.mark.asyncio
    async def test_truncated_history_warns(self):
        history = [{"date": f"2026-02-01T00:00:{i:02d}.000+00:00", "microversionId": f"M{i}",
                    "description": "Body :: Edit : Extrude 1"} for i in range(50)]
        s = await VersionManager(_client(_routes(history))).summarize_changes("D", "W")
        assert s["history_truncated"] is True
        assert any("capped" in w for w in s["warnings"])


class TestCreateVersion:
    @pytest.mark.asyncio
    async def test_posts_name_and_description(self):
        client = _client({})
        await VersionManager(client).create_version("D", "W", "V1", "Added fillet")
        client.post.assert_awaited_once_with(
            "/api/v6/documents/d/D/versions",
            data={"documentId": "D", "workspaceId": "W", "name": "V1",
                  "description": "Added fillet"},
        )


class TestWebBase:
    @pytest.mark.asyncio
    async def test_enterprise_doc_uses_company_domain(self):
        client = _client({
            "/documents/D": {"isEnterpriseOwned": True, "owner": {"id": "C1"}},
            "/companies/C1": {"domainPrefix": "acme"},
        })
        client.base_url = "https://cad.onshape.com"
        assert await VersionManager(client).document_web_base("D") == "https://acme.onshape.com"

    @pytest.mark.asyncio
    async def test_personal_doc_uses_base_url(self):
        client = _client({"/documents/D": {"isEnterpriseOwned": False, "owner": {"id": "U1"}}})
        client.base_url = "https://cad.onshape.com"
        assert await VersionManager(client).document_web_base("D") == "https://cad.onshape.com"
