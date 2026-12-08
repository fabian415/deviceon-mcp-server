"""Configuration loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    return int(raw) if raw else default


@dataclass(frozen=True)
class Settings:
    # Portal REST root, including the JAX-RS application path, e.g. https://deviceon.example.com/rmm
    base_url: str
    # Basic auth: DeviceOn account e-mail + plaintext password (see RMMLib AuthUtil.processLogin)
    username: str | None = None
    password: str | None = None
    # Or a pre-issued JWT, sent as "Authorization: Bearer <token>"
    token: str | None = None
    verify_tls: bool = True
    timeout_sec: int = 30
    # Which toolsets to expose, e.g. "common,diagnose"
    toolsets: tuple[str, ...] = ("common", "diagnose")
    # Kill confirmation token lifetime
    confirm_ttl_sec: int = 300
    # Optional fixed temperature source; otherwise auto-discovered from hardware-monitor plugins
    temp_plugin: str | None = None
    temp_sensor: str | None = None
    # Process names (case-insensitive) that may never be killed through this server
    protected_processes: frozenset[str] = field(default_factory=frozenset)
    # Second switch for toolset 'remote' (AI-written scripts run on devices). Off by default.
    allow_remote_command: bool = False
    # YOLO mode: action names (e.g. "run_command", "kill_process") or "all" whose request_* tool
    # executes immediately instead of returning a confirm token. Empty = always ask (default).
    auto_confirm: frozenset[str] = field(default_factory=frozenset)
    # Toolset 'ota_publish': where downloaded installers, the winget index and built packages are kept
    publish_cache_dir: str = ""
    # Max wait for uploading a package to the Portal (the upload itself and the server-side processing)
    upload_timeout_sec: int = 600
    # Largest installer the publish tools download (MB)
    publish_max_download_mb: int = 2048
    # Language the AI writes App Store texts in (description, changelog), e.g. zh-TW, en-US
    publish_language: str = "zh-TW"
    # Max time of a trial install (install + uninstall on one test device); keep it under the MCP tool timeout
    trial_timeout_sec: int = 600
    # Toolset 'security': NVD API key (optional; without it NVD allows 5 requests per 30 s, with it 50)
    nvd_api_key: str | None = None
    # Toolset 'security': optional JSON file with extra winget id -> CPE mappings (see tools/security/cpe_map.py)
    cpe_map_file: str | None = None

    @staticmethod
    def from_env() -> "Settings":
        base_url = os.environ.get("DEVICEON_BASE_URL", "").rstrip("/")
        if not base_url:
            raise RuntimeError("DEVICEON_BASE_URL is required, e.g. https://deviceon.example.com/rmm")
        username = os.environ.get("DEVICEON_USERNAME") or None
        password = os.environ.get("DEVICEON_PASSWORD") or None
        token = os.environ.get("DEVICEON_TOKEN") or None
        if not token and not (username and password):
            raise RuntimeError("Set DEVICEON_TOKEN, or both DEVICEON_USERNAME and DEVICEON_PASSWORD")

        toolsets = tuple(
            t.strip() for t in os.environ.get("DEVICEON_TOOLSETS", "common,diagnose").split(",") if t.strip()
        )
        extra_protected = {
            p.strip().lower() for p in os.environ.get("DEVICEON_PROTECTED_PROCESSES", "").split(",") if p.strip()
        }
        return Settings(
            base_url=base_url,
            username=username,
            password=password,
            token=token,
            verify_tls=_bool("DEVICEON_VERIFY_TLS", True),
            timeout_sec=_int("DEVICEON_TIMEOUT_SEC", 30),
            toolsets=toolsets,
            confirm_ttl_sec=_int("DEVICEON_CONFIRM_TTL_SEC", 300),
            temp_plugin=os.environ.get("DEVICEON_TEMP_PLUGIN") or None,
            temp_sensor=os.environ.get("DEVICEON_TEMP_SENSOR") or None,
            protected_processes=frozenset(DEFAULT_PROTECTED_PROCESSES | extra_protected),
            allow_remote_command=_bool("DEVICEON_ALLOW_REMOTE_COMMAND", False),
            auto_confirm=frozenset(
                a.strip().lower() for a in os.environ.get("DEVICEON_AUTO_CONFIRM", "").split(",") if a.strip()
            ),
            publish_cache_dir=os.environ.get("DEVICEON_PUBLISH_CACHE_DIR") or default_cache_dir(),
            upload_timeout_sec=_int("DEVICEON_UPLOAD_TIMEOUT_SEC", 600),
            publish_max_download_mb=_int("DEVICEON_PUBLISH_MAX_DOWNLOAD_MB", 2048),
            publish_language=os.environ.get("DEVICEON_PUBLISH_LANGUAGE") or "zh-TW",
            trial_timeout_sec=_int("DEVICEON_TRIAL_TIMEOUT_SEC", 600),
            nvd_api_key=os.environ.get("NVD_API_KEY") or None,
            cpe_map_file=os.environ.get("DEVICEON_CPE_MAP") or None,
        )


def default_cache_dir() -> str:
    """%LOCALAPPDATA%/deviceon-mcp on Windows, ~/.cache/deviceon-mcp elsewhere."""
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(base, "deviceon-mcp")


# OS-critical processes and the DeviceOn agent itself. Killing any of these would
# crash the device or cut it off from DeviceOn, so the server refuses outright.
DEFAULT_PROTECTED_PROCESSES = frozenset(
    {
        # DeviceOn / WISE agent
        "cagent.exe", "cagent", "saagent", "wiseagent", "wiseagent.exe",
        # Windows
        "system", "system idle process", "idle", "smss.exe", "csrss.exe", "wininit.exe",
        "winlogon.exe", "services.exe", "lsass.exe", "svchost.exe", "explorer.exe",
        "dwm.exe", "registry", "memory compression",
        # Linux
        "systemd", "init", "kthreadd", "sshd", "dbus-daemon", "systemd-journald",
        "systemd-logind", "networkmanager",
    }
)

PROTECTED_PIDS = frozenset({0, 1, 2, 4})
