"""[bbl-patch] Tests for the per-call Onshape usage footer."""

import pytest
from mcp.types import TextContent

import onshape_mcp.server as server
from onshape_mcp.api.client import current_call_requests


def _fake_dispatch(n_requests):
    async def fake(name, arguments):
        # Simulate the client recording n requests during this call.
        for _ in range(n_requests):
            server.client._record_call("GET", "/api/documents")
        return [TextContent(type="text", text='{"ok": true}')]
    return fake


@pytest.fixture(autouse=True)
def fresh_counts():
    server.client.usage_summary(reset=True)
    yield
    server.client.usage_summary(reset=True)


@pytest.mark.asyncio
async def test_footer_counts_call_and_session(monkeypatch):
    monkeypatch.delenv("ONSHAPE_USAGE_FOOTER", raising=False)
    monkeypatch.setattr(server, "call_tool", _fake_dispatch(3))
    first = await server._serve_tool("list_documents", {})
    assert first[0].text == '{"ok": true}'
    assert first[-1].text == "[Onshape API: 3 requests this call, 3 this session]"

    monkeypatch.setattr(server, "call_tool", _fake_dispatch(1))
    second = await server._serve_tool("list_documents", {})
    assert second[-1].text == "[Onshape API: 1 request this call, 4 this session]"
    assert current_call_requests.get() is None


@pytest.mark.asyncio
async def test_footer_can_be_disabled(monkeypatch):
    monkeypatch.setenv("ONSHAPE_USAGE_FOOTER", "0")
    monkeypatch.setattr(server, "call_tool", _fake_dispatch(2))
    result = await server._serve_tool("list_documents", {})
    assert len(result) == 1


@pytest.mark.asyncio
async def test_no_footer_on_get_api_usage(monkeypatch):
    monkeypatch.delenv("ONSHAPE_USAGE_FOOTER", raising=False)
    result = await server._serve_tool("get_api_usage", {})
    assert len(result) == 1
    assert "Onshape API requests since" in result[0].text
