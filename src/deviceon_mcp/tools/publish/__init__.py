"""Toolset 'ota_publish': package a third-party Windows app from winget and publish it to the App Store.

search_app_source -> get_app_source -> list_publish_options -> request_publish_app (downloads, checks, builds the
package, shows the scripts; nothing reaches DeviceOn) -> confirm_action (upload + App Store entry).
Existing apps: request_publish_version (new version), list_app_versions + request_delete_app (a version or the
whole app), request_update_app_icon. With 'ota_control' also on: list_trial_devices + request_trial_install
(install on one test device, check, uninstall cleanly).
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
from . import publish, trial

WingetId = Annotated[str, Field(description="winget package id from search_app_source, e.g. 'Notepad++.Notepad++'")]
OptWingetId = Annotated[str | None, Field(description="winget package id (search_app_source), the source of Windows "
                                                      "installers and metadata; omit only for a Linux-only app")]
Targets = Annotated[list[str] | None, Field(description=(
    "Operating systems to publish for, one package each (several = one '-group-' upload): 'windows-x64', "
    "'windows-x86', 'windows-arm64', 'linux-x64' / 'linux-arm64' (= every Debian/Ubuntu tag of that architecture), "
    "or a DeviceOn tag/title from list_publish_options (e.g. 'ubuntu22.04,x64'). Default: windows-<architecture>."))]
LinuxSource = Annotated[dict | None, Field(description=(
    "Required for Linux targets. {'method': 'apt', 'package': 'putty', 'apt_version': optional pin} installs from "
    "the device's apt repositories; {'method': 'deb', 'url': 'https://...deb' or {'x64': url, 'arm64': url}, "
    "'sha256': same shape (from the publisher; strongly recommended), 'package': dpkg name if the .deb cannot be "
    "read}; {'method': 'tar', 'url': ..., 'sha256': ..., 'bin': 'dir/program' to link into /usr/local/bin} unpacks "
    "into /opt/deviceon-apps/<app id>. apt and deb need Debian/Ubuntu targets."))]


def _ro(title: str) -> ToolAnnotations:
    return ToolAnnotations(title=title, readOnlyHint=True, openWorldHint=True)


def register(mcp: FastMCP, deps: Deps) -> None:
    register_action(deps, publish.ACTION, "Publish app to App Store", publish.execute)
    register_action(deps, publish.ICON_ACTION, "Update App Store icon", publish.execute_update_icon)
    register_action(deps, publish.VERSION_ACTION, "Publish new app version", publish.execute_version)
    register_action(deps, publish.DELETE_ACTION, "Delete app from App Store", publish.execute_delete)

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
        winget_id: OptWingetId,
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
        targets: Targets = None,
        linux_source: LinuxSource = None,
        homepage: Annotated[str | None, Field(description="App website (Linux-only app without winget_id: used for "
                                                          "the provider link and the icon)")] = None,
    ) -> dict:
        """Prepare publishing a winget app to the DeviceOn App Store (new app). Does NOT upload anything.

        Downloads the installer, checks it against the winget SHA-256 (and its Authenticode signature on Windows),
        picks the icon, writes self-contained install.bat / uninstall.bat, builds the package zip like the Portal's Add
        App wizard and returns a confirm_token, a summary (source, hash, signature, license, package, store entry)
        with the full scripts, and warnings. Several targets (e.g. windows-x64 + windows-x86 + linux-x64) give one
        package per operating system in one '-group-' upload; Linux targets take linux_source (apt / official .deb /
        tar) and get install.sh / uninstall.sh. A Linux-only app needs no winget_id but version and company. Show them to the user and call confirm_action only after an explicit
        yes (never auto-confirmed); confirm_action uploads the package and creates the App Store entry. Large
        installers take a while to download.
        """
        return await publish.request_publish_app(
            deps, winget_id, app_name, description, categories, version, architecture, installer_type, os_tag,
            storage, keywords, changelog, company, contact, share, reboot, deviceon_version, targets, linux_source,
            homepage)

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

    @mcp.tool(annotations=request_annotations(deps, publish.VERSION_ACTION, "Request new app version"))
    async def request_publish_version(
        app: Annotated[str, Field(description="App id of an app already in the App Store, e.g. 'PuTTY'")],
        winget_id: OptWingetId,
        version: Annotated[str | None, Field(description="winget version; default: the newest")] = None,
        changelog: Annotated[str | None, Field(description="Changelog of this version in the configured language; "
                                                           "default: winget release notes")] = None,
        architecture: Annotated[Literal["x64", "x86", "arm64"], Field(description="Installer architecture")] = "x64",
        installer_type: Annotated[str | None, Field(description="Force an installer type (wix, msi, nullsoft, inno, "
                                                                "burn, exe); default: MSI first")] = None,
        os_tag: Annotated[str | None, Field(description="DeviceOn operating system tag or title; default: the app's "
                                                        "current one")] = None,
        deviceon_version: Annotated[str | None, Field(description="Override the DeviceOn version (3-4 numeric "
                                                                  "parts)")] = None,
        reboot: Annotated[bool, Field(description="Restart devices after the install")] = False,
        targets: Annotated[list[str] | None, Field(description="Operating systems (as for request_publish_app); "
                                                               "default: the ones the app is published for")] = None,
        linux_source: LinuxSource = None,
    ) -> dict:
        """Prepare publishing a NEW VERSION of an app already in the DeviceOn App Store (the Portal's 'Add New
        Version'). Does NOT upload anything.

        Refuses a version that is already published or not newer than the newest one. Downloads and checks the
        installer like request_publish_app, builds the package under the same app id and operating system, and
        returns a confirm_token, a summary with the scripts, and warnings. confirm_action uploads it and sets the
        App Store version; title, description, icon etc. stay. Devices with the app then see it as an update.
        """
        return await publish.request_publish_version(deps, app, winget_id, version, changelog, architecture,
                                                     installer_type, os_tag, deviceon_version, reboot, targets,
                                                     linux_source)

    @mcp.tool(annotations=ToolAnnotations(title="List app versions", readOnlyHint=True, openWorldHint=False))
    async def list_app_versions(
        app: Annotated[str, Field(description="App id of an app in the App Store, e.g. 'PuTTY'")],
    ) -> dict:
        """Versions of an App Store app in its repository (the Portal's Version History): version, platforms and
        package file names. Read-only.
        """
        return await publish.list_app_versions(deps, app)

    @mcp.tool(annotations=request_annotations(deps, publish.DELETE_ACTION, "Request app delete"))
    async def request_delete_app(
        app: Annotated[str, Field(description="App id of an app in the App Store, e.g. 'PuTTY'")],
        version: Annotated[str | None, Field(description="Delete only this version; omit to delete the whole app "
                                                         "(all versions)")] = None,
    ) -> dict:
        """Prepare deleting an app (all versions) or one version from the DeviceOn App Store repository, like the
        Portal's delete buttons. Does NOT delete anything.

        Returns a confirm_token, what will be deleted, and warnings (OTA schedules that use the app, last version).
        Devices that installed the app keep it. Always needs the user's explicit yes before confirm_action, which
        deletes, waits until the server is done and checks nothing is left.
        """
        return await publish.request_delete_app(deps, app, version)

    if "ota_control" not in deps.settings.toolsets:
        return   # the trial installs software on a device: only where installing from MCP is allowed

    register_action(deps, trial.ACTION, "Trial install on a test device", trial.execute)

    @mcp.tool(annotations=ToolAnnotations(title="List trial devices", readOnlyHint=True, openWorldHint=False))
    async def list_trial_devices(
        app: Annotated[str, Field(description="App id of an app in the App Store, e.g. 'PuTTY'")],
        version: Annotated[str | None, Field(description="Version to try; default: the newest")] = None,
        group: Annotated[str | None, Field(description="Device group name or gid; default: all your groups")] = None,
    ) -> dict:
        """Devices that can be the test machine for a trial install of an App Store app: online, the operating
        system matches, and the app is not installed yet (the trial ends with an uninstall). Read-only. Show the
        list and ask the user which device to use, telling them the trial installs, checks and then cleanly
        uninstalls the app.
        """
        return await trial.list_trial_devices(deps, app, version, group)

    @mcp.tool(annotations=request_annotations(deps, trial.ACTION, "Request trial install"))
    async def request_trial_install(
        app: Annotated[str, Field(description="App id of an app in the App Store, e.g. 'PuTTY'")],
        did: Annotated[int, Field(description="Test device id the user chose from list_trial_devices")],
        version: Annotated[str | None, Field(description="Version to try; default: the newest")] = None,
    ) -> dict:
        """Prepare a trial install of an App Store app on ONE test device: install, check it is installed,
        uninstall, check it is gone, so the device ends as it was. Does NOT install anything.

        Refuses a device that already has the app, a version without an uninstall step, and a device whose OTA
        readiness is blocked. Returns a confirm_token, the plan and warnings; call confirm_action only after the
        user's explicit yes (never auto-confirmed). confirm_action runs all steps (up to DEVICEON_TRIAL_TIMEOUT_SEC)
        and reports result passed / install_failed / uninstall_failed / ..., device_clean and what to do next.
        """
        return await trial.request_trial_install(deps, app, did, version)

