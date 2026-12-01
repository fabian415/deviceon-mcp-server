"""OTA error codes: lookup, failure categories with remediation, and OTA event message parsing.

The code table (codes_data.py) is generated from OTALib's EErrorCode.java by
scripts/gen_ota_codes.py; regenerate it when the Java enum changes.

Where the codes show up (verified in the backend source, 2026-12):
- device_upgrade_status.error_code stores the NUMERIC code (UpgradeControllerExt.UpgradeStatus).
  The REST status endpoints turn it back into a name with EErrorCode.values()[code] (by ordinal),
  which is only right below 40 and throws for agent-side codes. So status APIs are not trusted
  for the failure reason; see client.ota_last_failed.
- OTA events (category OTA, subtype UPGRADE_DOWNLOAD / UPGRADE_DEPLOY / UPGRADE_UNINSTALL) are
  written by DeviceUpgradeEventHandler.handleEvent with the right reason:
      "<pkgName> #TK#deploy finished#TK##TK#. Result:#TK# (<errNo>)#TK#<EErrorCode message>#TK##TK#.#TK#"
  optionally followed by "\\n<installer output>" (swResult). #TK# marks translatable parts.
  Severity Error = failed, Warning = PACKAGE_EXIST / VERSION_NOT_MATCHED, Information = success.
"""

from __future__ import annotations

import re
from typing import Any

from .codes_data import ERROR_CODES

BY_CODE: dict[int, str] = {}
BY_MESSAGE: dict[str, str] = {}
for _name, (_code, _msg) in ERROR_CODES.items():
    BY_CODE.setdefault(_code, _name)
    BY_MESSAGE.setdefault(_msg.lower(), _name)

# Device lock values (DeviceUpgradeEventHandler): "None" = free; "OTA: ..." = set while deploying.
NONE_LOCK = "None"
OTA_LOCK_PREFIX = "OTA:"

# category -> (what it means, what to do). Kept short: the agent turns these into advice.
CATEGORIES: dict[str, tuple[str, list[str]]] = {
    "network": (
        "The device could not download the package from the OTA storage (connection, DNS, proxy, "
        "firewall, storage credentials or the file is missing on the storage).",
        ["Check that the device can reach the OTA storage host and port (DNS, proxy, firewall); "
         "request_run_command with Test-NetConnection <host> -Port <port> can test it from the device.",
         "If many devices fail the same way, check the storage in the Portal (OTA > Storage) instead.",
         "Retry the OTA from the Portal after the connection works."],
    ),
    "disk_space": (
        "Not enough free space (or no write access) on the device to download or unpack the package.",
        ["Free space on the system volume (get_current_metrics shows free MB per volume), e.g. clear "
         "temp folders or old packages, then retry.",
         "Image packages need room for the whole image; check the volume the image is written to."],
    ),
    "package": (
        "The package file is damaged, incomplete or fails its signature check.",
        ["Re-upload the package in the Portal (or re-sign it if the digital signature check failed), then retry.",
         "If only one device fails with a checksum error, the download was probably cut off: retry once."],
    ),
    "compatibility": (
        "The package does not fit this device (OS, architecture, agent tag, hardware or base version).",
        ["Pick a package built for this device: list_ota_candidates shows the image packages validated for it.",
         "For agent version problems, upgrade the DeviceOn agent first."],
    ),
    "install": (
        "The package was downloaded but its installer failed, timed out, or its result check failed.",
        ["Read the installer output in details.installer_output, if any.",
         "Read the device logs around the failure time: fetch_device_log(log_name='Application', contains=<package or installer name>).",
         "Fix the cause (missing prerequisite, file in use, service that will not stop, ...) and retry."],
    ),
    "rollback": (
        "The installation failed and the agent rolled back (or tried to) to the previous version.",
        ["Check that the device still runs the previous version and its applications work.",
         "Then diagnose the original install failure (logs around the failure time) before retrying."],
    ),
    "precondition": (
        "The server did not start the OTA because the device was offline, protected, locked or unknown.",
        ["Offline: bring it online (wait_for_device_online / request_power_action start).",
         "Protected: protection (application whitelisting) blocks installs; turn it off for the "
         "update with request_protection_action(unprotect) and back on afterwards.",
         "Locked: another operation holds the device lock; see the lock text in check_ota_readiness."],
    ),
    "busy": (
        "Another download, install or solution job was already running for this device or package.",
        ["Wait for the running job to finish (get_ota_status shows it), then retry."],
    ),
    "aborted": (
        "The job was aborted (by a user, a schedule window ending, or the agent).",
        ["Check the OTA schedule window (get_ota_status shows schedules) and retry inside it."],
    ),
    "timeout": (
        "The server got no status or validation answer from the agent in time.",
        ["Check that the device is online and its agent is responsive, then retry."],
    ),
    "agent": (
        "The agent's update module reported an internal error.",
        ["Restart the DeviceOn agent service on the device (or reboot it), then retry.",
         "If it keeps happening, upgrade the DeviceOn agent."],
    ),
    "already_installed": (
        "The package (or a newer version) is already on the device.",
        ["Nothing to fix; check the installed version if this was unexpected."],
    ),
    "unknown": (
        "The failure reason is not specific.",
        ["Read the device logs around the failure time (fetch_device_log) and the installer output, if any."],
    ),
}

