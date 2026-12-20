"""The embedded MCP app on 127.0.0.1:9400, and the per-agent voice servers in it.

``combine_mcp_apps`` assembles one Starlette app: schedules at ``/mcp``, each
agent's voice server at ``/voice/{name}/mcp``, memory at ``/memory/mcp``,
topics at ``/topics/mcp``, reach at ``/reach/mcp``, pages at ``/pages/mcp`` and subagents at ``/subagents/mcp``. Each agent gets its *own* voice server, so the
caller's identity comes from the mount path rather than a header.

It also answers ``GET /healthz`` (the container healthcheck, open: it returns
a constant) and ``GET /status`` (``ClaubCore.status``, with the instance key).

It listens on loopback, which on a shared host every local user reaches, so a
harness call names its caller with headers *and* proves them
(``HarnessAuth``): each process's MCP entries carry a bearer token, the
HMAC of its agent and conversation under the instance key
(``data/harness.key``). The key is on disk rather than in the bot's memory,
so the debug CLI, a separate process, makes the same tokens.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import os
import secrets
from collections.abc import Awaitable, Callable, Container
from pathlib import Path

import fastmcp
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Mount, Route

log = logging.getLogger(__name__)

JOIN_VOICE_DESCRIPTION = (
    "Join the configured Discord voice channel as a fresh copy of yourself. "
    "Give that copy an initial prompt; its conversation is separate and its "
    "handoff returns to your text session after the user leaves."
)
CALL_PHONE_DESCRIPTION = (
    "Call the user's phone as a fresh copy of yourself (this instance has no "
    "voice channel: the call rings in the app). "
    "Give that copy an initial prompt; its conversation is separate and its "
    "handoff returns to your text session after the user hangs up."
)
CHECK_TEXT_SELF_DESCRIPTION = (
    "Voice calls only: see what your text-channel self is doing and has posted "
    "since this call began, for example how a request you sent with "
    "message_text_self is going. Returns whether it is working now, its latest "
    "steps and the reply it has written so far, and the messages shown in this "
    "call's conversation since the call began, including its finished replies. "
    "Read-only: your text-channel self is not told or interrupted. Check when the "
    "user asks or before saying something is done; do not poll it in a loop."
)
TEXT_SELF_DESCRIPTION = (
    "Voice calls only: from your voice copy, hand a request to your "
    "text-channel self, for example to write a "
    "document or file and send it to the user. It works in your persistent "
    "text session with its memory and tools, and its reply is posted in your "
    "text channel just like a reply to a message the user sent there. This "
    "returns as soon as the request is queued; its reply is not sent to you, "
    "but check_text_self shows its progress and its replies. "
    "A request sent while it is still working joins that work, so you can "
    "add to or correct an earlier request. "
    "Include all the context it needs, because it cannot hear this call. "
    "Not for call summaries or handoffs: when the user leaves the call, you "
    "are asked for the handoff and it is delivered for you.\n"
    "\nArgs:\n"
    "    message: The request, with everything needed to complete it.\n"
)


# The harness's own MCP servers. Claub builds their entries for each process
# (``harness_mcp_config``); claub.yaml may not define a server of these names.
HARNESS_SERVERS = ("schedules", "memory", "voice", "reach", "topics", "pages", "subagents")


class HarnessAuth:
    """The instance key, and the tokens it gives each agent and conversation's harness calls."""

    KEY_FILE = "harness.key"

    def __init__(self, key: str) -> None:
        self._key = key
        self._secret = bytes.fromhex(key)

    @classmethod
    def load_or_create(cls, data_dir: Path) -> HarnessAuth:
        """The key in *data_dir* (``harness.key``, 32 random bytes as hex, mode 0600), made at the first start.

        Made under a temporary name and linked into place, so a bot and a debug CLI starting
        at once agree on one key and neither reads a half-written file.
        """
        path = data_dir / cls.KEY_FILE
        if not path.exists():
            data_dir.mkdir(parents=True, exist_ok=True)
            tmp = data_dir / f".{cls.KEY_FILE}.{os.getpid()}.{secrets.token_hex(4)}"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "w") as f:
                    f.write(secrets.token_hex(32))
                    f.flush()
                    os.fsync(f.fileno())  # on disk before its name is: never an empty key after a crash
                try:
                    os.link(tmp, path)
                except FileExistsError:
                    pass  # another process made it first: use theirs
            finally:
                tmp.unlink(missing_ok=True)
        key = path.read_bytes().strip()
        if len(key) != 64 or any(c not in b"0123456789abcdefABCDEF" for c in key):
            raise ValueError(f"{path} is not 64 hex characters; remove it and restart to make a new key")
        return cls(key.decode("ascii"))

    def token(self, agent: str, conversation: str) -> str:
        """The bearer token of *agent*'s process in *conversation*."""
        return hmac.new(self._secret, f"{agent}\0{conversation}".encode(), hashlib.sha256).hexdigest()

    def headers(self, agent: str, conversation: str) -> dict[str, str]:
        """What each harness MCP entry of that process sends."""
        return {"X-Agent-Name": agent, "X-Claub-Conversation": conversation,
                "Authorization": f"Bearer {self.token(agent, conversation)}"}

    def caller(self, request: Request, known: Container[str] | None = None) -> tuple[str, str]:
        """The agent and conversation a harness tool call comes from: its headers, proved by its token.

        ValueError for an agent not in *known* (when given), a call without
        ``X-Claub-Conversation`` (harness tools act for one conversation), or
        a token that is missing or is not that agent and conversation's.
        """
        agent = request.headers.get("x-agent-name", "")
        if not agent or (known is not None and agent not in known):
            raise ValueError("unknown or missing X-Agent-Name header")
        conversation = request.headers.get("x-claub-conversation", "")
        if not conversation:
            raise ValueError(
                "missing X-Claub-Conversation header: this tool works only from a Claub conversation's process"
            )
        if not _same(_bearer(request), self.token(agent, conversation)):
            raise ValueError("missing or wrong harness token: this tool works only from a Claub conversation's process")
        return agent, conversation

    def status_allowed(self, request: Request) -> bool:
        """Whether *request* carries the instance key (``/status``)."""
        return _same(_bearer(request), self._key)


