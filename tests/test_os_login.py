"""OS login for Linux terminals: memory cache, elicitation form, and the ask-in-chat fallback."""

from __future__ import annotations

import logging
from dataclasses import replace

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from deviceon_mcp import actions, os_login
from deviceon_mcp.os_login import OsLoginNeeded, OsLoginStore, linux_terminal
from deviceon_mcp.terminal import LinuxLogin
from deviceon_mcp.tools import remote
from deviceon_mcp.tools.ota import status
from deviceon_mcp.tools.remote import command

from fake_deviceon import AGENT_ID, DID

OEM = "__DOMCP_OEMINFO__\n[AIM_Linux_Release]\nOS_Distro: UBUNTU24.04-JP7.2\nOfficialbuild_Image_Version: V0.2.0\n"


@pytest.fixture
def linux(deps, fake):
    fake.ostype = "Ubuntu 24.04.3 LTS"
    deps.terminal.linux_login = ("ubuntu", "pw")
    deps.terminal.system_output = OEM
    return deps


class Prompt:
    """Stands in for the elicitation form: answers in order; None = the user declines."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.asked: list[tuple[str, str | None]] = []

    async def __call__(self, device, rejected_user):
        self.asked.append((device, rejected_user))
        return self.answers.pop(0)


def test_store_expires_and_hides_password():
    t = [0.0]
    store = OsLoginStore(ttl_sec=60, now=lambda: t[0])
    store.put(AGENT_ID, LinuxLogin("ubuntu", "pw"))
    assert store.get(AGENT_ID).user == "ubuntu"
    t[0] = 61
    assert store.get(AGENT_ID) is None
    assert "pw" not in repr(LinuxLogin("ubuntu", "pw"))


async def test_form_is_asked_once_then_cached(linux):
    linux.os_login_prompt = Prompt(LinuxLogin("ubuntu", "pw"))
    r = await status.get_ota_status(linux, DID)
    assert r["device"]["os_image"]["version"] == "UBUNTU24.04-JP7.2 V0.2.0"
    r = await status.get_ota_status(linux, DID)
    assert r["device"]["os_image"]["version"] == "UBUNTU24.04-JP7.2 V0.2.0"
    assert len(linux.os_login_prompt.asked) == 1 and "device" in linux.os_login_prompt.asked[0][0]


async def test_wrong_password_asks_again_and_drops_it(linux):
    linux.os_logins.put(AGENT_ID, LinuxLogin("ubuntu", "old"))       # e.g. reset by an image update
    linux.os_login_prompt = Prompt(LinuxLogin("ubuntu", "pw"))
    r = await linux_terminal(linux, AGENT_ID, "cat /etc/OEMInfo.ini", 10)
    assert r.completed
    assert linux.os_login_prompt.asked[0][1] == "ubuntu"           # form says the old one was refused
    assert linux.os_logins.get(AGENT_ID).password == "pw"


async def test_refused_twice_stops(linux):
    linux.os_login_prompt = Prompt(LinuxLogin("ubuntu", "a"), LinuxLogin("ubuntu", "b"))
    with pytest.raises(OsLoginNeeded, match="refused"):
        await linux_terminal(linux, AGENT_ID, "id", 10)
    assert linux.os_logins.get(AGENT_ID) is None
    assert linux.os_login_prompt.asked[1][1] == "ubuntu"           # second form says the first was refused
    assert linux.terminal.logins_tried == ["ubuntu", "ubuntu"]     # both answers tried, then it stops


async def test_declined_form_runs_nothing(linux):
    linux.os_login_prompt = Prompt(None)
    r = await status.get_ota_status(linux, DID)
    img = r["device"]["os_image"]
    assert img["needs_os_login"] and "did not give" in img["next_step"]
    assert "history" in r or "device" in r                         # the rest of the tool still answers


async def test_no_form_support_asks_in_chat_then_uses_tool_args(linux):
    # deps.app is None and no prompt: like a client without elicitation
    r = await status.get_ota_status(linux, DID)
    img = r["device"]["os_image"]
    assert img["needs_os_login"] and "os_user and os_password" in img["next_step"]
    assert "get_ota_status" in img["next_step"]
    r = await status.get_ota_status(linux, DID, os_user="ubuntu", os_password="pw")
    assert r["device"]["os_image"]["version"] == "UBUNTU24.04-JP7.2 V0.2.0"


async def test_shell_without_login_needs_no_account(deps, fake):
    fake.ostype = "Ubuntu 24.04.3 LTS"
    deps.terminal.system_output = OEM                              # linux_login None: opens a shell
    r = await status.get_ota_status(deps, DID)
    assert r["device"]["os_image"]["version"] == "UBUNTU24.04-JP7.2 V0.2.0"


async def test_half_given_credentials_are_refused(linux):
    with pytest.raises(ToolError, match="both os_user and os_password"):
        await status.get_ota_status(linux, DID, os_user="ubuntu")


# ---- request_run_command -----------------------------------------------------

@pytest.fixture
def rlinux(linux):
    linux.settings = replace(linux.settings, allow_remote_command=True)
    remote.register(FastMCP("test"), linux)
    return linux


async def test_run_command_without_form_fails_before_token(rlinux):
    with pytest.raises(ToolError, match="os_user and os_password") as ex:
        await command.request_run_command(rlinux, DID, "id", shell="sh")
    assert "request_run_command" in str(ex.value)
    assert rlinux.terminal.login_probes == 1 and rlinux.terminal.calls == []


async def test_run_command_with_chat_credentials_keeps_password_out_of_params(rlinux, caplog):
    caplog.set_level(logging.INFO)
    r = await command.request_run_command(rlinux, DID, "id", shell="sh", os_user="ubuntu", os_password="pw")
    assert "ubuntu" in r["summary"]["run_as"]
    pending = rlinux.confirm._pending if hasattr(rlinux.confirm, "_pending") else None
    assert "pw" not in str(r) and (pending is None or "pw" not in str(pending))
    done = await actions.confirm_action(rlinux, r["confirm_token"])
    assert done["status"] == "completed"
    assert rlinux.terminal.logins_tried == ["ubuntu"]
    assert "'pw'" not in caplog.text and "os_password" not in caplog.text


async def test_run_command_with_form_asks_at_execution(rlinux):
    rlinux.os_login_prompt = Prompt(LinuxLogin("ubuntu", "pw"))
    r = await command.request_run_command(rlinux, DID, "id", shell="sh")
    assert rlinux.os_login_prompt.asked == [] and rlinux.terminal.login_probes == 0
    done = await actions.confirm_action(rlinux, r["confirm_token"])
    assert done["status"] == "completed" and len(rlinux.os_login_prompt.asked) == 1


async def test_run_command_declined_form_is_a_tool_error(rlinux):
    rlinux.os_login_prompt = Prompt(None)
    r = await command.request_run_command(rlinux, DID, "id", shell="sh")
    with pytest.raises(ToolError, match="did not give"):
        await actions.confirm_action(rlinux, r["confirm_token"])


async def test_elicitation_context_needs_client_capability(deps):
    assert os_login._elicit_context(deps) is None                  # no app (tests, scripts)
    deps.app = FastMCP("t")
    assert os_login._elicit_context(deps) is None                  # outside a request


# ---- end to end through an MCP client session (real elicitation round trip) ----------------

async def _call_get_ota_status(deps, elicitation_callback, **args):
    import json as _json

    from mcp.shared.memory import create_connected_server_and_client_session

    from deviceon_mcp.tools import ota

    app = FastMCP("test")
    deps.app = app
    ota.register(app, deps)
    async with create_connected_server_and_client_session(app, elicitation_callback=elicitation_callback) as client:
        res = await client.call_tool("get_ota_status", {"did": DID, **args})
    assert not res.isError, res.content
    return res.structuredContent.get("result", res.structuredContent) if res.structuredContent else \
        _json.loads(res.content[0].text)


async def test_elicitation_form_round_trip(linux):
    from mcp import types

    seen = []

    async def answer(context, params):
        seen.append(params)
        return types.ElicitResult(action="accept", content={"username": "ubuntu", "password": "pw"})

    r = await _call_get_ota_status(linux, answer)
    assert r["device"]["os_image"]["version"] == "UBUNTU24.04-JP7.2 V0.2.0"
    assert len(seen) == 1 and "Linux login" in seen[0].message
    assert set(seen[0].requestedSchema["properties"]) == {"username", "password"}


async def test_client_without_elicitation_falls_back_to_chat(linux):
    r = await _call_get_ota_status(linux, None)
    assert r["device"]["os_image"]["needs_os_login"]
    r = await _call_get_ota_status(linux, None, os_user="ubuntu", os_password="pw")
    assert r["device"]["os_image"]["version"] == "UBUNTU24.04-JP7.2 V0.2.0"
