"""OS image packages in the OTA repository (the Portal's 'OS Upgrade Packages' page).

GET /packagecontrol/image/packages (RPackageController.rGetImagePackageInfos): image-kind package metadata
of every storage the caller can see (stgId omitted = all), newest first, paged by startIndex/obtainCnt.
This is the server-side list; whether a given device accepts a package is decided by its agent
(hardware, base version, storage layout) and shows in list_ota_candidates(kind='image').
"""

from __future__ import annotations

from mcp.server.fastmcp.exceptions import ToolError

from ...client import DeviceOnError
from ...deps import Deps
from ..common.devices import ms_to_local_iso

PAGE = 100


def _ver(ver, alias) -> str | None:
    if not ver and not alias:
        return None
    return f"{ver} ({alias})" if ver and alias else str(ver or alias)


def _item(p: dict) -> dict:
    base, target = _ver(p.get("imgBaseVer"), p.get("imgBaseAlias")), _ver(p.get("imgTargetVer"), p.get("imgTargetAlias"))
    item = {
        "title": p.get("pkgTitle"),
        "pkg_name": p.get("pkgName"),
        "version": p.get("pkgVersion"),
        "platform": p.get("imgPlatform"),
        "upgrade_path": f"{base or '?'} -> {target or '?'}" if base or target else None,
        "tags": p.get("pkgTag"),
        "storage": p.get("storageName") or p.get("stgName"),
        "storage_id": p.get("storageId"),
        "owner_id": p.get("pkgOwnerId"),
        "uploaded": ms_to_local_iso(p.get("timeStamp")),
        "verified": p.get("verified"),
    }
    return {k: v for k, v in item.items() if v not in (None, "")}


async def list_os_image_packages(deps: Deps, filter: str | None = None, platform: str | None = None,
                                 limit: int = 50) -> dict:
    limit = max(1, min(limit, 200))
    rows: list[dict] = []
    total = 0
    start = 0
    # A platform filter is applied client-side, so read every page then; otherwise stop at limit.
    want = None if platform else limit
    try:
        while True:
            data = await deps.client.ota_image_packages((filter or "").strip(), start, PAGE)
            page = [p for p in (data.get("e") or []) if isinstance(p, dict)]
            total = int(data.get("totalCnt") or 0)
            rows.extend(page)
            start += len(page)
            if not page or start >= total or (want is not None and len(rows) >= want) or start >= 2000:
                break
    except DeviceOnError as ex:
        raise ToolError(f"cannot read the OS image packages: {ex}") from ex

    items = [_item(p) for p in rows]
    if platform:
        f = platform.lower()
        items = [i for i in items if f in str(i.get("platform", "")).lower() or f in str(i.get("tags", "")).lower()]
        total = len(items)
    notes = ["Server-side list of OS image packages (the Portal's 'OS Upgrade Packages' page). Whether a device "
             "can take one is decided by its agent (hardware, base version, storage layout): see "
             "list_ota_candidates(kind='image') or check_ota_readiness(did, pkg_name)."]
    if any(i.get("verified") is False for i in items[:limit]):
        notes.append("verified=false: the package metadata has not been verified by the server yet.")
    if total > limit:
        notes.append(f"{total - limit} more not shown; use filter/platform or a larger limit.")
    return {"total": total, "packages": items[:limit], "notes": notes}