def _same(given: str, expected: str) -> bool:
    """A constant-time comparison as bytes, so a non-ASCII header is a mismatch rather than a TypeError."""
    return hmac.compare_digest(given.encode("utf-8", "surrogateescape"), expected.encode("ascii"))


def _bearer(request: Request) -> str:
    value = request.headers.get("authorization", "")
    return value[len("Bearer "):].strip() if value.startswith("Bearer ") else ""


def harness_mcp_config(
    port: int, auth: HarnessAuth, agent: str, conversation: str, *, reach: bool, pages: bool = False,
    schedules: bool = True, subagents: bool = True,
) -> dict:
    """The ``--mcp-config`` of a process's harness servers, naming its agent and conversation.

    Every entry sends ``X-Agent-Name``, ``X-Claub-Conversation`` and the
    process's bearer token (``HarnessAuth.headers``); the file goes to a 0600
    private file, never argv. ``reach`` is left out on instances without the
    app, ``pages`` on those whose app hosts no pages (``app.url``) and
    ``schedules`` with ``schedules.enabled: false``, where they are not mounted. A subagent's process gets
    neither ``schedules``, ``reach`` nor ``subagents`` (*subagents* false: ``subagents``).
    """
    base = f"http://127.0.0.1:{port}"
    headers = auth.headers(agent, conversation)
    paths = {"schedules": "/mcp"} if schedules else {}
    paths.update({"memory": "/memory/mcp", "voice": "/voice/mcp", "topics": "/topics/mcp"})
    if reach:
        paths["reach"] = "/reach/mcp"
    if pages:
        paths["pages"] = "/pages/mcp"
    if subagents:
        paths["subagents"] = "/subagents/mcp"
    return {"mcpServers": {
        name: {"type": "http", "url": base + path, "headers": dict(headers)} for name, path in paths.items()
    }}


