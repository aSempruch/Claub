"""The agent's browser: an MCP server (registered as `playwright`) whose tools
run on the host's browser bridge.

Each agent process starts this over stdio. The bridge is plain stateless
HTTP+JSON: `GET /tools/{agent}` lists the tools, `POST /call/{agent}` runs
one, both with the instance's `X-Bridge-Secret`. The bridge starts the
agent's browser on demand, so this server stays off the network until a tool
is actually called: Claude starts and stops agent processes constantly
(conversation switches, idle compaction) without hooks, and a connect at
start would relaunch Chrome each time.

Claude reads a server's tool list once, at connect. So the list comes from a
cache file, with no network call; only with no cache does it ask the bridge
(5 s). The first successful call of a process refreshes the cache and, when
the fresh list differs from the one this process served, tells the client
(tools/list_changed). A process that could serve no list at all (no cache,
bridge down) keeps asking in the background, 5 s doubling to 5 min, until
the bridge answers.

Passwords: `browser_type_secret` asks the user through Claub
(CLAUB_SECRET_URL) and sends the answer to the bridge beside the call
(`"secret"`), so it is typed without the agent seeing it. For the label
`saved:<login>` Claub answers from the agent's password manager at once,
naming the login's sites; on any other page nothing is typed.

Files stay in the container. A `filename` is checked here (real path inside
the agent's workspace or /tmp/playwright, not in .git or .claude*), passed
upstream so it returns the complete content, and the result is written here
without following symlinks. Uploads read container files (workspace,
/tmp/playwright, the agent's attachments) the same way and send bytes.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

import anyio
import httpx

# helpers.py sits next to this file; loading by path (as the tests do) does
# not put this directory on sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import (  # noqa: E402
    UPLOAD_TOOL,
    load_cache,
    output_path,
    rewrite_tools,
    save_cache,
    saved_output,
    upload_files,
    valid_tools,
    write_output,
)

from mcp import types  # noqa: E402
from mcp.server.lowlevel import NotificationOptions, Server  # noqa: E402
from mcp.server.stdio import stdio_server  # noqa: E402

logging.basicConfig(level=logging.INFO, stream=sys.stderr)
logger = logging.getLogger("browser-mcp")

REQUIRED_ENV = ("CLAUB_AGENT_NAME", "CLAUB_WORKSPACE", "CLAUB_BROWSER_PROFILE", "CLAUB_BROWSER_BRIDGE_URL", "BROWSER_BRIDGE_SECRET")
AGENT_RE = re.compile(r"^[A-Za-z0-9_-]+$")

# The agent's workspace holds what the browser saves; the profile (its
# topic's setting, which Claub resolves) picks the browser at the bridge.
AGENT_NAME = os.environ.get("CLAUB_AGENT_NAME", "")
PROFILE = os.environ.get("CLAUB_BROWSER_PROFILE", "")
BRIDGE_URL = os.environ.get("CLAUB_BROWSER_BRIDGE_URL", "").rstrip("/")
BRIDGE_SECRET = os.environ.get("BROWSER_BRIDGE_SECRET", "")
# The conversation whose process runs this server: the bridge leases the
# browser to one conversation at a time (empty: the bridge's legacy holder).
CONVERSATION = os.environ.get("CLAUB_CONVERSATION_ID", "")

# browser_type_secret: Claub asks the user in the app (secret_requests.py) and
# the value goes to the bridge beside the call; the agent never sees it.
SECRET_TOOL = "browser_type_secret"
SECRET_URL = os.environ.get("CLAUB_SECRET_URL", "")
SECRET_TOKEN = os.environ.get("CLAUB_SECRET_TOKEN", "")
SECRET_TIMEOUT = 4 * 3600.0  # Claub's default wait for the user (secret_requests.DEFAULT_TIMEOUT_S)

CACHE_FILE = Path("/claub/data/browser-tools.json")
# The instance's one workspace.
_WORKSPACE = (os.environ.get("CLAUB_WORKSPACE") or "").rstrip("/")
OUTPUT_ROOTS = (_WORKSPACE, "/tmp/playwright")
UPLOAD_ROOTS = OUTPUT_ROOTS + (f"/claub/attachments/{AGENT_NAME}",)
UPLOAD_CAP = 50 * 1024 * 1024
LIST_TIMEOUT = 5.0
# Calls can run for minutes (browser_wait_for, typing). The bridge gives up
# on a call after 600 s and answers 504; waiting a little longer here lets
# that answer, not a local timeout, reach the agent.
CALL_TIMEOUT = 620.0
CONNECT_TIMEOUT = 10.0
RETRY_DELAY = 0.5
RETRY_FIRST = 5.0    # background tool list retries: first wait,
RETRY_MAX = 300.0    # doubling up to this

server = Server("playwright")
_refreshed = False
_served: list[dict] | None = None  # the tool list this process last served
_retry_task: asyncio.Task | None = None


class Unavailable(Exception):
    """The bridge could not run the call; the agent may simply try again."""


class BridgeRefused(Exception):
    """The bridge answered with a 4xx: a problem retrying will not fix."""


def _error(text: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)],
                                isError=True)


def _detail(resp: httpx.Response) -> str:
    try:
        err = resp.json().get("error")
    except Exception:
        err = None
    return f": {err}" if isinstance(err, str) and err else ""


def _check(resp: httpx.Response) -> dict:
    """The JSON body of a 200; anything else raises."""
    code = resp.status_code
    if code == 401:
        raise BridgeRefused("the browser bridge rejected this instance's secret (HTTP 401). "
                            "BROWSER_BRIDGE_SECRET does not match the bridge's config; "
                            "ask the operator to fix it.")
    if code >= 500:
        raise Unavailable(f"the browser bridge returned HTTP {code}{_detail(resp)}")
    if code != 200:
        raise BridgeRefused(f"the browser bridge returned HTTP {code}{_detail(resp)}")
    try:
        data = resp.json()
    except ValueError:
        raise Unavailable("the browser bridge sent a response that is not JSON")
    if not isinstance(data, dict):
        raise Unavailable("the browser bridge sent an unexpected response")
    return data


def _client(timeout: float) -> httpx.AsyncClient:
    headers = {"X-Bridge-Secret": BRIDGE_SECRET}
    if CONVERSATION:
        headers["X-Claub-Conversation"] = CONVERSATION
    return httpx.AsyncClient(
        headers=headers,
        timeout=httpx.Timeout(timeout, connect=min(CONNECT_TIMEOUT, timeout)),
        follow_redirects=False,
    )


async def _fetch_tools(timeout: float) -> list[dict]:
    """The agent-facing tool list from the bridge (upload schema rewritten)."""
    try:
        async with _client(timeout) as client:
            resp = await client.get(f"{BRIDGE_URL}/tools/{PROFILE}")
    except httpx.HTTPError as e:
        raise Unavailable(f"cannot reach the browser bridge ({type(e).__name__})") from e
    tools = valid_tools(_check(resp).get("tools"))
    if tools is None:
        raise Unavailable("the browser bridge sent a malformed tool list")
    return rewrite_tools(tools)


def _store(tools: list[dict]) -> bool:
    try:
        return save_cache(CACHE_FILE, tools)
    except OSError as e:
        logger.warning("could not write the tool list cache %s: %s", CACHE_FILE, e)
        return False


async def _ask_secret(arguments: dict) -> tuple[str, list[str] | None] | types.CallToolResult:
    """browser_type_secret: ask Claub (CLAUB_SECRET_URL, the conversation's own
    endpoint) for the value sleight types: the user's answer, or a saved
    password and the sites it is for (None: any page). The agent never sees
    it; a skip or no answer is the call's error and nothing is typed."""
    if not SECRET_URL or not SECRET_TOKEN:
        return _error("This browser cannot ask the user for a secret here (no Claub app). "
                      "Ask the user to type it themselves; do not ask for it in the chat.")
    body = {"label": str(arguments.get("label") or ""), "reason": str(arguments.get("reason") or ""),
            "timeout_s": SECRET_TIMEOUT}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(SECRET_TIMEOUT + 60, connect=CONNECT_TIMEOUT)) as client:
            resp = await client.post(SECRET_URL, json=body, headers={"Authorization": f"Bearer {SECRET_TOKEN}"})
        answer = resp.json()
    except (httpx.HTTPError, ValueError) as e:
        return _error(f"Could not ask the user for the secret ({type(e).__name__}).")
    if answer.get("status") == "provided" and isinstance(answer.get("value"), str) and answer["value"]:
        sites = answer.get("sites")
        return answer["value"], sites if isinstance(sites, list) else None
    status = answer.get("status")
    hint = {"skipped": "The user skipped the request. Do not ask again unless they say so.",
            "expired": "The user did not answer in time.",
            "cancelled": "The request was cancelled."}.get(status, "The secret could not be requested.")
    message = answer.get("message")
    return _error(f"{hint} ({message})" if message else hint)


