"""OS login for Linux devices whose remote terminal starts /bin/login (see terminal.py).

Where the account comes from, in this order:
  1. this server's memory: a login that worked on this device in the last CACHE_TTL_SEC
     (or one passed in through os_user/os_password, see 3);
  2. an MCP elicitation form: the client asks the user, the answer goes straight to this server and
     never through the AI's conversation;
  3. when the client cannot show forms: OsLoginNeeded tells the AI to ask the user in the chat and call
     the tool again with os_user/os_password (remember() stores them).
Credentials are only kept in memory, never written to disk or logged, and dropped when the device refuses
them. They are never part of a confirm token's params (those are logged by actions.py).

Note: the MCP spec says servers should not ask for sensitive data with a form elicitation; using it here
is a deliberate choice of the project, because the alternative (3) puts the password into the conversation.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

from pydantic import BaseModel, Field

from .terminal import LinuxLogin, LoginRequired, TerminalResult

log = logging.getLogger("deviceon_mcp.os_login")

CACHE_TTL_SEC = 30 * 60
MAX_ASKS = 2          # form answers per call: the first one, plus one more after "refused"

# Tool parameter docs (fallback when the client cannot show a login form).
OS_USER_DOC = ("Linux devices only: OS account for the device's remote terminal. Leave empty; pass it only after "
               "a tool said the client cannot show a login form and the user told you the account in the chat.")
OS_PASSWORD_DOC = "Linux devices only: password of os_user, as the user typed it. Never guess it."


class OsLoginNeeded(Exception):
    """No usable OS login: the message tells the AI what to do next (ask the user, or stop)."""


class ElicitationUnsupported(Exception):
    pass


@dataclass
class OsLoginStore:
    ttl_sec: int = CACHE_TTL_SEC
    now: object = field(default=time.monotonic)       # injectable clock for tests
    _logins: dict[str, tuple[LinuxLogin, float]] = field(default_factory=dict)

    def get(self, agent_id: str) -> LinuxLogin | None:
        hit = self._logins.get(agent_id)
        if hit and hit[1] > self.now():
            return hit[0]
        self._logins.pop(agent_id, None)
        return None

    def put(self, agent_id: str, login: LinuxLogin) -> None:
        self._logins[agent_id] = (login, self.now() + self.ttl_sec)

    def drop(self, agent_id: str) -> None:
        self._logins.pop(agent_id, None)


class OsLoginForm(BaseModel):
    username: str = Field(description="Linux account on the device, e.g. ubuntu or root")
    password: str = Field(description="Password of that account")


def remember(deps, agent_id: str, os_user: str | None, os_password: str | None) -> None:
    """Store a login the user gave in the chat (os_user/os_password tool arguments)."""
    if os_user is None and os_password is None:
        return
    if not os_user or os_password is None:
        from mcp.server.fastmcp.exceptions import ToolError
        raise ToolError("give both os_user and os_password (the device's Linux account), or neither.")
    deps.os_logins.put(agent_id, LinuxLogin(os_user.strip(), os_password))


def _elicit_context(deps):
    """The current request's Context when the client can show a form elicitation, else None."""
    app = getattr(deps, "app", None)
    if app is None:
        return None
    ctx = app.get_context()
    try:
        session = ctx.request_context.session
    except (ValueError, LookupError):
        return None
    params = getattr(session, "client_params", None)
    caps = params.capabilities if params else None
    el = caps.elicitation if caps else None
    if el is None:
        return None
    if el.form is None and getattr(el, "url", None) is not None:   # URL mode only
        return None
    return ctx


async def ask_user(deps, device: str, rejected_user: str | None) -> LinuxLogin | None:
    """Ask for the device's OS login with a form. None when the user declines; ElicitationUnsupported when
    the client cannot ask. Tests replace this with deps.os_login_prompt."""
    if deps.os_login_prompt is not None:
        return await deps.os_login_prompt(device, rejected_user)
    ctx = _elicit_context(deps)
    if ctx is None:
        raise ElicitationUnsupported()
    msg = (f"The remote terminal of {device} asks for a Linux login. Enter the device's OS account. "
           f"It is sent only to the DeviceOn MCP server (not to the AI) and kept in its memory for "
           f"{CACHE_TTL_SEC // 60} minutes.")
    if rejected_user:
        msg = f"The device refused the login for '{rejected_user}'. " + msg
    try:
        result = await ctx.elicit(msg, OsLoginForm)
    except Exception as ex:            # client announced elicitation but failed / timed out
        log.warning("OS login elicitation failed: %s", ex)
        raise ElicitationUnsupported() from ex
    if result.action != "accept" or not result.data.username.strip():
        return None
    return LinuxLogin(result.data.username.strip(), result.data.password)


def _ask_in_chat(device: str, retry: str, rejected_user: str | None) -> OsLoginNeeded:
    why = (f"the device refused the OS login for '{rejected_user}'" if rejected_user
           else "the device's remote terminal asks for a Linux login")
    return OsLoginNeeded(
        f"{device}: {why}, and this client cannot show a login form. Ask the user for the Linux account and "
        f"password of this device, then call {retry} again with os_user and os_password. Never guess, and "
        f"never reuse an account from another device unless the user says so.")


async def linux_terminal(deps, agent_id: str, cmdline: str, timeout: float, *, device: str = "",
                         retry: str = "the same tool") -> TerminalResult:
    """Run a command in the Linux terminal of agent_id, logging in as needed (see module docstring).

    Raises OsLoginNeeded when no login is available (declined, or the AI must ask in the chat);
    terminal.TerminalError for transport problems.
    """
    device = device or agent_id
    login = deps.os_logins.get(agent_id)
    asked = 0
    while True:                                # cached/given login, then up to MAX_ASKS asked ones
        try:
            result = await deps.terminal.run(agent_id, cmdline, timeout, False, login=login)
        except LoginRequired as ex:
            deps.os_logins.drop(agent_id)
            rejected_user = login.user if (ex.rejected and login) else None
            if asked >= MAX_ASKS:
                raise OsLoginNeeded(f"{device}: the device refused the OS login for '{rejected_user}' as well; "
                                    f"nothing was run. Tell the user; do not retry with the same account.") from None
            asked += 1
            try:
                login = await ask_user(deps, device, rejected_user)
            except ElicitationUnsupported:
                raise _ask_in_chat(device, retry, rejected_user) from None
            if login is None:
                raise OsLoginNeeded(f"{device}: the user did not give the OS login, so nothing was run on the "
                                    f"device. Do not ask again unless the user brings it up.") from None
            continue
        if login is not None:
            deps.os_logins.put(agent_id, login)   # worked (or no login was needed): keep / refresh it
        return result


async def check_login_available(deps, agent_id: str, device: str, retry: str) -> None:
    """For request_* tools: fail early (before a confirm token is issued) when the device needs a login, none is
    cached, and the client cannot show a form; the AI then asks in the chat. Opens and closes one session."""
    if deps.os_logins.get(agent_id) is not None:
        return
    if deps.os_login_prompt is not None or _elicit_context(deps) is not None:
        return                                  # we can ask with a form when the command runs
    if await deps.terminal.needs_login(agent_id):
        raise _ask_in_chat(device, retry, None)
