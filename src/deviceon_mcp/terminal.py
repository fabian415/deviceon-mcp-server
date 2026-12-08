"""Client for DeviceOn's remote terminal websocket (Terminal.java, 'terminal' agent plugin).

Verified on a Windows 10 agent (2026-11): the agent runs ONE persistent cmd.exe as
NT AUTHORITY\\SYSTEM in session 0 per terminal session, echoes each command, and streams
the output back in chunks followed by a "C:\\...>" prompt. There is no end-of-output
marker, so every command is suffixed with "& echo <sentinel>" and we read until the
sentinel line arrives.

URL (from the portal's WebShell.js, NOT the apidoc): <ws|wss>://<host>/terminal/<auth>/<agentId>/<uuid>
with no /rmm context path. <auth> is the HTTP Basic value base64(user:password), or "-1"
with an EIRMMToken cookie when using a token.

Linux agents work differently (verified on nvthorair075a1, Ubuntu 24.04, 2026-12): the terminal runs
/bin/login on a PTY, so a fresh session shows "<host> login:" and a command in the first request is
taken as the user name. The portal (WebShell.js, ShellInABox) opens the session with an empty cmdstr
and then sends every key press as hex-encoded UTF-8 ("ls\\r" -> "6C730D"). _run_linux does the same:
open, log in when asked (needs a LinuxLogin, else LoginRequired), wait for the shell prompt, then type
the command wrapped in begin/end markers.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import ssl
import time
import uuid
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

import websockets

from .config import Settings

SENTINEL = "__DOMCP_END_"


@dataclass
class TerminalResult:
    output: str
    completed: bool        # False when the sentinel never arrived (timeout)
    duration_sec: float


class TerminalError(Exception):
    pass


@dataclass(frozen=True)
class LinuxLogin:
    user: str
    password: str

    def __repr__(self) -> str:          # never print the password
        return f"LinuxLogin(user={self.user!r}, password=***)"


class LoginRequired(TerminalError):
    """The Linux terminal asks for a login and none was given (rejected=False), or it was refused."""

    def __init__(self, message: str, rejected: bool = False):
        super().__init__(message)
        self.rejected = rejected


# Linux terminal: prompts are checked at the very end of what arrived so far (ANSI codes removed).
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][0-9A-Za-z]")
_LOGIN_PROMPT = re.compile(r"login:\s*\Z", re.I)
_PASSWORD_PROMPT = re.compile(r"password:\s*\Z", re.I)
_SHELL_PROMPT = re.compile(r"[$#]\s?\Z")
_LOGIN_REJECTED = re.compile(r"login incorrect|authentication failure|permission denied", re.I)
LOGIN_STEP_SEC = 20          # max wait for each login prompt (not counted in the command timeout)
KEY_CHUNK_BYTES = 2_000      # keys per websocket message: 4,000 hex chars, well under the ~8 KB limit


def hex_keys(text: str) -> str:
    """Key presses the way the portal's ShellInABox sends them: UTF-8 bytes as upper-case hex."""
    return text.encode("utf-8").hex().upper()


def _printf_marker(marker: str) -> str:
    """printf joins two halves, so the marker never appears in the echoed (possibly wrapped) command line."""
    half = len(marker) // 2
    return f"printf '%s%s\\n' {marker[:half]} {marker[half:]}"


def _plain(text: str) -> str:
    return _ANSI.sub("", text.replace("\r\n", "\n")).replace("\r", "")


_CLIXML = re.compile(r"#< CLIXML\s*|<Objs Version=.*?</Objs>", flags=re.S)


def marker_regex(marker: str) -> re.Pattern[str]:
    """The sentinel at the end of a line, but not the echoed '... & echo <marker>' command line.

    It is not always at the start of a line: PowerShell may print progress CLIXML without a
    trailing newline right before it.
    """
    return re.compile(rf"(?<!echo ){re.escape(marker)}\s*$", flags=re.M)


def clean_output(raw: str, cmdline: str, marker: str) -> str:
    """Drop the banner, the echoed command line, the sentinel, the trailing prompt and CLIXML noise."""
    text = raw.replace("\r\n", "\n")
    echo_at = text.find(f"echo {marker}")
    if echo_at >= 0:
        nl = text.find("\n", echo_at)
        text = text[nl + 1:] if nl >= 0 else ""
    else:
        first = cmdline[:40]
        idx = text.find(first)
        if idx >= 0:
            nl = text.find("\n", idx)
            text = text[nl + 1:] if nl >= 0 else ""
    m = marker_regex(marker).search(text)
    if m:
        text = text[: m.start()]
    return _CLIXML.sub("", text).strip("\n").rstrip()


