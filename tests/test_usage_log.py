"""[bbl-patch] Tests for the persistent Onshape usage log."""

import json
import time

import pytest

import onshape_mcp.server as server
from onshape_mcp.api.client import (
    OnshapeClient,
    OnshapeCredentials,
    current_tool,
    summarize_usage_log,
    usage_log_path_from_env,
)


def _client(log_path):
    c = OnshapeClient(OnshapeCredentials(access_key="a", secret_key="b"))
    c.usage_log_path = log_path
    return c


def test_env_controls_log_path(monkeypatch, tmp_path):
    monkeypatch.setenv("ONSHAPE_USAGE_LOG", "off")
    assert usage_log_path_from_env() is None
    monkeypatch.setenv("ONSHAPE_USAGE_LOG", str(tmp_path / "u.jsonl"))
    assert usage_log_path_from_env() == tmp_path / "u.jsonl"


def test_record_call_appends_normalized_line(tmp_path):
    log = tmp_path / "sub" / "usage.jsonl"
    c = _client(log)
    token = current_tool.set("create_extrude")
    try:
        c._record_call(
            "POST",
            "/api/v9/partstudios/d/0123456789abcdef01234567/w/0123456789abcdef01234567"
            "/e/0123456789abcdef01234567/features?rollbackBarIndex=3",
        )
    finally:
        current_tool.reset(token)
    rec = json.loads(log.read_text(encoding="utf-8").strip())
    assert rec["tool"] == "create_extrude"
    assert rec["method"] == "POST"
    assert rec["endpoint"] == "/api/v9/partstudios/d/{id}/w/{id}/e/{id}/features"
    assert "run" in rec and "t" in rec


def test_disabled_log_writes_nothing(tmp_path):
    c = _client(None)
    c._record_call("GET", "/api/documents")
    assert list(tmp_path.iterdir()) == []


def test_summary_filters_by_time_and_skips_bad_lines(tmp_path):
    log = tmp_path / "usage.jsonl"
    now = time.time()
    rows = [
        {"t": now - 10 * 86400, "run": "1", "tool": "old", "method": "GET", "endpoint": "/a"},
        {"t": now - 60, "run": "2", "tool": "render", "method": "GET", "endpoint": "/b"},
        {"t": now - 30, "run": "2", "tool": "render", "method": "GET", "endpoint": "/b"},
        {"t": now - 5, "run": "3", "tool": "get_parts", "method": "GET", "endpoint": "/c"},
    ]
    log.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n", encoding="utf-8")

    everything = summarize_usage_log(log)
    assert everything["total"] == 4

    recent = summarize_usage_log(log, since_epoch=now - 86400)
    assert recent["total"] == 3
    assert recent["server_runs"] == 2
    assert recent["by_tool"] == {"render": 2, "get_parts": 1}
    assert recent["by_endpoint"]["GET /b"] == 2


@pytest.mark.asyncio
async def test_get_api_usage_log_days(monkeypatch, tmp_path):
    log = tmp_path / "usage.jsonl"
    log.write_text(
        json.dumps({"t": time.time(), "run": "1", "tool": "get_parts", "method": "GET", "endpoint": "/x"}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(server.client, "usage_log_path", log)
    result = await server.call_tool("get_api_usage", {"log_days": 7})
    text = result[0].text
    assert "usage log (last 7 day(s)): 1" in text
    assert "get_parts" in text

    monkeypatch.setattr(server.client, "usage_log_path", None)
    result = await server.call_tool("get_api_usage", {"log_days": 7})
    assert "disabled" in result[0].text
