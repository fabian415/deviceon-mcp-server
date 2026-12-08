"""Shared dependencies handed to every toolset's register() function."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import asyncio

from .client import DeviceOnClient
from .config import Settings
from .confirm_store import ConfirmStore


@dataclass
class Deps:
    settings: Settings
    client: DeviceOnClient
    confirm: ConfirmStore
    # Injected so tests can run without real waiting / wall-clock time.
    sleep: Callable[[float], Awaitable[None]] = field(default=asyncio.sleep)
    now_ms: Callable[[], int] = field(default=lambda: int(time.time() * 1000))
    # Executors for confirm_action, keyed by action name (see actions.py). Typed loosely to
    # avoid an import cycle; values are actions.ActionSpec.
    actions: dict[str, Any] = field(default_factory=dict)
    # terminal.TerminalClient (or a test double with the same async run()).
    terminal: Any = None
    # Linux OS logins for the remote terminal (os_login.py), kept in memory only.
    os_logins: Any = field(default_factory=lambda: _login_store())
    # The FastMCP app, so deep code can reach the current request (elicitation). None in tests.
    app: Any = None
    # Tests: async (device, rejected_user) -> LinuxLogin | None, replacing the elicitation form.
    os_login_prompt: Any = None
    # httpx.AsyncClient for the public internet (toolset 'ota_publish': winget index, installers, icons).
    # Created on first use; tests inject one with a mock transport.
    web: Any = None
    # Toolset 'security': NVD rate limiter and in-memory caches (tools/security/nvd.py SecurityState).
    security: Any = None


def _login_store():
    from .os_login import OsLoginStore
    return OsLoginStore()


# Optional progress callback: (progress, total, message)
ProgressFn = Callable[[float, float, str], Awaitable[None]]
