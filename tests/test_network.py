"""Tests of the network part of get_current_metrics and of measure_network_throughput."""

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from deviceon_mcp.tools.diagnose import metrics, network

from fake_deviceon import DID


async def test_current_metrics_lists_connected_adapters(deps, fake):
    r = await metrics.get_current_metrics(deps, DID)
    net = r["network"]
    by_name = {a["adapter"]: a for a in net["adapters"]}
    # Ethernet 2: usage from the fresh auto-report (send 2 % + recv 15 %), link speed from the full data
    assert by_name["Ethernet 2"] == {"adapter": "Ethernet 2", "link_mbps": 1000, "usage_pct": 17.0, "usage_mbps": 170.0,
                                     "usage_sensor": "NetMonitor:/netMonInfoList/Index2@2DEthernet 2/netUsage"}
    # localized adapter name is kept; the sensor uses DeviceOn's escaped group name
    eth = by_name["乙太網路"]
    assert eth["usage_sensor"] == "NetMonitor:/netMonInfoList/Index1@2D乙太網路/netUsage" and eth["usage_pct"] == 1.5
    # hidden: disconnected Wi-Fi, idle Hyper-V adapter (link speed overflow), idle docker bridge;
    # adapters repeated in the auto-report are listed once
    assert list(by_name) == ["Ethernet 2", "乙太網路"]
    assert net["hidden_adapters"] == 3
    assert net["usage_age_sec"] == 0 and net["adapter_info_age_sec"] == 24 * 3600
    assert not any("link speed;" in n for n in r["notes"])


async def test_busy_adapter_is_noted(deps, fake):
    fake.net_recv_mbps = lambda t: 900.0
    r = await metrics.get_current_metrics(deps, DID)
    assert any("'Ethernet 2' is at 92.0% of its link speed" in n for n in r["notes"])


async def test_current_metrics_without_full_report_still_shows_usage(deps, fake):
    fake.net_has_full_data = False
    r = await metrics.get_current_metrics(deps, DID)
    names = [a["adapter"] for a in r["network"]["adapters"]]
    assert names[0] == "Ethernet 2" and all(a["link_mbps"] is None for a in r["network"]["adapters"])
    assert any("measure_network_throughput" in n for n in r["notes"])


async def test_measure_throughput_samples_live_report(deps, fake):
    r = await network.measure_network_throughput(deps, DID, duration_sec=24)
    call = fake.intermittent_calls[-1]
    assert call["plugin"] == "NetMonitor" and call["interval"] == 2
    assert r["distinct_readings"] >= 3 and r["uploads"] > r["distinct_readings"]   # ~6 s agent refresh
    eth = r["adapters"][0]
    assert eth["adapter"] == "Ethernet 2" and eth["rate_basis"] == "pct_of_link"
    assert eth["recv_mbps"]["peak"] == 850.0 and 150.0 < eth["recv_mbps"]["avg"] < 850.0
    assert eth["send_mbps"] == {"avg": 20.0, "peak": 20.0}
    assert eth["peak_usage_pct"] == 87.0
    assert any("nearly) saturated" in n for n in r["notes"])
    assert [a["adapter"] for a in r["adapters"]] == ["Ethernet 2", "乙太網路"]
    assert r["hidden_adapters"] == 3


async def test_measure_ignores_stale_live_copy(deps, fake):
    fake.fail_intermittent = True
    with pytest.raises(ToolError, match="GetSensor"):
        await network.measure_network_throughput(deps, DID, duration_sec=10)


async def test_measure_needs_online_device(deps, fake):
    fake.connected = False
    with pytest.raises(ToolError):
        await network.measure_network_throughput(deps, DID)


def test_adapter_helpers():
    a = network.Adapter("Index3@2DvEthernet (WSL)", {"Link SpeedMbps": 4294, "netStatus": "Connected"})
    assert a.link_mbps is None and a.connected and a.virtual
    assert network.Adapter("Index7@2Dusb0", {}).name == "usb0"
    assert not network.Adapter("Index2@2DenP9p3s0", {"adapterName": "enP9p3s0"}).virtual
    assert network.Adapter("x", {"adapterName": "docker0"}).virtual


def test_zero_link_speed_is_unknown_and_not_virtual():
    a = network.Adapter("Index9@2Dwwan0", {"netStatus": "Connected", "Link SpeedMbps": 0, "sendThroughput": 0,
                                            "recvThroughput": 0, "sendDataInterval": 125_000, "recvDataInterval": 0})
    assert a.link_mbps is None and not a.virtual
