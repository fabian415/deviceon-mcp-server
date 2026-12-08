"""Toolset registry. Each toolset is a sub-package exposing register(mcp, deps).

Add a new domain (e.g. 'ota', 'container', 'audit') by creating tools/<name>/ with a
register() function and listing it here. Which toolsets are exposed is controlled by
DEVICEON_TOOLSETS, so an agent handling a diagnose ticket never sees OTA tools.
"""

from __future__ import annotations

from typing import Callable

from mcp.server.fastmcp import FastMCP

from ..actions import check_auto_confirm
from ..deps import Deps
from . import common, control, diagnose, logs, ota, publish, remote, rules, security

TOOLSETS: dict[str, Callable[[FastMCP, Deps], None]] = {
    "common": common.register,
    "diagnose": diagnose.register,
    "control": control.register,
    "logs": logs.register,
    "rules": rules.register,  # threshold alert rules (Rule Engine)
    "ota": ota.register,  # read-only: candidates, status/history, readiness, failure diagnosis
    "ota_control": ota.register_control,  # request_ota_install (one device; agent/app/image); implies 'ota'
    "ota_publish": publish.register,  # package a winget app and publish it to the App Store (needs internet)
    "remote": remote.register,  # also needs DEVICEON_ALLOW_REMOTE_COMMAND=true
    "security": security.register,  # read-only: CVEs of App Store apps / installed versions (NVD + KEV; internet)
}
# Toolsets that are useless without another one: enabling the first enables the second.
IMPLIES: dict[str, str] = {"ota_control": "ota"}


def register_toolsets(mcp: FastMCP, deps: Deps, names: tuple[str, ...]) -> list[str]:
    unknown = [n for n in names if n not in TOOLSETS]
    if unknown:
        raise RuntimeError(f"unknown toolset(s): {', '.join(unknown)}; available: {', '.join(TOOLSETS)}")
    # 'common' is always included: every other toolset needs device lookup.
    ordered = ["common"] + [n for n in names if n != "common"]
    for name, needed in IMPLIES.items():
        if name in ordered and needed not in ordered:
            ordered.insert(ordered.index(name), needed)
    for name in ordered:
        TOOLSETS[name](mcp, deps)
    if deps.actions:  # some toolset registered request_* tools that need step 2
        common.register_confirm_action(mcp, deps)
    check_auto_confirm(deps)
    return ordered
