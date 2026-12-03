"""App icon for the App Store entry, as PNG (128-256 px, well under the Portal's 1 MB limit).

The goal is the application's own icon, not the installer's: an exe installer usually carries the setup tool's icon
(Inno Setup's arrow-into-tray, NSIS's box), and some MSIs store the installer icon as their ARP icon (PuTTY).
find_icon tries, in order:
1. the winget manifest's Icons (IconUrl on the winget CDN, checked against IconSha256),
2. the Chocolatey community package's IconUrl (curated app icons). A package is used only when its title equals
   the winget PackageName and, when both have one, its ProjectUrl is on the same domain as the winget
   PackageUrl/PublisherUrl, so a similarly named app (Notepad2 for Notepad++) is not taken,
3. the app's website (PackageUrl, then PublisherUrl): <link rel="apple-touch-icon"/"icon">, /favicon.ico, if
   at least 128 px,
4. the icon inside the installer: an MSI's Icon table (streams 'Icon.<name>', .ico or an icon-only PE file), or
   the .exe's RT_GROUP_ICON resource (pefile),
5. the largest of the smaller icons found above,
6. a placeholder like the Portal draws one: a coloured app window with the app name's first letter.
SVG icons are skipped (Pillow cannot render them). Icons smaller than 128 px are scaled up by a whole factor
(nearest neighbour, so pixel icons stay sharp).
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import io
import logging
import re
import struct
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

log = logging.getLogger("deviceon_mcp.publish")

MAX_PX = 256


def to_png(data: bytes) -> bytes | None:
    """Any image Pillow reads (ico, png, jpeg, bmp ...) -> PNG of its largest frame, at most 256 px."""
    from PIL import Image

    try:
        img = Image.open(io.BytesIO(data))
        if img.format == "ICO":
            sizes = sorted(img.info.get("sizes") or [], key=lambda s: s[0] * s[1])
            if sizes:
                img.size = sizes[-1]
        img.load()
        img = img.convert("RGBA")
        if max(img.size) > MAX_PX:
            img.thumbnail((MAX_PX, MAX_PX))
        out = io.BytesIO()
        img.save(out, "PNG", optimize=True)
        return out.getvalue()
    except Exception as ex:  # untrusted image data: any decoding error just means "no icon"
        log.info("icon not usable: %s", ex)
        return None


def _icon_rank(icon: dict) -> tuple:
    res = str(icon.get("IconResolution") or "")
    px = int(res.split("x")[0]) if res.split("x")[0].isdigit() else (512 if res == "custom" else 0)
    theme = 0 if str(icon.get("IconTheme") or "default").lower() in ("default", "light") else 1
    kind = {"png": 0, "ico": 1, "jpeg": 2}.get(str(icon.get("IconFileType") or "").lower(), 3)
    return (theme, -px, kind)


async def from_winget(web, icons: list | None) -> tuple[bytes, str] | None:
    for icon in sorted((i for i in icons or [] if isinstance(i, dict) and i.get("IconUrl")), key=_icon_rank):
        try:
            resp = await web.get(icon["IconUrl"])
        except Exception as ex:
            log.info("icon download failed: %s", ex)
            continue
        if resp.status_code != 200 or len(resp.content) > 5 * 1024 * 1024:
            continue
        want = str(icon.get("IconSha256") or "").lower()
        if want and hashlib.sha256(resp.content).hexdigest() != want:
            log.warning("icon %s does not match IconSha256, skipped", icon["IconUrl"])
            continue
        png = to_png(resp.content)
        if png:
            return png, "winget manifest"
    return None


def _pe_icon(pe) -> bytes | None:
    """Largest icon of the first icon group of a parsed PE file, rebuilt as .ico and converted to PNG."""
    import pefile

    pe.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_RESOURCE"]])
    root = getattr(pe, "DIRECTORY_ENTRY_RESOURCE", None)
    if root is None:
        return None
    by_type = {e.id: e for e in root.entries if e.id is not None}
    group_dir = by_type.get(pefile.RESOURCE_TYPE["RT_GROUP_ICON"])
    icon_dir = by_type.get(pefile.RESOURCE_TYPE["RT_ICON"])
    if group_dir is None or icon_dir is None:
        return None

    def first_data(entry):
        while hasattr(entry, "directory"):
            entry = entry.directory.entries[0]
        return pe.get_data(entry.data.struct.OffsetToData, entry.data.struct.Size)

    icons = {e.id: first_data(e) for e in icon_dir.directory.entries}
    grp = first_data(group_dir.directory.entries[0])
    _res, _type, count = struct.unpack_from("<HHH", grp, 0)
    entries = []
    for i in range(count):
        w, h, colors, _r, planes, bits, _size, rid = struct.unpack_from("<BBBBHHIH", grp, 6 + i * 14)
        if rid in icons:
            entries.append((w or 256, h or 256, colors, planes, bits, icons[rid]))
    if not entries:
        return None
    w, h, colors, planes, bits, data = max(entries, key=lambda e: (e[0] * e[1], e[4]))
    ico = struct.pack("<HHH", 0, 1, 1) + struct.pack(
        "<BBBBHHII", w % 256, h % 256, colors, 0, planes, bits, len(data), 22) + data
    return to_png(ico)


def from_exe(path: str) -> bytes | None:
    try:
        import pefile

        return _pe_icon(pefile.PE(path, fast_load=True))
    except Exception as ex:  # malformed or packed executables: try the next source
        log.info("no icon from %s: %s", path, ex)
        return None


def _icon_blob_to_png(data: bytes) -> bytes | None:
    if data[:2] == b"MZ":
        try:
            import pefile

            return _pe_icon(pefile.PE(data=data, fast_load=True))
        except Exception as ex:
            log.info("no icon in PE blob: %s", ex)
            return None
    return to_png(data)


_MSI_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz._"


def msi_stream_name(name: str) -> str:
    """Decode an MSI storage stream name (two name characters packed into one of U+3800-U+47FF, one into
    U+4800-U+483F, U+4840 = table prefix '!')."""
    out = []
    for ch in name:
        c = ord(ch)
        if 0x3800 <= c < 0x4800:
            c -= 0x3800
            out += [_MSI_ALPHABET[c & 0x3F], _MSI_ALPHABET[(c >> 6) & 0x3F]]
        elif 0x4800 <= c < 0x4840:
            out.append(_MSI_ALPHABET[c - 0x4800])
        elif c == 0x4840:
            out.append("!")
        else:
            out.append(ch)
    return "".join(out)


def from_msi(path: str) -> bytes | None:
    """Largest icon among the MSI's Icon table streams ('Icon.<name>': .ico data, or a PE file with icons)."""
    try:
        import olefile

        with olefile.OleFileIO(path) as ole:
            best = None
            for entry in ole.listdir(streams=True, storages=False):
                if len(entry) != 1 or not msi_stream_name(entry[0]).startswith("Icon."):
                    continue
                if ole.get_size(entry) > 5 * 1024 * 1024:
                    continue
                png = _icon_blob_to_png(ole.openstream(entry).read())
                if png and (best is None or px(png) > px(best)):
                    best = png
            return best
    except Exception as ex:  # not an OLE file, damaged MSI: try the next source
        log.info("no icon from %s: %s", path, ex)
        return None


