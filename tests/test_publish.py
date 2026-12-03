"""Tests of the 'ota_publish' toolset: winget source, scripts, package format, and the publish flow against the fake
backend. Package format checks follow PackageParser.doXmlParse / PackageInfoUtil (OTALib), read 2026-12; the
upload and App Store entry requests follow AddNewApp.vue (upload, uploadApp) and RPackageController.
"""

from __future__ import annotations

import dataclasses
import hashlib
import io
import os
import sqlite3
import struct
import zipfile
import zlib

import httpx
import pytest
import yaml
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from deviceon_mcp import actions
from deviceon_mcp.tools import register_toolsets
from deviceon_mcp.tools.publish import icon, package, publish, scripts, trial, winget

WID = "Contoso.Editor"
VER = "4.2.1"
CDN = winget.CDN


def _mszip(data: bytes) -> bytes:
    c = zlib.compressobj(9, zlib.DEFLATED, -15)
    block = b"CK" + c.compress(data) + c.flush()
    return (b"\x0a\x51\xe5\xc0\x18\x00\x00\x00" + struct.pack("<Q", len(data))
            + struct.pack("<QI", len(data), len(block)) + block)


def _png(size: int = 64) -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGBA", (size, size), (200, 30, 30, 255)).save(out, "PNG")
    return out.getvalue()


