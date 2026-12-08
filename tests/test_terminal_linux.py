"""terminal.TerminalClient against a local websocket that behaves like a Linux agent's terminal.

The fake follows what was captured from nvthorair075a1 (Ubuntu 24.04, 2026-12): the session starts at
"<host> login:", keys arrive hex-encoded, the user name is echoed, the password is not, a wrong password
gives "Login incorrect" and a new login prompt, and bash echoes the typed command line (wrapped at the
terminal width) before its output.
"""

from __future__ import annotations

import asyncio
import json
import re

import pytest
import websockets

from deviceon_mcp.terminal import LinuxLogin, LoginRequired, TerminalClient, hex_keys, linux_output

from conftest import make_settings

HOST = "nvthorair075a1"
MOTD = ("Welcome to Ubuntu 24.04.3 LTS (GNU/Linux 6.8.12-tegra aarch64)\r\n\r\n"
        " * Documentation:  https://help.ubuntu.com\r\n\r\n665 updates can be applied immediately.\r\n\r\n")


class FakeLinuxAgent:
    def __init__(self, login: tuple[str, str] | None = ("ubuntu", "ubuntu"), width: int = 100):
        self.login = login            # None: the terminal opens a shell directly
        self.width = width
        self.messages: list[dict] = []
        self.ran: list[str] = []
        self.closed_by_client = False

    def prompt(self) -> str:
        return f"\x1b[01;32m{(self.login or ('root',))[0]}@{HOST}\x1b[00m:~$ "

    async def handler(self, ws):
        state, keys, user = None, "", ""

        async def out(text: str) -> None:            # arrive in small pieces, like the real agent
            for i in range(0, len(text), 40):
                await ws.send(json.dumps({"content": {"terminalTiInfo": {"terminalContent": text[i:i + 40]}}}))

        async for raw in ws:
            msg = json.loads(raw)
            self.messages.append(msg)
            if msg.get("reqId") == 2:
                self.closed_by_client = True
                return
            if state is None:
                assert msg["cmdstr"] == "", "the session must be opened with an empty cmdstr"
                state = "login" if self.login else "shell"
                await out(f"{HOST} login: " if self.login else self.prompt())
                continue
            keys += bytes.fromhex(msg["cmdstr"]).decode("utf-8")
            while "\r" in keys:
                line, keys = keys.split("\r", 1)
                if state == "login":
                    user = line
                    await out(line + "\r\nPassword: ")
                    state = "password"
                elif state == "password":
                    if (user, line) == self.login:
                        await out("\r\n" + MOTD)
                        await out(self.prompt())
                        state = "shell"
                    else:
                        await asyncio.sleep(0.05)
                        await out(f"\r\n\r\nLogin incorrect\r\n{HOST} login: ")
                        state = "login"
                else:
                    echoed = "\r\n".join(line[i:i + self.width] for i in range(0, len(line), self.width))
                    await out(echoed + "\r\n")
                    self.ran.append(line)
                    await out(self.run(line) + self.prompt())

    @staticmethod
    def run(line: str) -> str:
        out = []
        for part in (p.strip() for p in line.split(";")):
            m = re.fullmatch(r"printf '%s%s\\n' (\S+) (\S+)", part)
            if m:
                out.append(m.group(1) + m.group(2))
            elif part == "id":
                out.append("uid=1000(ubuntu) gid=1000(ubuntu) groups=1000(ubuntu),27(sudo)")
            elif part.startswith("echo "):
                out.append(part[5:])
            elif part == "sleep 5":
                return ""                              # never finishes within the test's timeout
            elif part:
                out.append(f"{part.split()[0]}: command not found")
        return "".join(o + "\r\n" for o in out)


@pytest.fixture
async def agent_server():
    servers = []

    async def start(agent: FakeLinuxAgent) -> TerminalClient:
        server = await websockets.serve(agent.handler, "127.0.0.1", 0)
        servers.append(server)
        port = server.sockets[0].getsockname()[1]
        return TerminalClient(make_settings(base_url=f"http://127.0.0.1:{port}/rmm"))

    yield start
    for s in servers:
        s.close()
        await s.wait_closed()


AID = "00000001-0000-0000-0000-000E8EDD7067"
UBUNTU = LinuxLogin("ubuntu", "ubuntu")


def test_hex_keys_matches_webshell():
    assert hex_keys("ls\r") == "6C730D"
    assert hex_keys("ubuntu\r") == "7562756E74750D"


def test_linux_output_takes_text_between_markers():
    text = ("printf '%s%s\\n' __B _1__; id ; printf ...\r\n__B_1__\r\nuid=0(root)\r\n\x1b[01;31mred\x1b[0m\r\n"
            "__E_1__\r\nroot@x:~# ")
    assert linux_output(text, "__B_1__", "__E_1__") == ("uid=0(root)\nred", True)
    assert linux_output("__B_1__\r\npartial", "__B_1__", "__E_1__") == ("partial", False)
    assert linux_output("login: ", "__B_1__", "__E_1__") == ("", False)


async def test_login_then_command_output(agent_server):
    agent = FakeLinuxAgent()
    tc = await agent_server(agent)
    r = await tc.run(AID, "id", 10, windows=False, login=UBUNTU)
    assert r.completed and r.output == "uid=1000(ubuntu) gid=1000(ubuntu) groups=1000(ubuntu),27(sudo)"
    assert len(agent.ran) == 1 and agent.closed_by_client
    # everything after the opening request is hex: no plain text (and no password) on the wire
    typed = [m["cmdstr"] for m in agent.messages if m.get("reqId") == 1][1:]
    assert all(re.fullmatch(r"[0-9A-F]+", c) for c in typed)
    assert hex_keys("ubuntu\r") in typed


async def test_marker_in_wrapped_echo_is_not_taken_for_the_end(agent_server):
    """A long command is echoed over several lines; the end marker must only match the printf output."""
    agent = FakeLinuxAgent(width=37)
    tc = await agent_server(agent)
    r = await tc.run(AID, "echo " + "x" * 150, 10, windows=False, login=UBUNTU)
    assert r.completed and r.output == "x" * 150


async def test_long_command_is_sent_in_chunks(agent_server):
    agent = FakeLinuxAgent()
    tc = await agent_server(agent)
    payload = "y" * 5_000
    r = await tc.run(AID, f"echo {payload}", 10, windows=False, login=UBUNTU)
    assert r.completed and r.output == payload
    assert max(len(m.get("cmdstr", "")) for m in agent.messages) <= 4_000


async def test_shell_without_login(agent_server):
    agent = FakeLinuxAgent(login=None)
    tc = await agent_server(agent)
    r = await tc.run(AID, "id", 10, windows=False)
    assert r.completed and r.output.startswith("uid=1000")
    assert await tc.needs_login(AID) is False


async def test_login_required_and_rejected(agent_server):
    agent = FakeLinuxAgent()
    tc = await agent_server(agent)
    with pytest.raises(LoginRequired) as no_login:
        await tc.run(AID, "id", 10, windows=False)
    assert not no_login.value.rejected and agent.ran == []
    with pytest.raises(LoginRequired) as bad:
        await tc.run(AID, "id", 10, windows=False, login=LinuxLogin("ubuntu", "wrong"))
    assert bad.value.rejected and agent.ran == []
    assert "wrong" not in str(bad.value)
    assert await tc.needs_login(AID) is True


async def test_timeout_is_reported_not_completed(agent_server):
    agent = FakeLinuxAgent()
    tc = await agent_server(agent)
    r = await tc.run(AID, "echo started ; sleep 5", 1, windows=False, login=UBUNTU)
    assert not r.completed and agent.closed_by_client
