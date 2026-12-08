"""Operating-system targets of an app: which DeviceOn OS tags a package is built for.

DeviceOn's tags (otadevicemanager/tagDevice) come from the agents, e.g. on a real server:
    'win,x64,x86'  Windows (x64)        'win,x86'  Windows (x86)
    'ubuntu22.04,x64'  Ubuntu 22 (x86_64)        'aarch64,arm,ubuntu20.04'  Ubuntu 20 (aarch64)
    'centos7.7.1908,x64'  CentOS 7 (x86_64)      'jetson,nvidia,risc,ubuntu'  (no arch in the title)
So the architecture is read from the title's parentheses first (the Windows x64 tag also contains 'x86'), then
from the tokens. One package is built per tag; several packages go into one '-group-' zip.

A target is one of:
- 'windows-x64' / 'windows-x86' / 'windows-arm64': the one Windows tag of that architecture,
- 'linux-x64' / 'linux-arm64': every Debian/Ubuntu tag of that architecture (apt and .deb need dpkg),
- a DeviceOn tag ('ubuntu22.04,x64') or title ('Ubuntu 22 (x86_64)') for anything else.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from mcp.server.fastmcp.exceptions import ToolError

from . import package

_ARCH_WORDS = {
    "x64": ("x64", "x86_64", "amd64", "x86-64"),
    "x86": ("x86", "i386", "i686", "x32"),
    "arm64": ("aarch64", "arm64", "arm64-v8a", "arm64_v8a"),
}
DEB_FAMILY = ("ubuntu", "debian", "jelinaos")
RPM_FAMILY = ("centos", "rhel", "redhat", "fedora", "rocky", "alma")


@dataclass(frozen=True)
class Target:
    tag: str            # sorted DeviceOn tag
    title: str
    os: str             # windows / deb (Debian, Ubuntu) / rpm / linux (other Linux) / android / unknown
    arch: str | None    # x64 / x86 / arm64 / None

    @property
    def label(self) -> str:
        return f"{self.title} [{self.tag}]"


def tag_tokens(tag: str) -> set[str]:
    return {t.strip().lower() for t in str(tag or "").split(",") if t.strip()}


def tag_arch(t: dict) -> str | None:
    m = re.search(r"\(([^)]*)\)\s*$", str(t.get("title") or ""))
    if m:
        first = m.group(1).split(",")[0].strip().lower()
        for arch, words in _ARCH_WORDS.items():
            if first in words:
                return arch
    tokens = tag_tokens(t.get("tag"))
    for arch in ("x64", "arm64", "x86"):      # x64 before x86: 'win,x64,x86' is the x64 tag
        if tokens & set(_ARCH_WORDS[arch]):
            return arch
    return None


def tag_os(t: dict) -> str:
    tokens = tag_tokens(t.get("tag"))
    title = str(t.get("title") or "").lower()
    if any(x.startswith("win") for x in tokens) or title.startswith("windows"):
        return "windows"
    if any(x.startswith("android") for x in tokens) or title.startswith("android"):
        return "android"
    if any(x.startswith(DEB_FAMILY) for x in tokens) or title.startswith(("ubuntu", "debian")):
        return "deb"
    if any(x.startswith(RPM_FAMILY) for x in tokens) or title.startswith(("centos", "red hat")):
        return "rpm"
    if tokens & {"yocto", "openwrt", "linux"} or any(x.startswith("poky") for x in tokens):
        return "linux"
    return "unknown"


def to_target(t: dict) -> Target:
    return Target(package.sorted_tag(str(t.get("tag") or "")), str(t.get("title") or t.get("tag")), tag_os(t),
                  tag_arch(t))


def all_targets(tags: list[dict]) -> list[Target]:
    seen: dict[str, Target] = {}
    for t in tags:
        if t.get("tag"):
            tg = to_target(t)
            seen.setdefault(tg.tag, tg)
    return list(seen.values())


def resolve(tags: list[dict], wanted: list[str]) -> list[Target]:
    """Targets named by shorthand, tag or title -> distinct DeviceOn targets (order kept)."""
    pool = all_targets(tags)
    out: list[Target] = []

    def add(tg: Target) -> None:
        if tg.tag not in {o.tag for o in out}:
            out.append(tg)

    for w in wanted:
        key = str(w or "").strip()
        low = key.lower()
        m = re.fullmatch(r"(windows|win|linux|ubuntu|debian)-(x64|x86|arm64)", low)
        if m:
            fam, arch = m.groups()
            if fam in ("windows", "win"):
                hits = [t for t in pool if t.os == "windows" and t.arch == arch]
                if not hits:
                    raise ToolError(f"DeviceOn has no Windows {arch} operating system tag. Available: "
                                    + ", ".join(t.label for t in pool if t.os == "windows") + ".")
                if len(hits) > 1:
                    raise ToolError(f"several Windows {arch} tags; name one: " + ", ".join(t.label for t in hits))
                add(hits[0])
            else:
                hits = [t for t in pool if t.os == "deb" and t.arch == arch
                        and (fam == "linux" or fam in t.tag or t.title.lower().startswith(fam))]
                if not hits:
                    raise ToolError(f"DeviceOn has no Debian/Ubuntu {arch} tag for '{key}'. Linux tags: "
                                    + ", ".join(t.label for t in pool if t.os in ("deb", "rpm", "linux")) + ".")
                for h in hits:
                    add(h)
            continue
        want_tag = package.sorted_tag(low)
        hit = next((t for t in pool if t.tag.lower() == want_tag or t.title.lower() == low), None)
        if hit is None:
            raise ToolError(f"operating system '{key}' not found. Use windows-x64 / windows-x86 / linux-x64 / "
                            "linux-arm64 or a tag: " + ", ".join(t.label for t in pool) + ".")
        add(hit)
    if not out:
        raise ToolError("no target operating system given.")
    return out


def from_platforms(tags: list[dict], platforms: list[str]) -> list[Target]:
    """The targets an existing app is published for (its platforms are tag titles, like the Portal's
    Add New Version preselection)."""
    pool = all_targets(tags)
    return [t for t in pool if any(p and p == t.title for p in platforms)] or \
        [t for t in pool if any(p and p in t.title for p in platforms)]
