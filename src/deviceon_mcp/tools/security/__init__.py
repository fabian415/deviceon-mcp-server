"""Toolset 'security' (read-only): known vulnerabilities (CVE) of App Store apps and of the versions on devices.

scan_app_vulnerabilities lists the App Store apps and their versions plus every device's installed apps and
versions, maps each app to an NVD CPE through a winget id -> CPE table, looks the product up in the NVD CVE API 2.0
and the CISA KEV catalog (both cached 24 h), and matches the versions itself. The result is deterministic: the model
explains it and plans the fix (e.g. request_publish_version + request_ota_install), it does not judge versions.
Needs internet access from the MCP server host (services.nvd.nist.gov, www.cisa.gov). Optional NVD_API_KEY.
"""

from __future__ import annotations

from typing import Annotated

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from ...deps import Deps
from . import scan


def register(mcp: FastMCP, deps: Deps) -> None:
    @mcp.tool(annotations=ToolAnnotations(title="Scan app vulnerabilities", readOnlyHint=True, openWorldHint=True))
    async def scan_app_vulnerabilities(
        apps: Annotated[list[str] | None, Field(description="Only these apps (App Store app id or title, e.g. "
                                                            "['7Zip', 'PuTTY']); default: every app")] = None,
        device_filter: Annotated[str | None, Field(description="Only devices whose name contains this text")] = None,
        include_devices: Annotated[bool, Field(description="Also read every device's installed apps and versions "
                                                           "(false = App Store versions only, faster)")] = True,
        min_cvss: Annotated[float, Field(description="Hide CVEs below this CVSS base score (KEV CVEs are always "
                                                     "shown), 0-10")] = 0.0,
        max_cves: Annotated[int, Field(description="Max CVEs listed per version (KEV first, then by CVSS); counts "
                                                   "stay complete. 1-200")] = 20,
        max_devices: Annotated[int, Field(description="Max devices to read (1-5000)")] = 500,
        app_map: Annotated[dict[str, str] | None, Field(description=(
            "Extra mappings for apps the table does not know: {app id or title: winget id or "
            "'cpe:2.3:a:<vendor>:<product>'}. Only give CPEs you are sure of (from nvd.nist.gov); "
            "unmapped_apps lists the candidates"))] = None,
        refresh: Annotated[bool, Field(description="Ignore the 24 h NVD/KEV cache and download again")] = False,
    ) -> dict:
        """Scan App Store apps and the app versions installed on devices for known vulnerabilities (CVE): lists the
        App Store apps and versions and every device's installed apps, maps each app to its NVD CPE (winget id ->
        CPE table), queries the NVD CVE API 2.0 and the CISA KEV (known exploited) catalog, and matches versions
        deterministically. Read-only.

        Returns per app: current App Store version, each version with its CVEs (CVSS, severity, in_kev, fixed_in),
        upgrade_to_at_least, whether the latest App Store version fixes them, and the affected devices; plus
        unmapped apps (not checked) and a summary (cves_by_severity). Always show each CVE's severity
        (CRITICAL / HIGH / MEDIUM / LOW) next to its CVSS, and each app/version's max_severity and severity_counts.
        Do not re-judge the matching; explain it, put KEV CVEs first,
        and suggest the fix (publish a fixed version with request_publish_version, update devices with
        request_ota_install). NVD results are cached 24 h; the first scan without NVD_API_KEY is slow (5
        requests per 30 s).
        """
        return await scan.scan_app_vulnerabilities(deps, apps, device_filter, include_devices, min_cvss, max_cves,
                                                   max_devices, app_map, refresh)
