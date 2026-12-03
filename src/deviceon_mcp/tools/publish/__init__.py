"""Toolset 'ota_publish': package a third-party Windows app from winget and publish it to the App Store.

search_app_source -> get_app_source -> list_publish_options -> request_publish_app (downloads, checks, builds the
package, shows the scripts; nothing reaches DeviceOn) -> confirm_action (upload + App Store entry).
Off by default; needs internet access from the MCP server host (cdn.winget.microsoft.com and the vendor's
download site). Never auto-confirmed.
"""

from __future__ import annotations

from typing import Annotated, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from ...actions import register_action, request_annotations
from ...deps import Deps
from . import publish

WingetId = Annotated[str, Field(description="winget package id from search_app_source, e.g. 'Notepad++.Notepad++'")]


def _ro(title: str) -> ToolAnnotations:
    return ToolAnnotations(title=title, readOnlyHint=True, openWorldHint=True)


def register(mcp: FastMCP, deps: Deps) -> None:
    register_action(deps, publish.ACTION, "Publish app to App Store", publish.execute)
    register_action(deps, publish.ICON_ACTION, "Update App Store icon", publish.execute_update_icon)

    @mcp.tool(annotations=_ro("Search app source"))
    async def search_app_source(
        query: Annotated[str, Field(description="App name (or part of it / vendor) as the user said it")],
        limit: Annotated[int, Field(description="Max results (1-30)")] = 10,
    ) -> dict:
        """Find a Windows app in the winget community repository (Microsoft's CDN) to publish to the DeviceOn App
        Store: winget id, name, latest version. First step of publishing an app the user names. Read-only.
        """
        return await publish.search_app_source(deps, query, limit)

    @mcp.tool(annotations=_ro("Get app source"))
    async def get_app_source(
        winget_id: WingetId,
        version: Annotated[str | None, Field(description="winget version; default: the newest")] = None,
    ) -> dict:
        """Everything needed to publish one winget app: name, version (and the DeviceOn form of it), publisher,
        license, descriptions, tags, release notes, icon availability, installers (which ones can be packaged),
        the suggested app id (and whether it is still free in DeviceOn) and matching DeviceOn operating systems.
        Read-only; downloads only metadata.
        """
        return await publish.get_app_source(deps, winget_id, version)

    @mcp.tool(annotations=_ro("List publish options"))
    async def list_publish_options() -> dict:
        """The Portal's Add App choices: repositories (storages that accept uploads), operating systems (tags),
        categories, companies (providers) and support contacts. Read-only.
        """
        return await publish.list_publish_options(deps)

    @mcp.tool(annotations=request_annotations(deps, publish.ACTION, "Request app publish"))
    async def request_publish_app(
        winget_id: WingetId,
        app_name: Annotated[str, Field(description="App name shown in the App Store; the app id is its ASCII letters "
                                                   "and digits (like the Portal)")],
        description: Annotated[str, Field(description="App Store description written by you in the configured "
                                                      "language (see get_app_source notes); plain text paragraphs "
                                                      "or simple HTML (p, br, ul/li, b, i, a)")],
        categories: Annotated[list[str], Field(description="1-3 category values from list_publish_options")],
        version: Annotated[str | None, Field(description="winget version; default: the newest")] = None,
        architecture: Annotated[Literal["x64", "x86", "arm64"], Field(description="Installer architecture")] = "x64",
        installer_type: Annotated[str | None, Field(description="Force an installer type (wix, msi, nullsoft, inno, "
                                                                "burn, exe); default: MSI first")] = None,
        os_tag: Annotated[str | None, Field(description="DeviceOn operating system tag or title; default: the one "
                                                        "matching Windows + architecture")] = None,
        storage: Annotated[str | None, Field(description="Repository id or name; default: the first one")] = None,
        keywords: Annotated[list[str] | None, Field(description="Up to 10 keywords; default: the winget tags")] = None,
        changelog: Annotated[str | None, Field(description="Version changelog in the configured language; default: "
                                                           "winget release notes")] = None,
        company: Annotated[str | None, Field(description="Provider: an existing company name or a new one; default: "
                                                         "the winget Publisher")] = None,
        contact: Annotated[str | None, Field(description="Support contact name or mail; default: the first one")] = None,
        share: Annotated[bool, Field(description="Make the app public to all DeviceOn accounts")] = False,
        reboot: Annotated[bool, Field(description="Restart devices after the install")] = False,
        deviceon_version: Annotated[str | None, Field(description="Override the DeviceOn version (3-4 numeric parts) "
                                                                  "when the winget version is not numeric")] = None,
    ) -> dict:
        """Prepare publishing a winget app to the DeviceOn App Store (new app). Does NOT upload anything.

        Downloads the installer, checks it against the winget SHA-256 (and its Authenticode signature on Windows),
        picks the icon, writes self-contained install.bat / uninstall.bat, builds the package zip like the Portal's Add
        App wizard and returns a confirm_token, a summary (source, hash, signature, license, package, store entry)
        with the full scripts, and warnings. Show them to the user and call confirm_action only after an explicit
        yes (never auto-confirmed); confirm_action uploads the package and creates the App Store entry. Large
        installers take a while to download.
        """
        return await publish.request_publish_app(
            deps, winget_id, app_name, description, categories, version, architecture, installer_type, os_tag,
            storage, keywords, changelog, company, contact, share, reboot, deviceon_version)

    @mcp.tool(annotations=request_annotations(deps, publish.ICON_ACTION, "Request app icon update"))
    async def request_update_app_icon(
        app: Annotated[str, Field(description="App id of an app already in the App Store, e.g. 'PuTTY'")],
        winget_id: Annotated[str | None, Field(description="The app's winget id: the icon is taken from its winget "
                                                           "manifest, its installer, or its website")] = None,
        image_url: Annotated[str | None, Field(description="Or an http(s) URL of the icon image to use")] = None,
    ) -> dict:
        """Prepare replacing the icon of an app already in the DeviceOn App Store (e.g. one published with a
        placeholder icon). Does NOT change anything.

        Finds the icon (image_url, or the winget manifest icon, the icon inside the installer (MSI Icon table or
        .exe), the app website's icons), converts it to PNG and returns a confirm_token with the icon source, size and
        local file path. confirm_action sends the Portal's Edit App Information request with the new icon and the
        entry's current title, description, categories, keywords, company, contact and screenshots.
        """
        return await publish.request_update_app_icon(deps, app, winget_id, image_url)