class TerminalClient:
    def __init__(self, settings: Settings):
        self._settings = settings

    def _url_and_headers(self, agent_id: str) -> tuple[str, dict[str, str]]:
        s = self._settings
        parts = urlsplit(s.base_url)
        scheme = "wss" if parts.scheme == "https" else "ws"
        headers: dict[str, str] = {}
        if s.token:
            auth = "-1"
            headers["Cookie"] = f"EIRMMToken={s.token}"
        else:
            auth = quote(base64.b64encode(f"{s.username}:{s.password}".encode()).decode(), safe="")
        return f"{scheme}://{parts.netloc}/terminal/{auth}/{agent_id}/{uuid.uuid4()}", headers

    def _ssl(self) -> ssl.SSLContext | None:
        if not self._settings.base_url.startswith("https"):
            return None
        ctx = ssl.create_default_context()
        if not self._settings.verify_tls:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        return ctx

    async def run(self, agent_id: str, cmdline: str, timeout_sec: float = 60, windows: bool = True,
                  login: LinuxLogin | None = None) -> TerminalResult:
        """Run one command line in a fresh terminal session and return its output.

        Linux (windows=False): when the session asks for a login, `login` is used; without one, or when
        it is refused, LoginRequired is raised. A session that opens straight into a shell needs none.
        """
        if not windows:
            return await self._run_linux(agent_id, cmdline, timeout_sec, login)
        marker = f"{SENTINEL}{uuid.uuid4().hex[:10]}__"
        sep = " & " if windows else " ; "
        full = f"{cmdline}{sep}echo {marker}"
        url, headers = self._url_and_headers(agent_id)
        started = time.monotonic()
        chunks: list[str] = []
        try:
            async with websockets.connect(url, ssl=self._ssl(), additional_headers=headers, open_timeout=20,
                                          max_size=16 * 1024 * 1024) as ws:
                await ws.send(json.dumps({"reqId": 1, "cmdstr": full, "tmnWidth": 100, "tmnHeight": 100}))
                deadline = started + timeout_sec
                done = marker_regex(marker)
                try:
                    while True:
                        left = deadline - time.monotonic()
                        if left <= 0:
                            break
                        msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=left))
                        content = ((msg.get("content") or {}).get("terminalTiInfo") or {}).get("terminalContent")
                        if content:
                            chunks.append(content)
                            if done.search("".join(chunks).replace("\r\n", "\n")):
                                break
                except asyncio.TimeoutError:
                    pass
                finally:
                    try:
                        await ws.send(json.dumps({"reqId": 2}))  # stop the agent-side shell
                    except websockets.ConnectionClosed:
                        pass
        except (OSError, websockets.InvalidHandshake, websockets.ConnectionClosed) as ex:
            raise TerminalError(f"terminal connection failed: {ex}") from ex
        raw = "".join(chunks)
        completed = bool(marker_regex(marker).search(raw.replace("\r\n", "\n")))
        return TerminalResult(clean_output(raw, full, marker), completed, round(time.monotonic() - started, 1))

    async def needs_login(self, agent_id: str) -> bool:
        """Open a Linux terminal session, look at its first prompt and close it again (nothing is typed)."""
        url, headers = self._url_and_headers(agent_id)
        try:
            async with websockets.connect(url, ssl=self._ssl(), additional_headers=headers, open_timeout=20) as ws:
                session = _LinuxSession(ws)
                try:
                    await session.open()
                    hit = await session.wait_for(_LOGIN_PROMPT, _SHELL_PROMPT, timeout=LOGIN_STEP_SEC)
                finally:
                    await session.close()
        except (OSError, websockets.InvalidHandshake, websockets.ConnectionClosed) as ex:
            raise TerminalError(f"terminal connection failed: {ex}") from ex
        if hit is None:
            raise TerminalError(f"the Linux terminal showed neither a login nor a shell prompt: {session.tail()!r}")
        return hit is _LOGIN_PROMPT

    async def _run_linux(self, agent_id: str, cmdline: str, timeout_sec: float,
                         login: LinuxLogin | None) -> TerminalResult:
        tag = uuid.uuid4().hex[:10]
        begin, end = f"__DOMCP_BEG_{tag}__", f"{SENTINEL}{tag}__"
        url, headers = self._url_and_headers(agent_id)
        started = time.monotonic()
        try:
            async with websockets.connect(url, ssl=self._ssl(), additional_headers=headers, open_timeout=20,
                                          max_size=16 * 1024 * 1024) as ws:
                session = _LinuxSession(ws)
                try:
                    await session.open()
                    await session.log_in(login)
                    await session.type(f"{_printf_marker(begin)}; {cmdline} ; {_printf_marker(end)}\r")
                    done = re.compile(rf"^{re.escape(end)}$", re.M)
                    await session.wait_for(done, timeout=timeout_sec)
                finally:
                    await session.close()
        except (OSError, websockets.InvalidHandshake, websockets.ConnectionClosed) as ex:
            raise TerminalError(f"terminal connection failed: {ex}") from ex
        output, completed = linux_output(session.text(), begin, end)
        return TerminalResult(output, completed, round(time.monotonic() - started, 1))


