"""Runs the PowerShell part of the generated install.bat / uninstall.bat against a fake Uninstall registry root
(HKCU, removed afterwards) to check that the scripts pick the right Programs and Features entry.

The case this guards: Git's winget manifest has no ProductCode, and "Git", "GitHub Desktop" and "Git LFS" can all
be installed at once. The scripts must never uninstall (or count as installed) a program that merely shares a
name prefix. Windows only.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid

import pytest

from deviceon_mcp.tools.publish import scripts

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="needs Windows PowerShell and the registry")

if sys.platform == "win32":
    import winreg

POWERSHELL = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0",
                          "powershell.exe")
MANIFEST = {"PackageIdentifier": "Git.Git", "PackageName": "Git", "PackageVersion": "2.45.0",
            "Publisher": "The Git Development Community"}
INST = {"InstallerType": "inno", "InstallerUrl": "https://example.invalid/Git-2.45.0-64-bit.exe"}  # no ProductCode


class FakeArp:
    """A scratch Uninstall key under HKCU; entries uninstall themselves by deleting their own key."""

    def __init__(self) -> None:
        self.sub = rf"Software\DeviceOnMcpTest\{uuid.uuid4().hex}\Uninstall"
        winreg.CreateKey(winreg.HKEY_CURRENT_USER, self.sub)

    @property
    def ps_root(self) -> str:
        return "HKCU:\\" + self.sub

    def add(self, key: str, name: str, version: str = "1.0", publisher: str = "") -> None:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"{self.sub}\{key}") as k:
            winreg.SetValueEx(k, "DisplayName", 0, winreg.REG_SZ, name)
            winreg.SetValueEx(k, "DisplayVersion", 0, winreg.REG_SZ, version)
            if publisher:
                winreg.SetValueEx(k, "Publisher", 0, winreg.REG_SZ, publisher)
            remove = (f'"{POWERSHELL}" -NoProfile -NonInteractive -Command '
                      f"\"Remove-Item -LiteralPath 'HKCU:\\{self.sub}\\{key}' -Recurse -Force\"")
            winreg.SetValueEx(k, "QuietUninstallString", 0, winreg.REG_SZ, remove)

    def keys(self) -> set[str]:
        out = set()
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self.sub) as k:
            i = 0
            while True:
                try:
                    out.add(winreg.EnumKey(k, i))
                except OSError:
                    return out
                i += 1

    def remove_all(self) -> None:
        subprocess.run([POWERSHELL, "-NoProfile", "-NonInteractive", "-Command",
                        f"Remove-Item -LiteralPath 'HKCU:\\{self.sub.rsplit(chr(92), 2)[0]}' -Recurse -Force"],
                       check=False, capture_output=True)


@pytest.fixture
def arp():
    a = FakeArp()
    yield a
    a.remove_all()


@pytest.fixture
def run(tmp_path, arp):
    """run(script_name, step=None) -> (exit code, output), with ProgramData and TEMP pointed at tmp_path."""
    built = scripts.build_scripts(MANIFEST, INST, "Git-2.45.0-64-bit.exe", "Git")
    roots_line = next(ln for ln in built["install.bat"].splitlines() if ln.startswith("$UninstallRoots"))

    def _run(name: str, step: str | None = None) -> tuple[int, str]:
        text = built[name].replace(roots_line, f"$UninstallRoots = @('{arp.ps_root}')")
        ps = text.split(scripts.PS_MARKER, 1)[1]
        path = tmp_path / f"{name}.ps1"
        path.write_text(ps, encoding="utf-8")
        env = {**os.environ, "ProgramData": str(tmp_path), "TEMP": str(tmp_path), "TMP": str(tmp_path)}
        env.pop("DVO_STEP", None)
        if step:
            env["DVO_STEP"] = step
        cmd = ("$t=[IO.File]::ReadAllText($env:DVO_SCRIPT,[Text.Encoding]::UTF8); iex $t")
        env["DVO_SCRIPT"] = str(path)
        r = subprocess.run([POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                            "-Command", cmd], env=env, capture_output=True, text=True, timeout=120)
        return r.returncode, r.stdout + r.stderr

    return _run


def marker(tmp_path) -> str | None:
    p = tmp_path / "DeviceOn" / "apps" / "Git.arp"
    return p.read_text(encoding="utf-8") if p.exists() else None


def test_install_records_the_new_entry_not_a_prefix_match(run, arp, tmp_path):
    arp.add("GitHubDesktop", "GitHub Desktop", "3.3.0")
    arp.add("Git LFS_is1", "Git LFS version 3.4.0", "3.4.0")
    assert run("install.bat", "before")[0] == 0
    arp.add("Git_is1", "Git", "2.45.0", "The Git Development Community")       # what the installer adds
    rc, out = run("install.bat", "after")
    assert rc == 0, out
    assert "[Git_is1]" in out and "new entry" in out
    assert marker(tmp_path).endswith("\\Git_is1")


def test_install_not_fooled_by_github_desktop(run, arp, tmp_path):
    arp.add("GitHubDesktop", "GitHub Desktop", "3.3.0")
    assert run("install.bat", "before")[0] == 0
    rc, out = run("install.bat", "after")                                       # installer added nothing
    assert rc == 1, out
    assert marker(tmp_path) is None


def test_uninstall_removes_only_the_recorded_entry(run, arp, tmp_path):
    arp.add("GitHubDesktop", "GitHub Desktop", "3.3.0")
    run("install.bat", "before")
    arp.add("Git_is1", "Git", "2.45.0")
    assert run("install.bat", "after")[0] == 0
    rc, out = run("uninstall.bat")
    assert rc == 0, out
    assert arp.keys() == {"GitHubDesktop"}
    assert marker(tmp_path) is None                                             # record cleaned up
    rc, out = run("uninstall.bat")                                              # again: nothing to do
    assert rc == 0 and "not installed" in out and arp.keys() == {"GitHubDesktop"}


def test_uninstall_without_record_uses_the_exact_name(run, arp):
    # package built by an older deviceon-mcp: no record file on the device
    arp.add("GitHubDesktop", "GitHub Desktop", "3.3.0")
    arp.add("Git LFS_is1", "Git LFS version 3.4.0", "3.4.0")
    arp.add("Git_is1", "Git", "2.45.0")
    rc, out = run("uninstall.bat")
    assert rc == 0, out
    assert arp.keys() == {"GitHubDesktop", "Git LFS_is1"}


def test_uninstall_leaves_other_programs_when_git_is_absent(run, arp):
    arp.add("GitHubDesktop", "GitHub Desktop", "3.3.0")
    arp.add("GitKraken", "GitKraken", "9.0")
    rc, out = run("uninstall.bat")
    assert rc == 0 and "not installed" in out, out
    assert arp.keys() == {"GitHubDesktop", "GitKraken"}


def test_uninstall_refuses_to_guess(run, arp):
    arp.add("Git_is1", "Git", "2.45.0")
    arp.add("GitOld_is1", "Git version 2.30.0", "2.30.0")                       # same normalised name
    rc, out = run("uninstall.bat")
    assert rc == 5 and "refusing to guess" in out, out
    assert arp.keys() == {"Git_is1", "GitOld_is1"}


def test_publisher_breaks_a_name_tie(run, arp):
    arp.add("Git_is1", "Git", "2.45.0", "The Git Development Community")
    arp.add("OtherGit", "Git", "1.0", "Someone Else")
    rc, out = run("uninstall.bat")
    assert rc == 0, out
    assert arp.keys() == {"OtherGit"}
