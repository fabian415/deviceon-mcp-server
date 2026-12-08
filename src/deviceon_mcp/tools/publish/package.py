"""Build an OTA app package exactly like the Portal's Add App wizard (AddNewApp.vue makePackage).

Zip layout for one operating system tag:

    <groupType>/<installer and scripts>     the "executable source" folder, renamed to the app id
    Deploy.xml                              DeployFileName / RemoveFileName / RebootFlag
    zip comment = PackageDescription XML    PackageType '<groupType>(<tag>)', Version, Tags, Platform, ...

File name '<groupType>(<tag>)-v<version>-<md5 of the zip>.zip'. The server (PackageParser.doXmlParse) rejects
the package unless the name equals PackageType + '-v' + Version + '-' + lower-case md5 + '.zip', Tags is sorted,
and the tag inside PackageType equals Tags. Versions must be 3 or 4 numeric parts (PackageInfoUtil).
"""

from __future__ import annotations

import hashlib
import os
import re
import zipfile
from datetime import datetime
from xml.sax.saxutils import escape

from mcp.server.fastmcp.exceptions import ToolError

_VERSION_OK = re.compile(r"^\d+(\.\d+){2,3}$")
MAX_COMMENT = 60_000  # zip comments are limited to 65535 bytes


def group_type_from_name(app_name: str) -> str:
    """The app id the Portal derives from the app name: appName.replace(/\\W*_*/g, '') (ASCII letters/digits)."""
    gt = re.sub(r"[^A-Za-z0-9]", "", app_name or "")
    if not gt:
        raise ToolError("the app name must contain ASCII letters or digits (the Portal builds the app id from them).")
    return gt


def normalize_version(version: str) -> str:
    """DeviceOn accepts 3-4 numeric parts. '26.06' -> '26.06.0', '3' -> '3.0.0'; anything else is refused."""
    v = str(version or "").strip().lstrip("vV")
    parts = v.split(".")
    if not v or not all(p.isdigit() for p in parts):
        raise ToolError(f"version '{version}' cannot be used: DeviceOn needs 3-4 numeric parts (e.g. 1.2.3). "
                        "Pass version=<numeric version> to override.")
    while len(parts) < 3:
        parts.append("0")
    v = ".".join(parts)
    if not _VERSION_OK.match(v):
        raise ToolError(f"version '{version}' has more than 4 parts; DeviceOn needs 3-4 numeric parts.")
    return v


def sorted_tag(tag: str) -> str:
    return ",".join(sorted({t.strip() for t in str(tag or "").split(",") if t.strip()}))


def _cdata(text: str) -> str:
    return "<![CDATA[" + str(text or "").replace("]]>", "]] >") + "]]>"


def deploy_xml(group_type: str, deploy_file: str, remove_file: str | None, reboot: bool) -> str:
    xml = '<?xml version="1.0" encoding="utf-8" standalone="no"?><DeployDescription><DeploySetting>'
    xml += f"<DeployFileName>{escape(group_type)}/{escape(deploy_file)}</DeployFileName>"
    if remove_file:
        xml += f"<RemoveFileName>{escape(group_type)}/{escape(remove_file)}</RemoveFileName>"
    xml += f"<RebootFlag>{1 if reboot else 0}</RebootFlag>"
    xml += "</DeploySetting></DeployDescription>"
    return xml


def package_description(group_type: str, tag: str, platform_title: str, version: str, changelog: str,
                        removable: bool, today: str) -> str:
    xml = '<?xml version="1.0" encoding="utf-8" standalone="no"?><PackageDescription><BaseSettings>'
    xml += f"<PackageType>{escape(group_type)}({escape(tag)})</PackageType>"
    xml += f"<Version>{escape(version)}</Version><category>App</category><OS></OS><Arch></Arch>"
    xml += f"<Tags>{escape(tag)}</Tags></BaseSettings><Password></Password>"
    budget = MAX_COMMENT - 1500
    log = str(changelog or "")
    while len(log.encode("utf-8")) > budget:
        log = log[: int(len(log) * 0.9)]
    xml += f"<Description>{_cdata(log)}</Description>"
    xml += f"<Platform>{escape(platform_title)}</Platform>"
    xml += f"<FeatureTags>{'removeFile' if removable else ''}</FeatureTags>"
    xml += f"<LastUpdated>{today}</LastUpdated></PackageDescription>"
    return xml


def _md5(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def build_package(out_dir: str, group_type: str, version: str, tag: str, platform_title: str, changelog: str,
                  files: dict[str, str | bytes], deploy_file: str, remove_file: str | None, reboot: bool = False,
                  today: str | None = None) -> dict:
    """Write the package zip into out_dir. files: {name inside <groupType>/: local path (str) or content (bytes)}.
    -> {"path", "name", "md5", "size"}."""
    tag = sorted_tag(tag)
    if not tag:
        raise ToolError("an operating system tag is required.")
    today = today or datetime.now().strftime("%m/%d/%Y")
    os.makedirs(out_dir, exist_ok=True)
    tmp = os.path.join(out_dir, f"{group_type}.{re.sub(r'[^A-Za-z0-9]+', '_', tag)}.building.zip")
    comment = package_description(group_type, tag, platform_title, version, changelog, bool(remove_file), today)
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for name, src in files.items():
            arc = f"{group_type}/{name}"
            if name.endswith(".sh"):
                # shell scripts: Unix entry with rwxr-xr-x, so an unzip that keeps modes can run them directly
                info = zipfile.ZipInfo(arc, date_time=datetime.now().timetuple()[:6])
                info.create_system = 3
                info.external_attr = 0o100755 << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                z.writestr(info, src if isinstance(src, bytes) else open(src, "rb").read())
            elif isinstance(src, bytes):
                z.writestr(arc, src)
            else:
                z.write(src, arc)
        z.writestr("Deploy.xml", deploy_xml(group_type, deploy_file, remove_file, reboot))
        z.comment = comment.encode("utf-8")
    md5 = _md5(tmp)
    name = f"{group_type}({tag})-v{version}-{md5}.zip"
    path = os.path.join(out_dir, name)
    os.replace(tmp, path)
    return {"path": path, "name": name, "md5": md5, "size": os.path.getsize(path)}


def build_group(out_dir: str, group_type: str, version: str, packages: list[dict]) -> dict:
    """The Portal's multi-OS upload (AddNewApp.vue zipFiles): the per-OS package zips at the top level of
    '<groupType>-group-v<version>-<md5>.zip'. The server (PackageGroupFileUnzip) takes only top-level entries, parses
    each package and reports the upload status under the group file's name."""
    tmp = os.path.join(out_dir, f"{group_type}.group.building.zip")
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_STORED) as z:   # the members are zips already
        for p in packages:
            z.write(p["path"], p["name"])
    md5 = _md5(tmp)
    name = f"{group_type}-group-v{version}-{md5}.zip"
    path = os.path.join(out_dir, name)
    os.replace(tmp, path)
    return {"path": path, "name": name, "md5": md5, "size": os.path.getsize(path),
            "members": [p["name"] for p in packages]}


def verify_package(path: str, md5: str) -> None:
    """Executor-time check that the zip shown to the user is the one being uploaded."""
    if not os.path.isfile(path):
        raise ToolError(f"the built package {os.path.basename(path)} is gone; call request_publish_app again.")
    if _md5(path) != md5:
        raise ToolError(f"the built package {os.path.basename(path)} changed since it was shown; "
                        "call request_publish_app again.")