_EXACT: dict[str, str] = {
    "SUCCESS": "success",
    "PACKAGE_EXIST": "already_installed",
    "DOWNLOAD_FAILED": "network", "CONNECTION_FAILED": "network", "TRANSFER_FAILED": "network",
    "DOWNLOAD_INTERRUPTED": "network", "REMOTE_FILE_COULDNT_FOUND_OR_ACCESSED": "network",
    "INACCESSIBLE_STORAGE": "network", "STORAGE_NOT_EXIST": "network", "STORAGE_IS_ILLEGAL_STATUS": "network",
    "SUEC_CORE_S_DL_START_FAILED": "network", "SUEC_CORE_S_PKG_FT_DL_ERROR": "network",
    "CURLE_WRITE_ERROR": "disk_space", "CURLE_READ_ERROR": "disk_space",
    "OUTOF_DISK_LIMITATION": "disk_space", "OTA_IMAGE_INVALID_STORAGE_NO_SPACE": "disk_space",
    "LOCAL_FILE_COULDNT_FOUND_OR_ACCESSED": "disk_space", "SUEC_CORE_S_PKG_PATH_ERROR": "disk_space",
    "MD5_FAILED": "package", "UNZIP_FAILED": "package", "XMLPARSING_FAILED": "package", "PACKAGE_INVALID": "package",
    "PACKAGE_NOT_EXIST": "package", "FILE_NOT_EXIST": "package", "PACKAGE_NOT_IDENTICAL": "package",
    "SUEC_CORE_S_CALC_MD5_ERROR": "package", "SUEC_CORE_S_MD5_NOT_MATCH": "package",
    "SUEC_CORE_S_UNZIP_ERROR": "package", "SUEC_CORE_S_XML_PARSE_ERROR": "package",
    "SUEC_CORE_S_BS64DESDECODE_ERROR": "package", "SUEC_CORE_S_DPFILE_NOT_EXIST": "package",
    "SUEC_CORE_S_PKG_FILE_NOT_EXIST": "package", "SUEC_CORE_S_DIGITALSIGN_NOT_MATCH": "package",
    "OS_NOT_MATCH": "compatibility", "ARCH_NOT_MATCH": "compatibility", "VERSION_NOT_MATCHED": "compatibility",
    "VERSION_NOT_SUPPORT": "compatibility", "AGENT_LT_1_4_23_NOT_SUPPORT_LOG": "compatibility",
    "WORKS_IN_WINDOWS_ONLY": "compatibility", "UNSUPPORTED_FUNCTION": "compatibility",
    "SUEC_CORE_S_OS_NOT_MATCH": "compatibility", "SUEC_CORE_S_ARCH_NOT_MATCH": "compatibility",
    "SUEC_CORE_S_TAGS_NOT_MATCH": "compatibility",
    "DEPLOY_FAILED": "install", "PREPARE_DEPLOY_FAILED": "install", "UNINSTALL_FAILED": "install",
    "PREPARE_UNINSTALL_FAILED": "install", "SUEC_CORE_S_DP_START_FAILED": "install",
    "SUEC_CORE_S_DP_EXEC_FAILED": "install", "SUEC_CORE_S_DP_WAIT_FAILED": "install",
    "SUEC_CORE_S_CFG_SYSSTARTUP_DP": "install", "SUEC_CORE_S_DP_TIMEOUT": "install",
    "SUEC_CORE_S_RETCHECK_EXEC_ERROR": "install", "SUEC_CORE_S_RETCHECK_EXEC_TIMEOUT": "install",
    "ROLLBACK_FAILED": "rollback", "SUEC_CORE_I_ROLLBACK_SUCCESS": "rollback",
    "SUEC_CORE_S_DP_ROLLBACK_ERROR": "rollback", "SUEC_CORE_S_BK_FILE_NOT_FOUND": "rollback",
    "DEVICE_OFFLINE": "precondition", "DEVICE_PROTECTED": "precondition", "DEVICE_LOCKED": "precondition",
    "DEVICE_NOT_EXIST": "precondition", "STORAGE_READ_ONLY": "precondition",
    "REPEAT_DOWNLOADING": "busy", "REPEAT_REQUEST": "busy", "PACKAGE_IS_RUNNING": "busy", "PACKAGE_IS_IN_USE": "busy",
    "SOLUTION_IS_RUNNING": "busy", "LAYOUT_IS_RUNNING": "busy", "STORAGE_BUSY": "busy",
    "SUEC_CORE_I_PKG_TASK_EXIST": "busy", "SUEC_CORE_I_DLING": "busy", "SUEC_CORE_I_PKG_STATUS_NOT_FIT": "busy",
    "ABORT": "aborted", "USER_ABORT": "aborted", "SUEC_CORE_S_DL_ABORT": "aborted", "SUEC_CORE_S_DP_ABORT": "aborted",
    "SUEC_CORE_S_SCHE_DL_ABORT": "aborted",
    "UPDATE_STATUS_TIMEOUT": "timeout", "OTA_IMAGE_REQ_TIMEOUT": "timeout",
}
_PREFIX: tuple[tuple[str, str], ...] = (
    ("CURLE_", "network"), ("HTTP_", "network"), ("AZURE_SAS_", "network"),
    ("OTA_IMAGE_INVALID_", "compatibility"), ("SERVER_", "busy"), ("SUEC_CORE_I_", "agent"),
)