def linux_output(text: str, begin: str, end: str) -> tuple[str, bool]:
    """What the command printed between the begin and end marker lines; (output, end marker seen)."""
    text = _plain(text)
    b = re.search(rf"^{re.escape(begin)}$\n?", text, flags=re.M)
    if b:
        text = text[b.end():]
    e = re.search(rf"^{re.escape(end)}$", text, flags=re.M)
    if e:
        return text[: e.start()].rstrip("\n").rstrip(), True
    return (text if b else "").rstrip(), False


class _LinuxSession:
    """One Linux terminal session: everything that arrives is collected; prompts are matched on it."""

    def __init__(self, ws):
        self._ws = ws
        self._chunks: list[str] = []
        self._mark = 0            # wait_for only looks at what arrived after the last thing we typed

    def text(self) -> str:
        return "".join(self._chunks)

    def tail(self, n: int = 200) -> str:
        return _plain(self.text())[-n:]

    async def _send(self, cmdstr: str) -> None:
        await self._ws.send(json.dumps({"reqId": 1, "cmdstr": cmdstr, "tmnWidth": 100, "tmnHeight": 100}))

    async def open(self) -> None:
        await self._send("")      # as WebShell.js does: start the terminal, no keys yet

    async def type(self, text: str) -> None:
        self._mark = len(self.text())
        data = text.encode("utf-8")
        for i in range(0, len(data), KEY_CHUNK_BYTES):
            await self._send(data[i:i + KEY_CHUNK_BYTES].hex().upper())

    async def close(self) -> None:
        try:
            await self._ws.send(json.dumps({"reqId": 2}))   # stop the agent-side terminal
        except websockets.ConnectionClosed:
            pass

    async def wait_for(self, *patterns: re.Pattern[str], timeout: float):
        """Read until one pattern matches the output since the last typed text; returns it, None on timeout.

        The prompt patterns are anchored at the end (\\Z), so they only match while the device waits for input.
        """
        deadline = time.monotonic() + timeout
        while True:
            since = _plain(self.text()[self._mark:])
            for p in patterns:
                if p.search(since):
                    return p
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            try:
                msg = json.loads(await asyncio.wait_for(self._ws.recv(), timeout=left))
            except asyncio.TimeoutError:
                return None
            except ValueError:
                continue
            content = ((msg.get("content") or {}).get("terminalTiInfo") or {}).get("terminalContent")
            if content:
                self._chunks.append(content)

    async def log_in(self, login: LinuxLogin | None) -> None:
        hit = await self.wait_for(_LOGIN_PROMPT, _SHELL_PROMPT, timeout=LOGIN_STEP_SEC)
        if hit is _SHELL_PROMPT:
            return                                   # agent opens a shell directly: no login needed
        if hit is None:
            raise TerminalError(f"the Linux terminal showed neither a login nor a shell prompt: {self.tail()!r}")
        if login is None:
            raise LoginRequired("the device's Linux terminal asks for an OS login")
        await self.type(login.user + "\r")
        hit = await self.wait_for(_PASSWORD_PROMPT, _SHELL_PROMPT, _LOGIN_PROMPT, timeout=LOGIN_STEP_SEC)
        if hit is _PASSWORD_PROMPT:
            await self.type(login.password + "\r")
            hit = await self.wait_for(_SHELL_PROMPT, _LOGIN_PROMPT, timeout=LOGIN_STEP_SEC)
        if hit is _SHELL_PROMPT:
            return
        since = _plain(self.text()[self._mark:])
        if hit is _LOGIN_PROMPT or _LOGIN_REJECTED.search(since):
            raise LoginRequired(f"the device refused the OS login for user {login.user!r}", rejected=True)
        raise TerminalError(f"no shell prompt after logging in: {self.tail()!r}")