def from_installer(path: str | None) -> bytes | None:
    if not path:
        return None
    low = path.lower()
    if low.endswith(".msi"):
        return from_msi(path)
    if low.endswith(".exe"):
        return from_exe(path)
    return None


def px(png: bytes) -> int:
    """Longest side of an image, 0 if unreadable."""
    from PIL import Image

    try:
        return max(Image.open(io.BytesIO(png)).size)
    except Exception:
        return 0


def upscale(png: bytes, min_px: int = 128) -> bytes:
    """Scale small icons up by a whole factor (nearest neighbour) so the Portal does not show them blurred."""
    from PIL import Image

    img = Image.open(io.BytesIO(png))
    side = max(img.size)
    if not side or side >= min_px:
        return png
    f = -(-min_px // side)
    img = img.resize((img.size[0] * f, img.size[1] * f), Image.NEAREST)
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()


class _IconLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links: list[tuple[int, int, str]] = []   # (declared size, rel rank, href)

    def handle_starttag(self, tag, attrs):
        if tag != "link":
            return
        a = {k.lower(): (v or "") for k, v in attrs}
        rel, href = a.get("rel", "").lower(), a.get("href", "").strip()
        if not href or "icon" not in rel or "mask-icon" in rel or href.lower().split("?")[0].endswith(".svg"):
            return
        size = 0
        for part in a.get("sizes", "").lower().split():
            w = part.split("x")[0]
            size = max(size, int(w) if w.isdigit() else 0)
        if not size and "apple-touch-icon" in rel:
            size = 180   # the usual apple-touch-icon size when none is declared
        self.links.append((size, 0 if "apple-touch-icon" in rel else 1, href))


async def _fetch(web, url: str, limit: int):
    try:
        resp = await web.get(url, timeout=20)
    except Exception as ex:
        log.info("fetch %s failed: %s", url, ex)
        return None
    if resp.status_code != 200 or len(resp.content) > limit:
        return None
    return resp


async def from_website(web, urls: list) -> tuple[bytes, str] | None:
    """Largest icon a site declares (apple-touch-icon, <link rel=icon>, /favicon.ico); SVG is skipped."""
    for base in urls:
        base = str(base or "").strip()
        if not base.startswith(("https://", "http://")):
            continue
        page = await _fetch(web, base, 2 * 1024 * 1024)
        candidates: list[str] = []
        if page is not None and "html" in page.headers.get("content-type", "html"):
            parser = _IconLinks()
            try:
                parser.feed(page.text[:500_000])
            except Exception:
                pass
            final = str(page.url)
            candidates = [urljoin(final, h) for _s, _r, h in sorted(parser.links, key=lambda x: (-x[0], x[1]))]
        candidates.append(urljoin(base, "/favicon.ico"))
        best = None
        seen = set()
        for url in candidates:
            if url in seen or not url.startswith(("https://", "http://")):
                continue
            seen.add(url)
            if len(seen) > 6:
                break
            resp = await _fetch(web, url, 2 * 1024 * 1024)
            png = to_png(resp.content) if resp is not None else None
            if png and (best is None or px(png) > px(best)):
                best = png
            if best and px(best) >= MAX_PX // 2:
                break
        if best:
            return best, f"website ({urlparse(base).netloc})"
    return None


CHOCO_SEARCH = "https://community.chocolatey.org/api/v2/Search()"
GOOD_PX = 64
BIG_PX = 128


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9+]", "", str(text or "").lower())