def create_voice_server(
    known: Container[str],
    join_voice: Callable[[str, str, str], Awaitable[str]] | None = None,
    text_self: Callable[[str, str, str | None], Awaitable[str]] | None = None,
    text_status: Callable[[str, str | None], str] | None = None,
    *, auth: HarnessAuth, phone: bool = False,
) -> fastmcp.FastMCP:
    """The voice server (``/voice/mcp``): ``join_voice_channel``, ``message_text_self`` and ``check_text_self``.

    The caller is named by its headers (``auth.caller``). Each tool is registered only when
    its callable is given (both are, when the instance has a voice channel or the app).
    Without them the server has no tools but is still mounted, so a
    process's MCP connection succeeds instead of 404ing at handshake.

    A voice copy runs under its agent's name and shares this server, so it
    also sees ``join_voice_channel`` and the text session sees
    ``message_text_self`` and ``check_text_self``; each reports an error when used from the wrong side.
    """
    mcp = fastmcp.FastMCP(name="claub-voice")

    if join_voice is not None:
        async def join_voice_channel(
            initial_prompt: str,
            request: Request = fastmcp.server.dependencies.CurrentRequest(),  # type: ignore[assignment]
        ) -> str:
            """Start a fresh voice copy of this agent: in the voice channel, or (*phone*) on a call to the user."""
            agent, conversation = auth.caller(request, known)
            return await join_voice(agent, initial_prompt, conversation)

        mcp.tool(join_voice_channel, name="join_voice_channel",
                 description=CALL_PHONE_DESCRIPTION if phone else JOIN_VOICE_DESCRIPTION)

    if text_self is not None:
        async def message_text_self(
            message: str,
            request: Request = fastmcp.server.dependencies.CurrentRequest(),  # type: ignore[assignment]
        ) -> str:
            agent, conversation = auth.caller(request, known)
            return await text_self(agent, message, conversation)

        mcp.tool(message_text_self, name="message_text_self", description=TEXT_SELF_DESCRIPTION)

    if text_status is not None:
        async def check_text_self(
            request: Request = fastmcp.server.dependencies.CurrentRequest(),  # type: ignore[assignment]
        ) -> str:
            agent, conversation = auth.caller(request, known)
            return text_status(agent, conversation)

        mcp.tool(check_text_self, name="check_text_self", description=CHECK_TEXT_SELF_DESCRIPTION)

    return mcp


def status_response(status: Callable[[], dict]) -> Response:
    """``status()`` as JSON; a failure to build it is a 500 with the error, never an exception."""
    try:
        body, code = json.dumps(status(), default=str), 200
    except Exception as exc:
        log.exception("Could not build the status")
        body, code = json.dumps({"error": f"{type(exc).__name__}: {exc}"}), 500
    return Response(body, status_code=code, media_type="application/json")


async def _healthz(request: Request) -> Response:
    return Response('{"ok": true}', media_type="application/json")


SecretAsk = Callable[[str, str, str, "float | None"], Awaitable[dict]]