def lookup(name: str | None = None, number: int | None = None) -> dict | None:
    """{"name", "code", "message"} for an EErrorCode name or numeric code, or None."""
    if name is None and number is not None:
        name = BY_CODE.get(number)
    if not name or name not in ERROR_CODES:
        return None
    code, msg = ERROR_CODES[name]
    return {"name": name, "code": code, "message": msg}


def category_of(name: str | None) -> str:
    if not name:
        return "unknown"
    if name in _EXACT:
        return _EXACT[name]
    for prefix, cat in _PREFIX:
        if name.startswith(prefix):
            return cat
    return "unknown"


def explain(name: str | None) -> dict:
    """Category, meaning and remediation steps for an error code name."""
    cat = category_of(name)
    if cat == "success":
        return {"category": "success"}
    meaning, steps = CATEGORIES[cat]
    return {"category": cat, "meaning": meaning, "remediation": list(steps)}


def strip_tk(text: Any) -> str:
    """Drop the #TK# translation markers the backend puts around translatable fragments."""
    return re.sub(r"\s+", " ", str(text or "").replace("#TK#", "")).strip()


_EVENT_RE = re.compile(
    r"^(?:\((?P<dev>[^)]*)\))?\s*(?P<pkg>\S+)\s+(?P<stage>download|deploy|uninstall)\s+finished\s*\.\s*"
    r"Result:\s*(?:\((?P<errno>-?\d+)\))?\s*(?P<text>.*?)\s*\.?\s*$",
    re.IGNORECASE,
)


def parse_ota_event_message(message: Any) -> dict | None:
    """Parse an OTA event message into {package, stage, error{name,code,message}?, agent_error_number?,
    result_text, installer_output?}. None if it is not an OTA result message."""
    raw = str(message or "")
    head, _, tail = raw.partition("\n")
    m = _EVENT_RE.match(strip_tk(head))
    if not m:
        return None
    text = m.group("text").strip()
    out: dict[str, Any] = {"package": m.group("pkg"), "stage": m.group("stage").lower(), "result_text": text}
    errno = int(m.group("errno")) if m.group("errno") else None
    name = BY_MESSAGE.get(text.lower().rstrip("."))
    if name is None and text.lower() == "failed":
        name = "FAILED"   # rollback events say only "Failed"
    err = lookup(name) or (lookup(number=errno) if errno is not None else None)
    if err:
        out["error"] = err
    if errno is not None:
        out["agent_error_number"] = errno
    extra = strip_tk(tail)
    if extra:
        out["installer_output"] = extra[:1500] + ("…" if len(extra) > 1500 else "")
    return out