async def _off_site(sites: list[str]) -> tuple[str | None, str]:
    """Why a saved password for *sites* must not be typed on the current page
    (None: it may), and the page events the tab list carried, which belong to
    the agent's next result. A page can talk an agent into signing in on a
    look-alike; it cannot change the address read here."""
    data = await _post_call("browser_tabs", {"action": "list"})
    text = "".join(c.get("text", "") for c in data["content"] if c.get("type") == "text")
    # "<n>: * <url>" is the current tab; the tab lines come after any page events.
    notes, _, tabs = text.rpartition("\n\n")
    url = next((m[1] for m in re.finditer(r"^\d+: \* (\S+)$", tabs, re.M)), "")
    try:
        host = (urlsplit(url).hostname or "").rstrip(".")
    except ValueError:
        host = ""
    if not data.get("isError") and any(host == s or host.endswith(f".{s}") for s in sites):
        return None, notes
    return (f"Nothing was typed: this password is saved for {', '.join(sites)}, and the page is on "
            f"{host or 'an unknown address'}. Go to the right site. Only if you know the same account signs in here "
            "too, add this one with update_login (add_site)."), notes


async def _post_call(name: str, arguments: dict, secret: str | None = None) -> dict:
    """One POST /call. Retried once only when the connection was refused, so
    a call that may have reached the browser never runs twice. *secret* goes
    beside a browser_type_secret call's arguments (sleight's --http json)."""
    payload = {"name": name, "arguments": arguments}
    if secret is not None:
        payload["secret"] = secret
    url = f"{BRIDGE_URL}/call/{PROFILE}"
    for attempt in (1, 2):
        try:
            async with _client(CALL_TIMEOUT) as client:
                resp = await client.post(url, json=payload)
            break
        except httpx.ConnectError as e:
            if attempt == 2:
                raise Unavailable(f"cannot reach the browser bridge at {BRIDGE_URL} "
                                  "(connection failed)") from e
            await anyio.sleep(RETRY_DELAY)
        except httpx.TimeoutException as e:
            raise Unavailable("the browser bridge did not answer in time "
                              f"({type(e).__name__})") from e
        except httpx.HTTPError as e:
            raise Unavailable(f"the connection to the browser bridge failed "
                              f"({type(e).__name__})") from e
    data = _check(resp)
    if not isinstance(data.get("content"), list):
        raise Unavailable("the browser bridge sent a malformed result")
    return data


