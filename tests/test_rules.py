"""Tests of the 'rules' toolset (threshold alerts through /v1/rule-engines)."""

from dataclasses import replace

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from deviceon_mcp import actions
from deviceon_mcp.tools import register_toolsets, rules
from deviceon_mcp.tools.rules import engine

from fake_deviceon import AGENT_ID, DID, RELAY_AGENT_ID

MEM = "ProcessMonitor/System Monitor Info/usagePhysMem"


@pytest.fixture
def rdeps(deps):
    rules.register(FastMCP("test"), deps)
    return deps


async def _set(deps, **kw):
    r = await engine.request_set_alert_rule(deps, DID, **{"above": None, "below": None, **kw})
    return r, await actions.confirm_action(deps, r["confirm_token"])


async def test_memory_over_85_builds_portal_rule(rdeps, fake):
    r = await engine.request_set_alert_rule(rdeps, DID, "memory", above=85, below=None, reason="user asked")
    assert fake.rule_calls == []                       # step 1 changes nothing
    assert r["summary"]["new_rule"]["condition"] == "> 85 % for 10 s"
    assert r["summary"]["sensor"] == "ProcessMonitor:/System Monitor Info/usagePhysMem"
    assert r["summary"]["replaces"] is None and r["summary"]["current_value"] is not None

    done = await actions.confirm_action(rdeps, r["confirm_token"])
    method, body = fake.rule_calls[0]
    assert method == "POST" and body["agentId"] == AGENT_ID
    assert body["plugin"] == "ProcessMonitor" and body["sensorId"] == MEM
    # same shape as the Portal's rule editor and the real rule #403 on the test server
    assert body["rule"] == {
        "enable": "true", "valuetype": "v", "startVal": 0, "endVal": 100, "max": 85, "min": "", "unit": "%",
        "bu": "", "intervalTimeS": 60, "lastingTimeS": 10, "type": 1, "n": f"{AGENT_ID}/{MEM}", "action": [],
    }
    assert done["status"] == "saved" and done["rule"]["condition"] == "> 85 % for 10 s"


async def test_rule_types_for_below_and_band(rdeps, fake):
    await _set(rdeps, sensor="cpu", below=5)
    await _set(rdeps, sensor="memory", above=90, below=10, lasting_sec=60, notice_interval_sec=300, message="check line B")
    by_sensor = {b["sensorId"]: b["rule"] for _, b in fake.rule_calls}
    cpu = by_sensor["ProcessMonitor/System Monitor Info/CPU Usage"]
    assert cpu["type"] == 2 and cpu["min"] == 5 and cpu["max"] == ""
    mem = by_sensor[MEM]
    assert (mem["type"], mem["min"], mem["max"], mem["lastingTimeS"], mem["intervalTimeS"], mem["msg"]) == \
           (3, 10, 90, 60, 300, "check line B")
    listed = await engine.list_alert_rules(rdeps, DID)
    assert {r["condition"] for r in listed["rules"]} == {"< 5 % for 10 s", "< 10 or > 90 % for 60 s"}


async def test_second_rule_on_same_sensor_replaces_first(rdeps, fake):
    await _set(rdeps, sensor="memory", above=85)
    first = (await engine.list_alert_rules(rdeps, DID))["rules"][0]["rule_id"]
    r, _ = await _set(rdeps, sensor="memory", above=75)
    assert r["summary"]["replaces"]["rule_id"] == first
    assert any("OTHER device" in w for w in r["warnings"])
    listed = (await engine.list_alert_rules(rdeps, DID))["rules"]
    assert len(listed) == 1 and listed[0]["condition"] == "> 75 % for 10 s"


async def test_identical_rule_is_a_no_op(rdeps, fake):
    await _set(rdeps, sensor="memory", above=85)
    r = await engine.request_set_alert_rule(rdeps, DID, "memory", above=85, below=None)
    assert r["status"] == "unchanged" and "confirm_token" not in r
    assert len(fake.rule_calls) == 1


async def test_disable_keeps_rule_and_portal_action(rdeps, fake):
    # a rule created in the Portal with an automatic action
    portal_rule = engine.build_rule(AGENT_ID, MEM, 80, None, "%", 10, 60, True, "", [
        {"normal": False, "once": False, "bv": True, "n": f"{AGENT_ID}/EmbIPC/data/Disable Notification"}], None)
    fake.add_rule(AGENT_ID, "ProcessMonitor", MEM, portal_rule)
    r, _ = await _set(rdeps, sensor="memory", above=80, enabled=False)
    assert any("automatic action" in w for w in r["warnings"])
    sent = fake.rule_calls[-1][1]["rule"]
    assert sent["enable"] == "false" and sent["action"] == portal_rule["action"]
    listed = (await engine.list_alert_rules(rdeps, DID))["rules"][0]
    assert listed["enabled"] is False and listed["auto_actions"][0]["write"].endswith("Disable Notification")


async def test_warns_when_current_value_already_breaches(rdeps, fake):
    r = await engine.request_set_alert_rule(rdeps, DID, "memory", above=1, below=None)
    assert any("already breaches" in w for w in r["warnings"])


