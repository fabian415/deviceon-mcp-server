"""Check how the Linux agent's remote terminal takes input, before changing terminal.py.

terminal.py puts the command into the first terminal request. That works on Windows (the agent
starts cmd.exe and runs it) but a Linux agent starts /bin/login, so the command is used as the user
name and the session stops at "login:". The portal's WebShell.js works differently:

    1. {"reqId":1, "cmdstr":""}               open the session
    2. {"reqId":1, "cmdstr":"<keys>"}         every key press, hex-encoded UTF-8 (ShellInABox style,
                                              e.g. "ls\\r" -> "6C730D")

This script replays that flow step by step and prints everything the device sends back, so we can
see which encoding the Linux agent accepts and what the prompts look like:

    open session -> wait "login:" -> send user -> wait "Password:" -> send password
                 -> wait shell prompt -> send "id; uname -a; echo <marker>" -> wait marker

Run it once with --encoding hex (the portal's way); if that gets no reaction, try --encoding raw.
Use --open-only to only open the session and dump what comes back.

Needs the same environment variables as the MCP server (DEVICEON_BASE_URL plus DEVICEON_TOKEN or
DEVICEON_USERNAME/DEVICEON_PASSWORD). The device account's password comes from
DEVICE_LINUX_PASSWORD, or is asked for on the terminal; it is never printed.

    python scripts/probe_linux_terminal.py --agent 00000001-0000-0000-0000-xxxxxxxxxxxx --user root

Options: --agent ID              agent id of the device (as used in the terminal websocket URL)
         --user NAME             Linux account to log in with
         --encoding hex|raw      how keys are sent (default hex)
         --command TEXT          command to run after login (default "id; uname -a")
         --step-timeout SEC      max wait for each prompt (default 30)
         --open-only             open the session, dump output for --step-timeout seconds, stop
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import re
import sys
import time
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

import websockets  # noqa: E402

from deviceon_mcp.config import Settings  # noqa: E402
from deviceon_mcp.terminal import TerminalClient  # noqa: E402

LOGIN_RE = re.compile(r"login:\s*$", re.I | re.M)
PASSWORD_RE = re.compile(r"password:\s*$", re.I | re.M)
PROMPT_RE = re.compile(r"[$#]\s*$", re.M)
FAILED_RE = re.compile(r"login incorrect|authentication failure", re.I)


class ProbeClosed(Exception):
    pass


def hex_keys(text: str) -> str:
    """Same encoding as ShellInABox.keysPressed() in WebShell.js: UTF-8 bytes as upper-case hex."""
    return text.encode("utf-8").hex().upper()


class Probe:
    def __init__(self, ws, encoding: str, t0: float):
        self.ws = ws
        self.encoding = encoding
        self.t0 = t0
        self.buf = ""      # output since the last send

    def log(self, tag: str, text: str) -> None:
        print(f"[{time.monotonic() - self.t0:6.1f}s] {tag} {text}", flush=True)

    async def send(self, cmdstr: str, shown: str) -> None:
        self.buf = ""
        self.log(">>", shown)
        await self.ws.send(json.dumps({"reqId": 1, "cmdstr": cmdstr, "tmnWidth": 100, "tmnHeight": 100}))

    async def send_keys(self, text: str, shown: str | None = None) -> None:
        payload = hex_keys(text) if self.encoding == "hex" else text
        await self.send(payload, f"{shown if shown is not None else text!r} ({self.encoding}: {len(payload)} chars)")

    async def wait_for(self, *patterns: re.Pattern[str], timeout: float) -> re.Pattern[str] | None:
        """Read until one of the patterns matches the output since the last send; None on timeout."""
        deadline = time.monotonic() + timeout
        while True:
            for p in patterns:
                if p.search(self.buf.replace("\r\n", "\n")):
                    return p
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            try:
                raw = await asyncio.wait_for(self.ws.recv(), timeout=left)
            except asyncio.TimeoutError:
                return None
            except websockets.ConnectionClosed as ex:
                hint = ""
                if not self.buf and time.monotonic() - self.t0 < 5:
                    hint = (" - closed right after opening with no output: Terminal.java @OnOpen rejected it"
                            " (bad credentials, or this account has no permission on the device)")
                raise ProbeClosed(f"server closed the connection ({ex.rcvd.code if ex.rcvd else '?'}){hint}") from ex
            try:
                msg = json.loads(raw)
            except ValueError:
                self.log("<<", f"(non-JSON) {raw!r}")
                continue
            content = ((msg.get("content") or {}).get("terminalTiInfo") or {}).get("terminalContent")
            if content:
                self.buf += content
                self.log("<<", repr(content))
            else:
                self.log("<<", f"(no terminalContent) {json.dumps(msg, ensure_ascii=False)[:300]}")


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--agent", required=True)
    ap.add_argument("--user")
    ap.add_argument("--encoding", choices=("hex", "raw"), default="hex")
    ap.add_argument("--command", default="id; uname -a")
    ap.add_argument("--step-timeout", type=float, default=30)
    ap.add_argument("--open-only", action="store_true")
    args = ap.parse_args()
    if not args.open_only and not args.user:
        ap.error("--user is required unless --open-only")

    password = ""
    if not args.open_only:
        password = os.environ.get("DEVICE_LINUX_PASSWORD") or getpass.getpass(f"Password for {args.user}: ")

    settings = Settings.from_env()
    tc = TerminalClient(settings)
    url, headers = tc._url_and_headers(args.agent)
    print(f"connecting to {url.split('/terminal/')[0]}/terminal/<auth>/{args.agent}/...", flush=True)

    t0 = time.monotonic()
    result = "unknown"
    async with websockets.connect(url, ssl=tc._ssl(), additional_headers=headers, open_timeout=20,
                                  max_size=16 * 1024 * 1024) as ws:
        p = Probe(ws, args.encoding, t0)
        try:
            await p.send("", "open session (empty cmdstr)")
            if args.open_only:
                await p.wait_for(re.compile(r"(?!)"), timeout=args.step_timeout)
                result = "open-only done"
                return 0

            if not await p.wait_for(LOGIN_RE, PROMPT_RE, timeout=args.step_timeout):
                result = "FAIL: no login: or shell prompt after opening the session"
                return 1
            if LOGIN_RE.search(p.buf):
                await p.send_keys(args.user + "\r")
                hit = await p.wait_for(PASSWORD_RE, PROMPT_RE, LOGIN_RE, timeout=args.step_timeout)
                if hit is None:
                    result = f"FAIL: no reaction to the user name ({args.encoding}); try the other --encoding"
                    return 1
                if hit is LOGIN_RE:
                    result = "FAIL: got login: again; the user name did not arrive as typed"
                    return 1
                if hit is PASSWORD_RE:
                    await p.send_keys(password + "\r", shown="<password>\\r")
                    hit = await p.wait_for(PROMPT_RE, FAILED_RE, LOGIN_RE, timeout=args.step_timeout)
                    if hit is not PROMPT_RE:
                        result = "FAIL: login rejected or no shell prompt after the password"
                        return 1
            else:
                p.log("--", "shell prompt right away, no login needed")

            marker = f"__DOMCP_END_{uuid.uuid4().hex[:10]}__"
            await p.send_keys(f"{args.command} ; echo {marker}\r")
            done = re.compile(rf"(?<!echo ){re.escape(marker)}\s*$", re.M)
            if not await p.wait_for(done, timeout=args.step_timeout):
                result = "FAIL: command sent but the end marker never came back"
                return 1
            result = f"OK: logged in and ran the command with --encoding {args.encoding}"
            return 0
        except ProbeClosed as ex:
            result = f"FAIL: {ex}"
            return 1
        finally:
            try:
                await ws.send(json.dumps({"reqId": 2}))   # close the agent-side terminal
            except websockets.ConnectionClosed:
                pass
            print(f"\nresult: {result}", flush=True)


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        sys.exit(130)