def _to_mcp(content: list[dict]) -> list[types.TextContent | types.ImageContent]:
    out = []
    for item in content:
        if isinstance(item, dict) and item.get("type") == "image":
            out.append(types.ImageContent(type="image", data=item.get("data", ""),
                                          mimeType=item.get("mimeType", "image/png")))
        elif isinstance(item, dict) and item.get("type") == "text":
            out.append(types.TextContent(type="text", text=str(item.get("text", ""))))
    return out


async def _notify(session) -> None:
    try:
        await session.send_tool_list_changed()
    except Exception as e:  # the client may not care; never fail the call
        logger.info("tool list changed; notification not sent: %s", e)


async def _refresh_once() -> None:
    """After the first successful call of a process, bring the cache up to
    date and tell the client when the list differs from what it was served
    (the cache file may already be current: another agent process wrote it)."""
    global _refreshed
    if _refreshed:
        return
    _refreshed = True
    try:
        tools = await _fetch_tools(LIST_TIMEOUT)
    except (Unavailable, BridgeRefused) as e:
        logger.warning("could not refresh the tool list: %s", e)
        return
    _store(tools)
    if _served is not None and tools != _served:
        await _notify(server.request_context.session)


async def _retry_list(session) -> None:
    """The client was served an empty list: keep asking the bridge, with
    backoff, until it answers; then write the cache and tell the client."""
    delay = RETRY_FIRST
    while True:
        await anyio.sleep(delay)
        if _served:  # recovered meanwhile (another process wrote the cache)
            return
        try:
            with anyio.fail_after(LIST_TIMEOUT):
                tools = await _fetch_tools(LIST_TIMEOUT)
        except (Unavailable, BridgeRefused, TimeoutError) as e:
            logger.info("tool list still unavailable (next try in %.0f s): %s",
                        min(delay * 2, RETRY_MAX), e)
            delay = min(delay * 2, RETRY_MAX)
            continue
        _store(tools)
        if not _served and tools:
            logger.info("tool list available again; telling the client")
            await _notify(session)
        return