def _domain(url: str) -> str:
    host = urlparse(str(url or "")).netloc.lower().split(":")[0]
    return host[4:] if host.startswith("www.") else host


async def from_chocolatey(web, manifest: dict) -> tuple[bytes, str] | None:
    """IconUrl of the Chocolatey package that is the same app (same title, same project domain)."""
    name = _norm(manifest.get("PackageName"))
    if not name:
        return None
    domains = {_domain(manifest.get(k)) for k in ("PackageUrl", "PublisherUrl")} - {""}
    terms = [t for t in dict.fromkeys([manifest.get("Moniker"), manifest.get("PackageName")]) if t]
    seen: set[str] = set()
    for term in terms:
        try:
            resp = await web.get(CHOCO_SEARCH, timeout=20, params={
                "searchTerm": f"'{term}'", "targetFramework": "''", "includePrerelease": "false", "$top": "10"})
        except Exception as ex:
            log.info("chocolatey search failed: %s", ex)
            return None
        if resp.status_code != 200:
            return None
        for entry in re.findall(r"<entry>(.*?)</entry>", resp.text, re.S):
            def field(tag: str) -> str:
                m = re.search(rf"<d:{tag}[^>]*>(.*?)</d:{tag}>", entry, re.S)
                return html.unescape(m.group(1)).strip() if m else ""

            title, icon_url, project = field("Title"), field("IconUrl"), field("ProjectUrl")
            if _norm(title) != name or not icon_url.startswith(("https://", "http://")) or icon_url in seen:
                continue
            if domains and project and _domain(project) not in domains:
                continue
            seen.add(icon_url)
            if icon_url.lower().split("?")[0].endswith(".svg"):
                continue
            got = await _fetch(web, icon_url, 2 * 1024 * 1024)
            png = to_png(got.content) if got is not None else None
            if png:
                return png, "chocolatey package"
    return None


async def find_icon(web, manifest: dict, installer_path: str | None, app_name: str) -> tuple[bytes, str]:
    """(PNG, source description) by the order in the module docstring; always returns something."""
    got = await from_winget(web, manifest.get("Icons"))
    if got:
        return upscale(got[0]), got[1]
    found: list[tuple[bytes, str]] = []
    choco = await from_chocolatey(web, manifest)
    if choco and px(choco[0]) >= GOOD_PX:
        return upscale(choco[0]), choco[1]
    if choco:
        found.append(choco)
    site = await from_website(web, [manifest.get("PackageUrl"), manifest.get("PublisherUrl")])
    if site and px(site[0]) >= BIG_PX:
        return upscale(site[0]), site[1]
    if site:
        found.append(site)
    inst = await asyncio.to_thread(from_installer, installer_path)
    if inst and px(inst) >= GOOD_PX:
        return upscale(inst), "installer"
    if inst:
        found.append((inst, "installer"))
    if found:
        best = max(found, key=lambda f: px(f[0]))
        return upscale(best[0]), best[1]
    return placeholder(app_name), "placeholder (first letter)"


def placeholder(app_name: str) -> bytes:
    """The Portal's generatePlaceholderLogo: coloured square, white window with three dots, first letter."""
    from PIL import Image, ImageDraw, ImageFont

    size = 240
    digest = hashlib.md5((app_name or "A").encode("utf-8")).digest()
    color = (64 + digest[0] % 128, 64 + digest[1] % 128, 64 + digest[2] % 128)
    img = Image.new("RGB", (size, size), color)
    d = ImageDraw.Draw(img)
    win_w, win_h = size * 0.88, size * 0.66
    x0, y0 = size * 0.5 - win_w / 2, size * 0.59 - win_h / 2
    d.rectangle([x0, y0, x0 + win_w, y0 + win_h], fill="white")
    r, gap = 12, 34
    for i in range(3):
        cx = size - 22 - gap * 3 + gap * i + gap / 2
        d.ellipse([cx - r, 12 - r + 4, cx + r, 12 + r + 4], fill="white")
    letter = next((c for c in (app_name or "A") if c.isalnum()), "A").upper()
    try:
        font = ImageFont.load_default(size=int(win_h * 0.8))
    except TypeError:  # Pillow < 10.1
        font = ImageFont.load_default()
    d.text((size * 0.5, size * 0.6), letter, fill=color, font=font, anchor="mm")
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()
