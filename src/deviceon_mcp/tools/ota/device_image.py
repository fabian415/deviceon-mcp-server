"""The OS image actually installed on a Linux device, read from its /etc/OEMInfo.ini.

The Portal's upgradeimg.current_version is NOT this: it is the imgBaseVer of the first package the
agent validated as installable (DeviceGroupMgmt.getDeviceUpgradeImageData), so after an upgrade it can
show e.g. "36.3" (the base of a test package) while the device runs UBUNTU24.04-JP7.2 V0.2.0.

Advantech images write /etc/OEMInfo.ini, for example:
    [AIM_Linux_Release]
    Product_Name: AIR075A1
    OS_Distro: UBUNTU24.04-JP7.2
    Dailybuild_Image_Version: V39
    Officialbuild_Image_Version: V0.2.0
    Kernel_Version: KERNEL-6.8.12
    Build_Date: 2026-09-02
"""

from __future__ import annotations

from ...deps import Deps
from ...os_login import OsLoginNeeded
from ...remote_exec import RemoteExecError, _terminal, device_label, is_windows

PATH = "/etc/OEMInfo.ini"
# printf joins the halves so the marker never appears in the echoed command line.
_MARK = "__DOMCP_OEMINFO__"
_CMD = f"printf '%s%s\\n' __DOMCP_ OEMINFO__; cat {PATH} 2>&1"

_FIELDS = {
    "os_distro": "OS_Distro",
    "image_version": "Officialbuild_Image_Version",
    "dailybuild_version": "Dailybuild_Image_Version",
    "product": "Product_Name",
    "platform": "Platform_Name",
    "kernel": "Kernel_Version",
    "build_date": "Build_Date",
}


def parse_oem_info(text: str) -> dict:
    """'Key: value' (or 'Key=value') lines -> {key: value}; [sections] are ignored."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(("[", "#", ";")):
            continue
        sep = min((i for i in (line.find(":"), line.find("=")) if i > 0), default=-1)
        if sep > 0:
            out.setdefault(line[:sep].strip(), line[sep + 1:].strip())
    return out


def _summary(raw: dict) -> dict:
    out = {k: raw[v] for k, v in _FIELDS.items() if raw.get(v)}
    if out.get("os_distro") and out.get("image_version"):
        out["version"] = f"{out['os_distro']} {out['image_version']}"   # how packages name it
    out["source"] = PATH
    return out


async def read_os_image(deps: Deps, dev: dict, timeout_sec: int = 20, retry: str = "get_ota_status") -> dict | None:
    """{version, os_distro, image_version, ...} from the device, {"error": ...} when it could not be
    read, or None when it does not apply (Windows, offline, no terminal plugin).

    The Linux terminal usually needs an OS login (os_login.py): the user may be asked with a form; without
    one, the result is {"error", "needs_os_login": true, "next_step"} and the rest of the tool still works."""
    if is_windows(dev) or not dev.get("connected"):
        return None
    if "terminal" not in [p.get("plugin") for p in dev.get("plugins") or [] if isinstance(p, dict)]:
        return None
    try:
        r = await _terminal(deps, dev.get("agentId") or dev["agentid"], _CMD, timeout_sec, windows=False,
                            device=device_label(dev), retry=retry)
    except RemoteExecError as ex:
        return {"error": f"could not read {PATH}: {ex}", "source": PATH}
    except OsLoginNeeded as ex:
        return {"error": f"could not read {PATH}: no OS login", "needs_os_login": True, "next_step": str(ex),
                "source": PATH}
    text = r.output.replace("\r\n", "\n")
    at = text.find(_MARK)
    if at < 0:
        return {"error": f"could not read {PATH}" + ("" if r.completed else " (timed out)"), "source": PATH}
    body = text[at + len(_MARK):]
    raw = parse_oem_info(body)
    if not any(raw.get(v) for v in _FIELDS.values()):   # also "cat: ...: No such file or directory"
        first = body.strip().splitlines()[:1]
        return {"error": f"{PATH} is missing or empty" + (f": {first[0][:200]}" if first else ""), "source": PATH}
    return _summary(raw)