def _start_retry(session) -> None:
    global _retry_task
    if _retry_task is None or _retry_task.done():
        _retry_task = asyncio.get_running_loop().create_task(_retry_list(session))


async def _call(name: str, arguments: dict) -> types.CallToolResult:
    filename = arguments.get("filename")
    target = None
    if filename:
        target = output_path(filename, OUTPUT_ROOTS)  # ValueError: refused
    if name == UPLOAD_TOOL:
        paths = arguments.get("paths")
        files = upload_files(paths, UPLOAD_ROOTS, UPLOAD_CAP) if paths else None
        arguments = {"files": files}

    secret, notes = None, ""
    try:
        if name == SECRET_TOOL:
            asked = await _ask_secret(arguments)
            if isinstance(asked, types.CallToolResult):
                return asked
            secret, sites = asked
            if sites is not None:
                refused, notes = await _off_site(sites)
                if refused:
                    return _error(f"{notes}\n\n{refused}" if notes else refused)
        data = await _post_call(name, arguments, secret)
    except Unavailable as e:
        return _error(f"Browser unavailable: {e}")
    except BridgeRefused as e:
        return _error(f"Browser error: {e}")
    await _refresh_once()
    if notes:
        data["content"].insert(0, {"type": "text", "text": notes + "\n\n"})

    if data.get("isError"):
        return types.CallToolResult(content=_to_mcp(data["content"]), isError=True)
    if target is None:
        return types.CallToolResult(content=_to_mcp(data["content"]), isError=False)
    blob, message = saved_output(name, filename, data["content"])
    write_output(target, blob)  # ValueError: a symlink appeared meanwhile
    return types.CallToolResult(content=[types.TextContent(type="text", text=message)],
                                isError=False)


@server.list_tools()
async def list_tools() -> list[types.Tool]:
    global _refreshed, _served
    tools = load_cache(CACHE_FILE)
    if tools is None:
        try:
            with anyio.fail_after(LIST_TIMEOUT):
                tools = await _fetch_tools(LIST_TIMEOUT)
        except (Unavailable, BridgeRefused, TimeoutError) as e:
            logger.warning("no cached tool list and the bridge did not answer: %s; "
                           "retrying in the background", e)
            _served = []
            _start_retry(server.request_context.session)
            return []
        _store(tools)
        _refreshed = True
    _served = tools
    return [types.Tool.model_validate(t) for t in tools]


async def _handle_call(req: types.CallToolRequest) -> types.ServerResult:
    # Registered directly rather than through @server.call_tool(): that
    # wrapper looks tools up in a list it may fetch from the bridge first.
    try:
        result = await _call(req.params.name, dict(req.params.arguments or {}))
    except (ValueError, OSError) as e:
        result = _error(f"Error: {e}")
    return types.ServerResult(result)


server.request_handlers[types.CallToolRequest] = _handle_call


def main() -> None:
    missing = [name for name in REQUIRED_ENV if not os.environ.get(name)]
    if missing:
        print(f"browser MCP: missing required environment variable(s): {', '.join(missing)}",
              file=sys.stderr)
        sys.exit(2)
    for name, value in (("CLAUB_AGENT_NAME", AGENT_NAME), ("CLAUB_BROWSER_PROFILE", PROFILE)):
        if not AGENT_RE.match(value):
            print(f"browser MCP: {name} must match ^[A-Za-z0-9_-]+$", file=sys.stderr)
            sys.exit(2)

    async def serve():
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options(
                NotificationOptions(tools_changed=True)))

    anyio.run(serve)


if __name__ == "__main__":
    main()