def secret_endpoint(auth: HarnessAuth, agent_of: Callable[[str], str | None],
                    ask: Callable[[], SecretAsk | None]) -> Callable[[Request], Awaitable[Response]]:
    """``POST /secret/{conversation}`` (``secret_requests``): a tool of that conversation's process asks the user for a
    secret and waits for the answer. The bearer token must be the conversation's agent's harness token. A caller that
    hangs up cancels its request, so the app stops offering it. *ask* is read at each call (None: no app here)."""

    def answer(status: int, body: dict) -> Response:
        return Response(json.dumps(body), status_code=status, media_type="application/json")

    async def endpoint(request: Request) -> Response:
        conversation = request.path_params["conversation"]
        agent = agent_of(conversation)
        if agent is None or not _same(_bearer(request), auth.token(agent, conversation)):
            return answer(401, {"status": "unavailable", "message": "unknown conversation or wrong token"})
        asking = ask()
        if asking is None:
            return answer(503, {"status": "unavailable", "message": "this Claub instance has no app to ask in"})
        try:
            body = json.loads(await request.body() or b"{}")
        except ValueError:
            body = None
        if not isinstance(body, dict) or not isinstance(body.get("label"), str):
            return answer(400, {"status": "unavailable", "message": 'expected {"label": str, "reason"?: str, '
                                                                    '"timeout_s"?: number}'})
        timeout = body.get("timeout_s")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float, type(None))):
            return answer(400, {"status": "unavailable", "message": "timeout_s must be a number"})
        task = asyncio.ensure_future(asking(conversation, body["label"], str(body.get("reason") or ""), timeout))
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=1.0)
                if done:
                    break
                if await request.is_disconnected():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                    return answer(499, {"status": "cancelled", "message": "the caller hung up"})
        except asyncio.CancelledError:
            task.cancel()
            raise
        try:
            return answer(200, task.result())
        except Exception as exc:
            status, code = getattr(exc, "status", None), getattr(exc, "code", None)
            if status is None:
                log.exception("Secret request failed")
                return answer(500, {"status": "unavailable", "message": "the request failed"})
            return answer(status, {"status": "unavailable", "message": str(exc), "error": code})

    return endpoint


def combine_mcp_apps(
    schedules_app, voice_app=None, memory_app=None, reach_app=None,
    status: Callable[[], dict] | None = None, topics_app=None, pages_app=None, *, auth: HarnessAuth,
    secret: Callable[[Request], Awaitable[Response]] | None = None, subagents_app=None,
    llm: Callable[[Request], Awaitable[Response]] | None = None,
) -> Starlette:
    """Serve schedules at /mcp, the voice app at /voice/mcp, the memory app
    at /memory/mcp, topics at /topics/mcp, the reach app at /reach/mcp and
    the pages app at /pages/mcp, plus ``/healthz``, given *status*, ``/status``
    (401 without *auth*'s instance key), given *secret*, ``POST /secret/{conversation}`` (``secret_endpoint``) and,
    given *llm*, the local model proxy at ``/llm/{conversation}/…`` (``local_llm``).

    ``schedules_app`` and ``memory_app`` may be None (the debug CLI may run
    without them), ``reach_app`` is None on instances without the app
    connector and ``pages_app`` on those without pages. A path no mount claims, such as the removed
    ``/agents/{name}/mcp``, gets a 404.
    """
    apps = [a for a in (voice_app, memory_app, reach_app, topics_app, pages_app, subagents_app, schedules_app) if a]

    @contextlib.asynccontextmanager
    async def lifespan(app):
        async with contextlib.AsyncExitStack() as stack:
            for sub in apps:
                await stack.enter_async_context(sub.router.lifespan_context(sub))
            yield

    # Before the mounts: schedules is mounted at "/" and would take every path.
    routes: list = [Route("/healthz", _healthz, methods=["GET"])]
    if status is not None:
        # Async, so status() runs on the event loop, where the state it reads lives.
        async def status_route(request: Request) -> Response:
            if not auth.status_allowed(request):
                return Response('{"error": "unauthorized"}', status_code=401, media_type="application/json")
            return status_response(status)

        routes.append(Route("/status", status_route, methods=["GET"]))
    if secret is not None:
        routes.append(Route("/secret/{conversation}", secret, methods=["POST"]))
    if llm is not None:
        routes.append(Route("/llm/{conversation}/{path:path}", llm, methods=["GET", "POST"]))
    if voice_app:
        routes.append(Mount("/voice", app=voice_app))
    if memory_app:
        routes.append(Mount("/memory", app=memory_app))
    if reach_app:
        routes.append(Mount("/reach", app=reach_app))
    if topics_app:
        routes.append(Mount("/topics", app=topics_app))
    if pages_app:
        routes.append(Mount("/pages", app=pages_app))
    if subagents_app:
        routes.append(Mount("/subagents", app=subagents_app))
    if schedules_app:
        routes.append(Mount("/", app=schedules_app))
    return Starlette(routes=routes, lifespan=lifespan)
