"""Tests of list_device_events (GET /v1/events/devices)."""

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from deviceon_mcp.tools import logs
from deviceon_mcp.tools.logs import events

from fake_deviceon import AGENT_ID, DID

MIN = 60_000
FREE_C = f"{AGENT_ID}/HDDMonitor/DiskInfo/Disk C:/Free Disk Space"


def _seed(fake):
    t = fake.now
    # the pair the real agent sent for a disk rule on DESKTOP-MT3CC6E (2026-11-25)
    fake.add_event(t - 5 * MIN, "error", "THRESHOLD", "THRESHOLD_CHECK_ERROR", "disk C: low",
                   {"rules": [{"min": "5120.000000", "v": "4777.000000", "n": FREE_C, "status": "oor"}]})
    fake.add_event(t - 4 * MIN, "information", "THRESHOLD", "THRESHOLD_CHECK_INFO", f"{FREE_C} normal",
                   {"rules": [{"n": FREE_C, "status": "remove"}]})
    fake.add_event(t - 30 * MIN, "warning", "DEVICE", "DEVICE_DISCONNECTED", "Device disconnected")
    fake.add_event(t - 3 * 60 * MIN, "error", "POWER", "POWER_FAIL", "too old for the default window")


async def test_lists_newest_first_with_parsed_threshold_details(deps, fake):
    _seed(fake)
    r = await events.list_device_events(deps, DID)
    assert [e["subtype"] for e in r["events"]] == ["THRESHOLD_CHECK_INFO", "THRESHOLD_CHECK_ERROR", "DEVICE_DISCONNECTED"]
    alert = r["events"][1]
    assert alert["details"] == {"threshold": [{"sensor": "HDDMonitor:/DiskInfo/Disk C:/Free Disk Space",
                                               "value": 4777, "min": 5120, "status": "out_of_range"}]}
    assert r["events"][0]["details"]["threshold"][0]["status"] == "rule_removed"
    assert "details" not in r["events"][2]          # extMsg "none"
    assert alert["category"] == "Threshold Category" and alert["time"] and "by" not in alert
    assert r["counts_by_severity"] == {"Information": 1, "Error": 1, "Warning": 1}
    assert "untrusted" in r["note"] and "truncated" not in r
    q = fake.event_queries[0]
    assert q["agentId"] == AGENT_ID and q["beginTs"] and q["endTs"] and q["orderType"] == "DESC"


async def test_minimum_level_queries_each_severity(deps, fake):
    _seed(fake)
    r = await events.list_device_events(deps, DID, level="warning")
    assert {e["severity"] for e in r["events"]} == {"Error", "Warning"}
    assert sorted(q["severity"] for q in fake.event_queries) == ["ERROR", "WARNING"]


async def test_category_contains_and_window(deps, fake):
    _seed(fake)
    r = await events.list_device_events(deps, DID, category="threshold", contains="disk C: (low)")
    assert r["returned"] == 0 and fake.event_queries[-1]["category"] == "THRESHOLD"   # text is matched literally
    r = await events.list_device_events(deps, DID, category="threshold", contains="DISK C: LOW")
    assert [e["subtype"] for e in r["events"]] == ["THRESHOLD_CHECK_ERROR"]
    r = await events.list_device_events(deps, DID, since_minutes=240, category="power")
    assert [e["subtype"] for e in r["events"]] == ["POWER_FAIL"]


async def test_truncation_and_input_checks(deps, fake):
    _seed(fake)
    r = await events.list_device_events(deps, DID, max_events=2)
    assert r["returned"] == 2 and "truncated" in r
    with pytest.raises(ToolError, match="category"):
        await events.list_device_events(deps, DID, category="nope")


async def test_tool_is_registered_read_only(deps):
    mcp = FastMCP("t")
    logs.register(mcp, deps)
    tool = {t.name: t for t in await mcp.list_tools()}["list_device_events"]
    assert tool.annotations.readOnlyHint is True
    assert "threshold" in tool.inputSchema["properties"]["category"]["enum"]