@pytest.mark.parametrize("kw, match", [
    ({}, "give 'above'"),
    ({"above": 10, "below": 20}, "must be <"),
    ({"above": 120}, "outside 0-100"),
    ({"above": 85, "lasting_sec": 5}, "lasting_sec"),
    ({"above": 85, "notice_interval_sec": 30}, "notice_interval_sec"),
    ({"above": 85, "message": "x" * 201}, "200"),
])
async def test_rejects_invalid_input(rdeps, fake, kw, match):
    with pytest.raises(ToolError, match=match):
        await engine.request_set_alert_rule(rdeps, DID, "memory", **{"above": None, "below": None, **kw})
    assert fake.rule_calls == []


async def test_rejects_unknown_and_non_numeric_sensors(rdeps, fake):
    with pytest.raises(ToolError, match="reports no sensor"):
        await engine.request_set_alert_rule(rdeps, DID, "ProcessMonitor:/System Monitor Info/nope", 1, None)
    with pytest.raises(ToolError, match="not numeric"):
        await engine.request_set_alert_rule(rdeps, DID, "Modbus_Handler:/Coils/LED0", 1, None)
    with pytest.raises(ToolError, match="no plugin"):
        await engine.request_set_alert_rule(rdeps, DID, "Jtop:/GPU/usage", 1, None)
    # DeviceOn answers an unknown sensorId with the plugin's whole payload; that must not count as found
    with pytest.raises(ToolError, match="reports no sensor"):
        await engine.request_set_alert_rule(rdeps, DID, "HDDMonitor:/DiskInfo/Disk Z:/Free Disk Space", None, 1024)
    assert fake.rule_calls == []


async def test_low_disk_space_alert_on_free_sensor(rdeps, fake):
    r = await engine.request_set_alert_rule(rdeps, DID, "HDDMonitor:/DiskInfo/Disk C:/Free Disk Space",
                                            above=None, below=5120)
    assert r["summary"]["current_value"] == 4777
    assert r["summary"]["new_rule"]["condition"] == "< 5120 MB for 10 s"
    assert any("already breaches" in w for w in r["warnings"])
    await actions.confirm_action(rdeps, r["confirm_token"])
    sent = fake.rule_calls[-1][1]
    assert sent["plugin"] == "HDDMonitor" and sent["sensorId"] == "HDDMonitor/DiskInfo/Disk C:/Free Disk Space"
    assert (sent["rule"]["type"], sent["rule"]["min"], sent["rule"]["max"], sent["rule"]["unit"]) == (2, 5120, "", "MB")
    assert sent["rule"]["endVal"] >= 10240   # Portal slider contains threshold and current value


async def test_custom_sensor_gets_slider_range_and_unit(rdeps, fake):
    r, _ = await _set(rdeps, sensor="SUSIControl:/Hardware Monitor/Temperature/CPU", above=85, unit="Cel")
    sent = fake.rule_calls[-1][1]
    assert sent["plugin"] == "SUSIControl" and sent["sensorId"] == "SUSIControl/Hardware Monitor/Temperature/CPU"
    assert sent["rule"]["unit"] == "Cel" and sent["rule"]["startVal"] == 0 and sent["rule"]["endVal"] >= 170


async def test_offline_device_saves_with_warning(rdeps, fake):
    fake.connected = False
    r = await engine.request_set_alert_rule(rdeps, DID, "memory", above=85, below=None)
    assert any("offline" in w for w in r["warnings"]) and r["confirm_token"]


async def test_delete_is_device_scoped(rdeps, fake):
    await _set(rdeps, sensor="memory", above=85)
    rid = (await engine.list_alert_rules(rdeps, DID))["rules"][0]["rule_id"]
    fake.add_rule(RELAY_AGENT_ID, "ProcessMonitor", MEM, fake.rule_calls[0][1]["rule"])  # shared with another device
    r = await engine.request_delete_alert_rule(rdeps, DID, rid)
    assert fake.rule_calls[-1][0] == "POST"   # still nothing deleted
    done = await actions.confirm_action(rdeps, r["confirm_token"])
    assert done["status"] == "deleted"
    assert fake.rule_calls[-1] == ("DELETE", {"rule_id": rid, "agentId": AGENT_ID})
    assert [d["agent_id"] for d in fake.rule_devices] == [RELAY_AGENT_ID]   # the other device keeps it


async def test_delete_refuses_rule_not_on_device(rdeps, fake):
    with pytest.raises(ToolError, match="not in effect"):
        await engine.request_delete_alert_rule(rdeps, DID, 999)


async def test_rules_toolset_registration_and_yolo(deps, fake):
    mcp = FastMCP("t")
    register_toolsets(mcp, deps, ("rules",))
    tools = {t.name: t for t in await mcp.list_tools()}
    assert set(tools) == {"list_devices", "list_alert_rules", "request_set_alert_rule",
                          "request_delete_alert_rule", "confirm_action"}
    assert all(tools[n].annotations.readOnlyHint for n in tools if n != "confirm_action")

    deps.actions.clear()
    deps.settings = replace(deps.settings, auto_confirm=frozenset({"set_alert_rule"}))
    register_toolsets(FastMCP("t2"), deps, ("rules",))
    r = await engine.request_set_alert_rule(deps, DID, "memory", above=85, below=None)
    assert r["auto_confirmed"] is True and r["status"] == "saved"