class FakeWinget:
    """Microsoft's winget CDN: source2.msix index, versionData.mszyml, merged manifests, installers, icons."""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.installer = b"MZ" + os.urandom(4096)
        self.msi = b"\xd0\xcf\x11\xe0" + os.urandom(4096)
        self.icon = _png()
        self.manifest = {
            "PackageIdentifier": WID, "PackageVersion": VER, "PackageName": "Contoso Editor",
            "Publisher": "Contoso Ltd.", "PublisherUrl": "https://contoso.example", "License": "MIT",
            "ShortDescription": "A small editor.", "Description": "Contoso Editor edits text.",
            "Tags": ["editor", "text"], "ReleaseNotes": "Fixed bugs.",
            "Icons": [{"IconUrl": "https://cdn.winget.microsoft.com/icons/abc.png", "IconFileType": "png",
                       "IconResolution": "64x64", "IconSha256": hashlib.sha256(self.icon).hexdigest()}],
            "InstallerSwitches": {"Custom": "/NOPLUGINS"},
            "Installers": [
                {"Architecture": "x64", "InstallerType": "nullsoft", "Scope": "machine", "ProductCode": "ContosoEditor",
                 "InstallerUrl": "https://dl.contoso.example/editor-4.2.1-x64.exe",
                 "InstallerSha256": hashlib.sha256(self.installer).hexdigest().upper()},
                {"Architecture": "x64", "InstallerType": "wix", "ProductCode": "{11111111-2222-3333-4444-555555555555}",
                 "InstallerUrl": "https://dl.contoso.example/editor-4.2.1-x64.msi",
                 "InstallerSha256": hashlib.sha256(self.msi).hexdigest()},
                {"Architecture": "arm64", "InstallerType": "zip", "InstallerUrl": "https://dl.contoso.example/e.zip",
                 "InstallerSha256": "00" * 32},
            ],
            "ManifestType": "merged",
        }
        self.tamper_manifest = False
        self.tamper_installer = False
        self.site = False          # serve https://contoso.example with icon links
        self.choco = False         # Chocolatey search answers with packages (one of them the same app)
        self.downloads: list[str] = []
        self._build()

    def _build(self):
        self.manifest_bytes = yaml.safe_dump(self.manifest, allow_unicode=True).encode("utf-8")
        self.rp = f"manifests/c/Contoso/Editor/{VER}/ab12"
        vd = {"sV": "1.0", "vD": [
            {"v": "4.1.0", "rP": "manifests/c/Contoso/Editor/4.1.0/0000", "s256H": "00" * 32},
            {"v": VER, "rP": self.rp, "s256H": hashlib.sha256(self.manifest_bytes).hexdigest()},
        ]}
        self.vd = _mszip(yaml.safe_dump(vd).encode())
        self.hash = hashlib.sha256(self.vd).digest()
        db = self.tmp / "src_index.db"
        db.unlink(missing_ok=True)
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE packages(rowid INTEGER PRIMARY KEY, id TEXT, name TEXT, moniker TEXT, "
                    "latest_version TEXT, hash BLOB)")
        con.executemany("INSERT INTO packages(id, name, moniker, latest_version, hash) VALUES (?,?,?,?,?)", [
            (WID, "Contoso Editor", "ceditor", VER, self.hash),
            ("Other.EditorPro", "Editor Pro", None, "1.0", b"\0" * 32),
            ("Contoso.Mail", "Contoso Mail", None, "2.0", b"\0" * 32),
        ])
        con.commit()
        con.close()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.write(db, "Public/index.db")
        self.msix = buf.getvalue()

    def handle(self, req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        self.downloads.append(url)
        if url == winget.INDEX_URL:
            return httpx.Response(200, content=self.msix)
        if url == f"{CDN}/packages/{WID}/{self.hash.hex()[:8]}/versionData.mszyml":
            return httpx.Response(200, content=self.vd)
        if url == f"{CDN}/{self.rp}":
            return httpx.Response(200, content=self.manifest_bytes + (b"\n# x" if self.tamper_manifest else b""))
        if url == "https://dl.contoso.example/editor-4.2.1-x64.exe":
            return httpx.Response(200, content=self.installer)
        if url == "https://dl.contoso.example/editor-4.2.1-x64.msi":
            return httpx.Response(200, content=self.msi + (b"!" if self.tamper_installer else b""))
        if url == "https://cdn.winget.microsoft.com/icons/abc.png":
            return httpx.Response(200, content=self.icon)
        if self.choco and req.url.host == "community.chocolatey.org" and req.url.path == "/api/v2/Search()":
            def entry(title, project, icon_url):
                return (f"<entry><m:properties><d:Title>{title}</d:Title><d:ProjectUrl>{project}</d:ProjectUrl>"
                        f"<d:IconUrl>{icon_url}</d:IconUrl></m:properties></entry>")
            xml = ("<feed>"
                   + entry("Contoso Editor Pro", "https://contoso.example", "https://icons.example/pro.png")
                   + entry("Contoso Editor", "https://other.example", "https://icons.example/other.png")
                   + entry("Contoso Editor", "http://www.contoso.example/editor", "https://icons.example/editor.png")
                   + "</feed>")
            return httpx.Response(200, text=xml, headers={"content-type": "application/atom+xml"})
        if url == "https://icons.example/editor.png":
            return httpx.Response(200, content=_png(128))
        if url in ("https://icons.example/pro.png", "https://icons.example/other.png"):
            return httpx.Response(200, content=_png(256))      # bigger, but not the same app
        if self.site and url == "https://contoso.example":
            return httpx.Response(200, headers={"content-type": "text/html"}, text=(
                '<html><head><link rel="icon" href="/favicon-16.png" sizes="16x16">'
                '<link rel="apple-touch-icon" href="/img/touch.png">'
                '<link rel="mask-icon" href="/m.svg"></head></html>'))
        if self.site and url == "https://contoso.example/img/touch.png":
            return httpx.Response(200, content=_png(180))
        if self.site and url == "https://contoso.example/favicon-16.png":
            return httpx.Response(200, content=_png(16))
        return httpx.Response(404)


@pytest.fixture
def wg(tmp_path):
    return FakeWinget(tmp_path)


@pytest.fixture
async def pdeps(deps, wg, tmp_path, monkeypatch):
    deps.settings = dataclasses.replace(deps.settings, publish_cache_dir=str(tmp_path / "cache"))
    deps.web = httpx.AsyncClient(transport=httpx.MockTransport(wg.handle))

    async def sig(path):
        return {"status": "Valid", "signer": "CN=Contoso Ltd."}

    monkeypatch.setattr(publish, "authenticode", sig)
    actions.register_action(deps, publish.ACTION, "Publish app to App Store", publish.execute)
    actions.register_action(deps, publish.ICON_ACTION, "Update App Store icon", publish.execute_update_icon)
    actions.register_action(deps, publish.VERSION_ACTION, "Publish new app version", publish.execute_version)
    actions.register_action(deps, publish.DELETE_ACTION, "Delete app from App Store", publish.execute_delete)
    actions.register_action(deps, trial.ACTION, "Trial install on a test device", trial.execute)
    yield deps
    await deps.web.aclose()


def _request(pdeps, **kw):
    args = dict(winget_id=WID, app_name="Contoso Editor", description="輕量文字編輯器。\n\n支援多種語言。",
                categories=["editor"])
    args.update(kw)
    return publish.request_publish_app(pdeps, **args)


# ---- pure helpers -------------------------------------------------------------------------------

def test_unmszip_multi_block():
    data = (b"hello winget " * 5000)
    c1, c2 = data[:30000], data[30000:]
    co = zlib.compressobj(9, zlib.DEFLATED, -15)
    b1 = b"CK" + co.compress(c1) + co.flush()
    co2 = zlib.compressobj(9, zlib.DEFLATED, -15, zdict=c1[-32768:])
    b2 = b"CK" + co2.compress(c2) + co2.flush()
    raw = (b"\x0a\x51\xe5\xc0\x18\x00\x00\x00" + struct.pack("<Q", len(data))
           + struct.pack("<QI", len(c1), len(b1)) + b1 + struct.pack("<QI", len(c2), len(b2)) + b2)
    assert winget.unmszip(raw) == data
    with pytest.raises(ValueError):
        winget.unmszip(b"not mszip")


def test_version_and_app_id_rules():
    assert package.normalize_version("8.9.9.1") == "8.9.9.1"
    assert package.normalize_version("26.06") == "26.06.0"
    assert package.normalize_version("v3") == "3.0.0"
    for bad in ("1.2.3-beta", "1.2.3.4.5", ""):
        with pytest.raises(ToolError):
            package.normalize_version(bad)
    assert package.group_type_from_name("Notepad++ (x64)") == "Notepadx64"
    assert package.group_type_from_name("7-Zip_Tool") == "7ZipTool"
    with pytest.raises(ToolError):
        package.group_type_from_name("記事本")


def test_texts():
    assert publish.short_description("<p>A small but capable text editor for engineers</p>") == \
        "A small but capable text editor for engi"
    assert publish.short_description("一" * 50) == "一" * 40
    assert publish.to_html("a\nb\n\nc<d") == "<p>a<br>b</p><p>c&lt;d</p>"
    assert publish.to_html("<p>kept</p>") == "<p>kept</p>"


def test_match_os_tags():
    tags = [{"tag": "win,x64", "title": "Windows (x64)"}, {"tag": "win,x86", "title": "Windows (x86)"},
            {"tag": "ubuntu,x64", "title": "Ubuntu (x64)"}, {"tag": "custom1", "title": "Windows (arm64)"}]
    assert [t["tag"] for t in publish.match_os_tags(tags, "x64")] == ["win,x64"]
    assert [t["tag"] for t in publish.match_os_tags(tags, "arm64")] == ["custom1"]


def test_package_format(tmp_path):
    out = package.build_package(str(tmp_path), "Editor", "1.2.3", "x64,win", "Windows (x64)", "修正 ]]> 錯誤",
                                {"setup.exe": b"MZ", "install.bat": b"@echo off"}, "install.bat", "uninstall.bat")
    content = open(out["path"], "rb").read()
    assert out["name"] == f"Editor(win,x64)-v1.2.3-{hashlib.md5(content).hexdigest()}.zip"
    z = zipfile.ZipFile(out["path"])
    assert sorted(z.namelist()) == ["Deploy.xml", "Editor/install.bat", "Editor/setup.exe"]
    comment = z.comment.decode("utf-8")
    assert "<PackageType>Editor(win,x64)</PackageType>" in comment and "<Tags>win,x64</Tags>" in comment
    assert "<FeatureTags>removeFile</FeatureTags>" in comment and "<Platform>Windows (x64)</Platform>" in comment
    assert "]]>" not in comment.split("CDATA[", 1)[1].split("]]></Description>")[0]
    deploy = z.read("Deploy.xml").decode()
    assert "<DeployFileName>Editor/install.bat</DeployFileName>" in deploy
    assert "<RemoveFileName>Editor/uninstall.bat</RemoveFileName>" in deploy and "<RebootFlag>0</RebootFlag>" in deploy
    package.verify_package(out["path"], out["md5"])
    with open(out["path"], "ab") as f:
        f.write(b"x")
    with pytest.raises(ToolError):
        package.verify_package(out["path"], out["md5"])


def test_scripts_by_installer_type(wg):
    m = {**wg.manifest, "Installers": winget.merged_installers(wg.manifest)}
    nsis, msi, zipped = m["Installers"]
    assert nsis["InstallerSwitches"] == {"Custom": "/NOPLUGINS"}     # root default merged in
    s = scripts.build_scripts(m, nsis, "editor.exe")
    assert 'start "" /wait "editor.exe" /S /NOPLUGINS\r\n' in s["install.bat"]
    inst, uninst = s["install.bat"], s["uninstall.bat"]
    # self-contained: each file carries its own PowerShell part, nothing refers to another file
    for text in (inst, uninst):
        assert text.count(scripts.PS_MARKER) == 1 and "app.ps1" not in text
        head, ps = text.split(scripts.PS_MARKER)
        assert "%~f0" in head and "exit /b" in head.rsplit("iex", 1)[1]   # cmd leaves before the PS part
        assert "$KeyNames = @('ContosoEditor')" in ps and "$NamePrefixes = @('Contoso Editor')" in ps
        assert "param(" not in ps                       # runs through iex
    assert "exit /b 2" in inst and "Start-Process" not in inst.split(scripts.PS_MARKER)[1]
    assert "$UninstallSilent = '/S'" in uninst and "msiexec.exe" in uninst
    assert 'cd /d' not in uninst                        # does not depend on the package folder
    s = scripts.build_scripts(m, msi, "editor.msi")
    assert 'msiexec.exe /i "editor.msi" /qn /norestart /NOPLUGINS' in s["install.bat"]
    assert "{11111111-2222-3333-4444-555555555555}" in s["uninstall.bat"]
    assert scripts.unsupported_reason(zipped)
    assert scripts.unsupported_reason({"InstallerType": "exe"})                       # no silent switch known
    assert scripts.unsupported_reason({"InstallerType": "exe", "InstallerSwitches": {"Silent": "-q"}}) is None
    assert scripts.script_bytes("uninstall.bat", "@echo off 記事本") == "@echo off 記事本".encode("utf-8")  # no BOM
    assert scripts.safe_file_name("https://x/dl?id=1", nsis, "Editor-1.0.0-setup") == "Editor-1.0.0-setup.exe"
    assert scripts.safe_file_name("https://x/My%20Setup%20(1).exe", nsis, "s") == "My_Setup__1_.exe"
    assert publish.pick_installer(m["Installers"], "x64", None) is msi                 # MSI preferred
    assert publish.pick_installer(m["Installers"], "x64", "nullsoft") is nsis
    with pytest.raises(ToolError, match="no publishable installer"):
        publish.pick_installer(m["Installers"], "arm64", None)


def test_icon_sources():
    assert icon.placeholder("Contoso").startswith(b"\x89PNG")
    assert icon.to_png(b"garbage") is None
    assert icon.from_exe(__file__) is None


# ---- winget source ------------------------------------------------------------------------------

async def test_search_and_source(pdeps, wg):
    res = await publish.search_app_source(pdeps, "editor")
    # '<vendor>.editor' is an exact id match, 'Editor Pro' only a prefix match
    assert [r["winget_id"] for r in res["results"]][:2] == [WID, "Other.EditorPro"]
    exact = await publish.search_app_source(pdeps, "ceditor")
    assert exact["results"][0]["winget_id"] == WID
    src = await publish.get_app_source(pdeps, WID)
    assert src["version"] == VER and src["deviceon_version"] == VER and src["publisher"] == "Contoso Ltd."
    assert src["other_versions"] == ["4.1.0"] and src["license"] == "MIT" and src["has_icon"]
    assert src["suggested"]["app_id"] == "ContosoEditor" and src["suggested"]["app_id_free"] is True
    assert src["suggested"]["deviceon_os_tags"]["x64"][0]["tag"] == "win,x64"
    assert [i["publishable"] for i in src["installers"]] == [True, True, False]
    assert "zh-TW" in src["notes"][0]
    # the index is cached: a second lookup downloads no new index
    n = wg.downloads.count(winget.INDEX_URL)
    await publish.get_app_source(pdeps, WID)
    assert wg.downloads.count(winget.INDEX_URL) == n == 1


async def test_tampered_manifest_is_refused(pdeps, wg):
    wg.tamper_manifest = True
    with pytest.raises(ToolError, match="does not match its hash"):
        await publish.get_app_source(pdeps, WID)


async def test_unknown_app_and_version(pdeps):
    with pytest.raises(ToolError, match="not in the winget repository"):
        await publish.get_app_source(pdeps, "Nope.Nothing")
    with pytest.raises(ToolError, match="no version 9.9"):
        await publish.get_app_source(pdeps, WID, "9.9")


async def test_list_publish_options(pdeps):
    out = await publish.list_publish_options(pdeps)
    assert out["repositories"] == [{"id": 2, "name": "Factory Repo", "protocol": "FTP"}]   # master hidden
    assert [c["category"] for c in out["categories"]] == ["tools", "editor"]
    assert out["contacts"][0]["name"] == "Support Desk"


# ---- request / confirm --------------------------------------------------------------------------

async def test_publish_flow(pdeps, fake, wg):
    res = await _request(pdeps)
    assert res["confirm_token"] and not fake.pub_uploads          # step 1 uploads nothing
    s = res["summary"]
    assert s["app"] == {"title": "Contoso Editor", "app_id": "ContosoEditor", "version": VER,
                        "type": "APP (application)", "public": False}
    assert s["source"]["installer"] == "x64 wix" and s["source"]["sha256_check"] == "matches the winget manifest"
    assert s["source"]["signature"] == "Valid, CN=Contoso Ltd."
    assert s["package"]["operating_system"] == "Windows (x64) [win,x64]"
    assert s["package"]["repository"] == "Factory Repo (id 2)"
    assert s["store_entry"]["company"] == "NEW: Contoso Ltd."
    assert s["store_entry"]["support_contact"] == "Support Desk <support@example.com>"   # first contact
    assert s["store_entry"]["icon"] == "winget manifest, 128 px"         # 64 px icon scaled up
    assert s["store_entry"]["keywords"] == ["editor", "text"]
    assert set(s["scripts"]) == {"install.bat", "uninstall.bat"}
    assert any("THIRD-PARTY" in w for w in res["warnings"])

    out = await actions.confirm_action(pdeps, res["confirm_token"])
    assert out["status"] == "published" and out["app_id"] == "ContosoEditor"
    up = fake.pub_uploads[0]
    assert up["stgId"] == 2 and up["parse"] == "SUCCESS" and up["name"].startswith("ContosoEditor(win,x64)-v4.2.1-")
    z = zipfile.ZipFile(io.BytesIO(up["content"]))
    assert z.read("ContosoEditor/editor-4.2.1-x64.msi") == wg.msi
    assert fake.pub_status_calls >= 3                               # followed the async upload to UPLOAD_END
    d = fake.pub_details[0]
    assert d["groupType"] == "ContosoEditor" and d["stgId"] == "2" and d["version"] == VER and d["kind"] == "APP"
    assert d["categories"] == "editor" and d["share"] == "false" and d["title"] == "Contoso Editor"
    assert d["description"] == "<p>輕量文字編輯器。</p><p>支援多種語言。</p>"
    assert d["description_short"] == "輕量文字編輯器。 支援多種語言。"
    assert d["comName"] == "Contoso Ltd." and d["website"] == "https://contoso.example" and "comId" not in d
    assert (d["contact_id"], d["contact_name"]) == ("9", "Support Desk")
    fname, data, ctype = d["icon"]
    assert ctype == "image/png" and data.startswith(b"\x89PNG")


async def test_publish_existing_company_and_options(pdeps, fake):
    fake.pub_companies.append({"pcid": 6, "name": "contoso ltd."})
    res = await _request(pdeps, installer_type="nullsoft", contact="other@example.com", share=True,
                         keywords=["a", "b"], storage="Factory Repo")
    assert res["summary"]["store_entry"]["company"] == "contoso ltd."
    assert any("share=true" in w for w in res["warnings"])
    await actions.confirm_action(pdeps, res["confirm_token"])
    d = fake.pub_details[0]
    assert d["comId"] == "6" and "comName" not in d and d["contact_id"] == "10" and d["share"] == "true"
    assert d["keywords"] == "a,b"
    z = zipfile.ZipFile(io.BytesIO(fake.pub_uploads[0]["content"]))
    assert "ContosoEditor/editor-4.2.1-x64.exe" in z.namelist()


async def test_publish_refusals(pdeps, fake, wg):
    fake.pub_used_types.add("ContosoEditor")
    with pytest.raises(ToolError, match="used by another DeviceOn account"):
        await _request(pdeps)
    fake.pub_used_types.discard("ContosoEditor")
    # typeValid is true for the account's own app, so existence is checked through its packages
    fake.ota_app_storages["ContosoEditor"] = [{"stgId": 2, "stgName": "Factory Repo"}]
    fake.ota_app_versions[(2, "ContosoEditor")] = [{"version": "4.1.0", "platforms": ["Windows (x64)"]}]
    with pytest.raises(ToolError, match="already exists in the App Store .*request_publish_version"):
        await _request(pdeps)
    fake.ota_app_storages.pop("ContosoEditor")
    with pytest.raises(ToolError, match="category 'games' not found"):
        await _request(pdeps, categories=["games"])
    with pytest.raises(ToolError, match="at most 3"):
        await _request(pdeps, categories=["a", "b", "c", "d"])
    with pytest.raises(ToolError, match="repository 'Master' not found"):
        await _request(pdeps, storage="Master")
    with pytest.raises(ToolError, match="operating system 'android' not found"):
        await _request(pdeps, os_tag="android")
    wg.tamper_installer = True
    with pytest.raises(ToolError, match="does not match the SHA-256"):
        await _request(pdeps)
    assert not fake.pub_uploads


async def test_upload_rejected_by_parser(pdeps, fake):
    res = await _request(pdeps)
    fake.pub_parse_error = "PACKAGE_INVALID"
    with pytest.raises(ToolError, match="rejected the package .*PACKAGE_INVALID"):
        await actions.confirm_action(pdeps, res["confirm_token"])
    assert not fake.pub_details                                    # no App Store entry for a failed upload


async def test_upload_refused(pdeps, fake):
    res = await _request(pdeps)
    fake.pub_upload_result = "PACKAGE_EXIST"
    with pytest.raises(ToolError, match="PACKAGE_EXIST"):
        await actions.confirm_action(pdeps, res["confirm_token"])


async def test_placeholder_icon_when_no_source(pdeps, wg):
    wg.manifest.pop("Icons")
    wg._build()
    res = await _request(pdeps, installer_type="nullsoft")
    assert res["summary"]["store_entry"]["icon"].startswith("placeholder (first letter)")


async def test_toolset_registration_never_auto_confirms(fake, tmp_path):
    from conftest import make_settings
    from deviceon_mcp.client import DeviceOnClient
    from deviceon_mcp.confirm_store import ConfirmStore
    from deviceon_mcp.deps import Deps

    settings = make_settings(auto_confirm=frozenset({"all"}), publish_cache_dir=str(tmp_path))
    client = DeviceOnClient(settings, transport=fake.transport())
    d = Deps(settings=settings, client=client, confirm=ConfirmStore(300))
    mcp = FastMCP("t")
    register_toolsets(mcp, d, ("ota_publish",))
    names = {t.name for t in await mcp.list_tools()}
    assert {"search_app_source", "get_app_source", "list_publish_options", "request_publish_app",
            "confirm_action"} <= names
    assert publish.ACTION in d.actions and publish.ICON_ACTION in d.actions
    assert {"request_update_app_icon", "request_publish_version", "list_app_versions", "request_delete_app"} <= names
    await client.aclose()


# ---- icons ----------------------------------------------------------------------------------------

def test_msi_stream_names_and_upscale():
    alpha = icon._MSI_ALPHABET

    def enc(name: str) -> str:   # inverse of msi_stream_name for plain names
        out, i = [], 0
        while i < len(name):
            a = alpha.index(name[i])
            if i + 1 < len(name):
                out.append(chr(0x3800 + a + (alpha.index(name[i + 1]) << 6)))
                i += 2
            else:
                out.append(chr(0x4800 + a))
                i += 1
        return "".join(out)

    assert icon.msi_stream_name(enc("Icon.AppIcon.exe")) == "Icon.AppIcon.exe"
    assert icon.msi_stream_name("䡀" + enc("Property")) == "!Property"
    assert icon.from_msi(__file__) is None and icon.from_installer(None) is None
    small = _png(48)
    assert icon.px(icon.upscale(small)) == 144 and icon.upscale(_png(200)) == _png(200)


async def test_icon_from_website_when_installer_has_none(pdeps, wg):
    wg.manifest.pop("Icons")
    wg.site = True
    wg._build()
    res = await _request(pdeps, installer_type="nullsoft")
    # the declared-largest link (apple-touch-icon, 180 px) wins over the 16 px icon
    assert res["summary"]["store_entry"]["icon"] == "website (contoso.example), 180 px"


async def test_update_icon_of_published_app(pdeps, fake, wg):
    fake.pub_apps["PuTTY"] = {
        "groupType": "PuTTY", "title": "PuTTY", "categories": ["tools", "editor"], "keywords": ["ssh", "telnet"],
        "description": "<p>SSH 用戶端</p>", "contact_id": 9, "comId": 6, "lastupdate": "12/03/2026",
        "icon": "data:image/png;base64,OLD", "image1": "data:image/png;base64,SHOT1", "image2": None}
    fake.ota_app_storages["PuTTY"] = [{"stgId": 2, "stgName": "Factory Repo"}]
    with pytest.raises(ToolError, match="winget_id"):
        await publish.request_update_app_icon(pdeps, "PuTTY")
    with pytest.raises(ToolError, match="not found in the App Store"):
        await publish.request_update_app_icon(pdeps, "Nope", winget_id=WID)
    res = await publish.request_update_app_icon(pdeps, "PuTTY", winget_id=WID)
    assert res["summary"]["icon_source"] == "winget manifest" and res["summary"]["icon_size_px"] == 128
    assert not fake.pub_patches
    out = await actions.confirm_action(pdeps, res["confirm_token"])
    assert out["status"] == "icon_updated"
    q, form = fake.pub_patches[0]
    assert q == {"stgId": "2", "groupType": "PuTTY"}
    # the PATCH is partial (skipNull): only the icon is sent, everything else stays as it is
    assert set(form) == {"icon"}
    fname, data, ctype = form["icon"]
    assert ctype == "image/png" and icon.px(data) == 128


async def test_update_icon_from_url_and_no_icon_found(pdeps, fake, wg):
    fake.pub_apps["PuTTY"] = {"groupType": "PuTTY", "title": "PuTTY"}
    fake.ota_app_storages["PuTTY"] = [{"stgId": 2}]
    wg.site = True
    res = await publish.request_update_app_icon(pdeps, "PuTTY", image_url="https://contoso.example/img/touch.png")
    assert res["summary"]["icon_size_px"] == 180
    with pytest.raises(ToolError, match="not a readable image"):
        await publish.request_update_app_icon(pdeps, "PuTTY", image_url="https://contoso.example/missing.png")
    wg.manifest.pop("Icons")
    wg.site = False
    wg._build()
    with pytest.raises(ToolError, match="no icon found"):
        await publish.request_update_app_icon(pdeps, "PuTTY", winget_id=WID)


# ---- new version / delete ------------------------------------------------------------------------

def _existing_app(fake, versions=("4.1.0",)):
    fake.ota_app_storages["ContosoEditor"] = [{"stgId": 2, "stgName": "Factory Repo"}]
    fake.ota_app_versions[(2, "ContosoEditor")] = [{"version": v, "platforms": ["Windows (x64)"]} for v in versions]
    fake.pub_pkgs["ContosoEditor"] = [{"pkgName": f"ContosoEditor(win,x64)-v{v}-{i:032x}.zip", "pkgVersion": v,
                                       "pkgFeatureTags": "removeFile"} for i, v in enumerate(versions)]
    fake.pub_apps["ContosoEditor"] = {"groupType": "ContosoEditor", "title": "Contoso Editor", "ownerId": 77,
                                      "platforms": ["Windows (x64)"]}


async def test_publish_new_version(pdeps, fake, wg):
    _existing_app(fake)
    res = await publish.request_publish_version(pdeps, "ContosoEditor", WID, changelog="修正錯誤")
    s = res["summary"]
    assert s["app"]["version"] == "4.1.0 -> 4.2.1" and s["package"]["operating_system"] == "Windows (x64) [win,x64]"
    assert s["changelog"] == "修正錯誤" and set(s["scripts"]) == {"install.bat", "uninstall.bat"}
    assert not fake.pub_uploads
    out = await actions.confirm_action(pdeps, res["confirm_token"])
    assert out["status"] == "version_published" and "store_entry_error" not in out
    up = fake.pub_uploads[0]
    assert up["parse"] == "SUCCESS" and up["name"].startswith("ContosoEditor(win,x64)-v4.2.1-")
    q, form = fake.pub_patches[0]
    assert q == {"stgId": "2", "groupType": "ContosoEditor"}
    assert set(form) == {"version", "lastupdate"} and form["version"] == "4.2.1"   # like the Portal: nothing else
    assert not fake.pub_details                                                    # no new App Store entry


async def test_new_version_refusals(pdeps, fake):
    with pytest.raises(ToolError, match="has no package in the App Store"):
        await publish.request_publish_version(pdeps, "ContosoEditor", WID)
    _existing_app(fake, ("4.2.1", "4.1.0"))
    with pytest.raises(ToolError, match="already in the App Store"):
        await publish.request_publish_version(pdeps, "ContosoEditor", WID)
    _existing_app(fake, ("5.0.0",))
    with pytest.raises(ToolError, match="not newer than the newest published version 5.0.0"):
        await publish.request_publish_version(pdeps, "ContosoEditor", WID)
    assert not fake.pub_uploads


async def test_list_versions_and_delete_one(pdeps, fake):
    _existing_app(fake, ("4.2.1", "4.1.0"))
    fake.pub_schedules["ContosoEditor"] = 1
    lst = await publish.list_app_versions(pdeps, "ContosoEditor")
    assert [v["version"] for v in lst["versions"]] == ["4.2.1", "4.1.0"]
    assert lst["versions"][0]["packages"][0].startswith("ContosoEditor(win,x64)-v4.2.1-")
    with pytest.raises(ToolError, match="has no version 9.0.0"):
        await publish.request_delete_app(pdeps, "ContosoEditor", "9.0.0")
    res = await publish.request_delete_app(pdeps, "ContosoEditor", "4.2.1")
    assert res["summary"]["delete"].startswith("version 4.2.1 of ContosoEditor")
    assert any("newest version; 4.1.0 becomes" in w for w in res["warnings"])
    assert any("1 OTA schedule" in w for w in res["warnings"])
    assert not fake.pub_deletes
    out = await actions.confirm_action(pdeps, res["confirm_token"])
    assert (out["status"], out["version"], out["remaining_versions"]) == ("deleted", "4.2.1", ["4.1.0"])
    path, params = fake.pub_deletes[0]
    assert path.endswith("cluster/package") and params["stgId"] == ["2"] and len(params["names"]) == 1
    assert fake.pub_delete_status_calls >= 2                 # waited for DELETE_END


async def test_delete_whole_app_and_verify(pdeps, fake):
    _existing_app(fake, ("4.2.1", "4.1.0"))
    res = await publish.request_delete_app(pdeps, "ContosoEditor")
    assert "whole app ContosoEditor (all 2 versions" in res["summary"]["delete"]
    await actions.confirm_action(pdeps, res["confirm_token"])
    path, params = fake.pub_deletes[0]
    assert path.endswith("bytype/package") and params["groupType"] == ["ContosoEditor"]
    with pytest.raises(ToolError, match="has no package"):
        await publish.list_app_versions(pdeps, "ContosoEditor")
    # the server says success but nothing went away (e.g. another account owns it): reported, not hidden
    _existing_app(fake)
    fake.pub_delete_ignored = True
    res = await publish.request_delete_app(pdeps, "ContosoEditor")
    with pytest.raises(ToolError, match="still has version"):
        await actions.confirm_action(pdeps, res["confirm_token"])


# ---- trial install ----------------------------------------------------------------------------------

from fake_deviceon import AGENT_ID, DID  # noqa: E402


def _trial_setup(fake):
    _existing_app(fake)
    fake.ota_known_types.add("ContosoEditor")      # caninstall accepts the app's groupType
    fake.now += 90_000                             # out of the fake's CPU spike


def _entry(version="4.1.0"):
    return {"pkgType": "ContosoEditor(win,x64)", "title": "Contoso Editor", "pkgVersion": version,
            "installedPkgName": f"ContosoEditor(win,x64)-v{version}-{0:032x}.zip", "storageId": 2,
            "pkgOwnerId": 77, "removable": True}


def _fake_wait(fake, monkeypatch, install="success", leave_entry=True, uninstall="success", remove_entry=True):
    calls = []

    async def wait(deps, did, pkg_name=None, timeout_sec=1800, poll_sec=15, progress=None, since_ms=None):
        calls.append({"pkg_name": pkg_name, "since_ms": since_ms, "timeout_sec": timeout_sec})
        phase = "install" if len(calls) == 1 else "uninstall"
        if phase == "install":
            if leave_entry:
                fake.ota_device_packages[AGENT_ID] = [_entry()]
            result = install
        else:
            if remove_entry:
                fake.ota_device_packages[AGENT_ID] = []
            result = uninstall
        fake.now += 30_000
        job = {"session_id": len(calls), "result": result}
        if result == "failed":
            job["error"] = {"name": "DEPLOY_FAILED"}
        return {"result": result, "finished": True, "job": job, "waited_sec": 30}

    monkeypatch.setattr(trial.status, "wait_for_ota_completion", wait)
    return calls


async def test_list_trial_devices(pdeps, fake):
    _trial_setup(fake)
    out = await trial.list_trial_devices(pdeps, "ContosoEditor")
    assert out["version"] == "4.1.0" and [d["did"] for d in out["devices"]] == [DID]
    assert "uninstalls it" in out["notes"][0]
    fake.ota_device_packages[AGENT_ID] = [_entry("4.0.0")]      # an older version already there
    out = await trial.list_trial_devices(pdeps, "ContosoEditor")
    assert out["devices"] == [] and "trial's uninstall would remove it" in out["not_suitable"][0]["why"]


async def test_trial_passes_and_cleans_up(pdeps, fake, monkeypatch):
    _trial_setup(fake)
    calls = _fake_wait(fake, monkeypatch)
    res = await trial.request_trial_install(pdeps, "ContosoEditor", DID)
    assert res["summary"]["app"] == "Contoso Editor 4.1.0" and len(res["summary"]["plan"]) == 4
    assert "ends as it was before" in res["summary"]["clean_up"]
    assert not fake.ota_installs                                  # nothing sent before the yes
    out = await actions.confirm_action(pdeps, res["confirm_token"])
    assert out["result"] == "passed" and out["device_clean"] is True
    assert out["installed_check"] == "DeviceOn lists ContosoEditor 4.1.0"
    assert out["removed_check"] == "DeviceOn no longer lists the app"
    install, uninstall = fake.ota_installs
    assert install["groupType"] == "ContosoEditor" and install["version"] == "4.1.0" and install["pkgOwnerId"] == 77
    assert uninstall["pkgName"] == _entry()["installedPkgName"] and uninstall["stgId"] == 2
    assert fake.ota_install_paths == ["/rmm/upgradecontrol/devgroup/upgrader", "DELETE /rmm/upgradecontrol/upgrader"]
    # the uninstall wait only counts jobs that started after the install finished
    assert calls[0]["pkg_name"] == "ContosoEditor" and calls[1]["pkg_name"] == _entry()["installedPkgName"]
    assert calls[1]["since_ms"] > calls[0]["since_ms"]


async def test_trial_failed_install_leftovers_are_removed(pdeps, fake, monkeypatch):
    _trial_setup(fake)
    _fake_wait(fake, monkeypatch, install="failed", leave_entry=True)
    res = await trial.request_trial_install(pdeps, "ContosoEditor", DID)
    out = await actions.confirm_action(pdeps, res["confirm_token"])
    assert out["result"] == "install_failed" and out["device_clean"] is True
    assert out["install"]["error"] == {"name": "DEPLOY_FAILED"} and len(fake.ota_installs) == 2


async def test_trial_failed_install_nothing_to_remove(pdeps, fake, monkeypatch):
    _trial_setup(fake)
    _fake_wait(fake, monkeypatch, install="failed", leave_entry=False)
    res = await trial.request_trial_install(pdeps, "ContosoEditor", DID)
    out = await actions.confirm_action(pdeps, res["confirm_token"])
    assert out["result"] == "install_failed" and out["device_clean"] is None and len(fake.ota_installs) == 1
    assert "diagnose_ota_failure" in out["next_step"]


async def test_trial_uninstall_failure_is_reported(pdeps, fake, monkeypatch):
    _trial_setup(fake)
    _fake_wait(fake, monkeypatch, uninstall="failed", remove_entry=True)   # list dropped it, the job failed
    res = await trial.request_trial_install(pdeps, "ContosoEditor", DID)
    out = await actions.confirm_action(pdeps, res["confirm_token"])
    assert out["result"] == "uninstall_failed" and out["device_clean"] is False
    assert "Programs and Features" in out["next_step"]


async def test_trial_refusals(pdeps, fake):
    _trial_setup(fake)
    fake.ota_device_packages[AGENT_ID] = [_entry()]
    with pytest.raises(ToolError, match="already has ContosoEditor"):
        await trial.request_trial_install(pdeps, "ContosoEditor", DID)
    fake.ota_device_packages[AGENT_ID] = []
    fake.ota_installable[1] = []
    with pytest.raises(ToolError, match="does not offer"):
        await trial.request_trial_install(pdeps, "ContosoEditor", DID)
    fake.ota_installable[1] = [AGENT_ID]
    for p in fake.pub_pkgs["ContosoEditor"]:
        p["pkgFeatureTags"] = ""
    with pytest.raises(ToolError, match="no uninstall step"):
        await trial.request_trial_install(pdeps, "ContosoEditor", DID)
    assert not fake.ota_installs


async def test_trial_tools_need_ota_control(fake, tmp_path):
    from conftest import make_settings
    from deviceon_mcp.client import DeviceOnClient
    from deviceon_mcp.confirm_store import ConfirmStore
    from deviceon_mcp.deps import Deps

    for toolsets, expected in ((("ota_publish",), False), (("ota_publish", "ota_control"), True)):
        settings = make_settings(toolsets=toolsets, publish_cache_dir=str(tmp_path))
        client = DeviceOnClient(settings, transport=fake.transport())
        d = Deps(settings=settings, client=client, confirm=ConfirmStore(300))
        mcp = FastMCP("t")
        register_toolsets(mcp, d, toolsets)
        names = {t.name for t in await mcp.list_tools()}
        assert ({"list_trial_devices", "request_trial_install"} <= names) is expected
        await client.aclose()


async def test_trial_pending_results(pdeps, fake, monkeypatch):
    # install result not written yet but DeviceOn lists the version: accepted; the same for the uninstall is not,
    # because DeviceOn drops the app from its list even when the uninstall fails
    _trial_setup(fake)
    _fake_wait(fake, monkeypatch, install="result_pending", uninstall="result_pending")
    res = await trial.request_trial_install(pdeps, "ContosoEditor", DID)
    out = await actions.confirm_action(pdeps, res["confirm_token"])
    assert out["install"]["note"].startswith("result not recorded yet")
    assert out["result"] == "uninstall_result_pending" and out["device_clean"] is None
    assert "get_ota_status" in out["next_step"]


async def test_icon_from_chocolatey_same_app_only(pdeps, wg):
    # No winget icon; the exe installer's own icon would be the setup tool's. The Chocolatey package with the
    # same title AND project domain wins; a same-titled package of another domain and a similar title do not.
    wg.manifest.pop("Icons")
    wg.choco = True
    wg.site = True
    wg._build()
    res = await _request(pdeps, installer_type="nullsoft")
    assert res["summary"]["store_entry"]["icon"] == "chocolatey package, 128 px"
    assert "https://icons.example/editor.png" in wg.downloads
    assert "https://icons.example/other.png" not in wg.downloads and "https://icons.example/pro.png" not in wg.downloads
    assert not any(u.startswith("https://contoso.example") for u in wg.downloads)   # website not needed

