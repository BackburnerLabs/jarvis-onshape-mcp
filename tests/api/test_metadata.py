"""Tests for part metadata writes. [bbl-patch]"""

import pytest
from unittest.mock import AsyncMock

from onshape_mcp.api.metadata import PartMetadataManager

CURRENT = {
    "properties": [
        {"name": "Name", "propertyId": "pid-name", "value": "Part 1", "editable": True},
        {"name": "Part number", "propertyId": "pid-pn", "value": "", "editable": True},
        {"name": "State", "propertyId": "pid-state", "value": "IN_PROGRESS", "editable": False},
    ]
}


@pytest.mark.asyncio
async def test_set_maps_aliases_and_encodes_part_id(onshape_client):
    onshape_client.get = AsyncMock(return_value=CURRENT)
    onshape_client.post = AsyncMock(return_value={})
    mgr = PartMetadataManager(onshape_client)

    out = await mgr.set("d", "w", "e", "JF/", {"name": "Example bracket", "partNumber": "PN-0001", "State": "X", "bogus": 1})

    path = onshape_client.post.call_args[0][0]
    assert path == "/api/v6/metadata/d/d/w/w/e/e/p/JF%2F"
    body = onshape_client.post.call_args[1]["data"]
    assert body == {"properties": [
        {"propertyId": "pid-name", "value": "Example bracket"},
        {"propertyId": "pid-pn", "value": "PN-0001"},
    ]}
    assert out["set"] == {"Name": "Example bracket", "Part number": "PN-0001"}
    assert out["unknown"] == ["State (read-only)", "bogus"]


@pytest.mark.asyncio
async def test_element_rename_any_type(onshape_client):
    """[bbl-patch] Element-level Name on a Part Studio renames its tab."""
    onshape_client.get = AsyncMock(return_value={**CURRENT, "mimeType": "onshape/partstudio"})
    onshape_client.post = AsyncMock(return_value={})
    mgr = PartMetadataManager(onshape_client)

    with pytest.raises(ValueError):
        await mgr.set("d", "w", "e", None, {"name": "Renamed"})
    onshape_client.post.assert_not_called()

    out = await mgr.set("d", "w", "e", None, {"name": "Renamed"}, require_assembly=False)
    assert onshape_client.post.call_args[0][0] == "/api/v6/metadata/d/d/w/w/e/e"
    assert onshape_client.post.call_args[1]["data"] == {
        "properties": [{"propertyId": "pid-name", "value": "Renamed"}]
    }
    assert out == {"elementId": "e", "set": {"Name": "Renamed"}, "unknown": []}


@pytest.mark.asyncio
async def test_set_with_nothing_valid_does_not_post(onshape_client):
    onshape_client.get = AsyncMock(return_value=CURRENT)
    onshape_client.post = AsyncMock(return_value={})
    out = await PartMetadataManager(onshape_client).set("d", "w", "e", "JHD", {"nope": 1})
    onshape_client.post.assert_not_called()
    assert out["unknown"] == ["nope"]
