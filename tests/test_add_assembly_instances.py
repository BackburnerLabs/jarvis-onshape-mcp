"""[bbl-patch] add_assembly_instances groups transforms by matrix and skips identity."""

import json
from unittest.mock import AsyncMock, patch

import pytest

from onshape_mcp.server import call_tool


@pytest.mark.asyncio
async def test_transforms_grouped_and_identity_skipped():
    before = {"rootAssembly": {"instances": [{"id": "old"}]}}
    after = {"rootAssembly": {"instances": [{"id": "old"}, {"id": "a"}, {"id": "b"}, {"id": "c"}]}}
    with patch("onshape_mcp.server.assembly_manager") as am:
        am.get_assembly_definition = AsyncMock(side_effect=[before, after])
        am.add_instance = AsyncMock(return_value={})
        am.transform_occurrences = AsyncMock(return_value={})
        result = await call_tool("add_assembly_instances", {
            "documentId": "d", "workspaceId": "w", "elementId": "e",
            "partStudioElementId": "ps", "partId": "p",
            "placements": [{"x": 0, "y": 0, "z": 0}, {"x": 10}, {"x": 10}],
        })
    payload = json.loads(result[0].text)
    assert payload["ok"] is True, payload
    assert payload["instance_ids"] == ["a", "b", "c"]
    assert am.add_instance.await_count == 3
    # identity "a" skipped; "b" and "c" share one matrix -> one POST
    assert am.transform_occurrences.await_count == 1
    occs = am.transform_occurrences.await_args.args[3]
    assert [o["path"] for o in occs] == [["b"], ["c"]]
