"""Claub's proxy to the instance's own model server (``claub.yaml`` ``local_models``), and what it tells the turn.

Every request of a local model (``local/<id>``) comes here, to ``/llm/<conversation>/…`` on the embedded server: from
Claude Code on an agent's topic (Anthropic's ``/v1/messages``), from OpenCode on a private machine (OpenAI's
``/v1/chat/completions``, through the machine's forwarded port). The caller proves itself with the conversation's
harness token; the proxy sends the request on with the server's own key (``local_models.key``, never given to a
process) and labels it ``X-LLM-Client: claub:<conversation>``, so the server's gate names the conversation.

The server is a llama-swap gate on a computer that sleeps: a request that cannot connect POSTs
``local_models.wake`` (at most once every 30 s) and is retried until the server answers (``WAKE_WAIT_S``). While a
request is open the proxy polls the gate (``/_llm_gate/health``, ``/running``, ``/upstream/<model>/slots``) about once
a second and reports what the conversation's turn waits on through *on_status* (``LiveTurn.status``, the protocol's
``turn_status``): waking the computer, queued behind another client, loading the model, reading the prompt (with
progress), generating. ``local_models.status: false`` (a server without those endpoints) reports only the waking.

A local model can stay silent far longer than a cloud one (waking the computer, loading the model, reading a long prompt,
writing a long tool call that the agent shows only once it is whole), so the agents' stall watchdogs ask
``progressing(conversation, within)`` before they take a silent turn for stuck: the proxy marks a conversation's open
request as making progress whenever bytes of the answer pass, the computer is being woken, the request is queued or
the model loads, or the prompt read or the tokens generated have grown since the last poll.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable
from typing import Any

import aiohttp
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from .grants import fill_references

log = logging.getLogger(__name__)

WAKE_WAIT_S = 300.0
WAKE_DEBOUNCE_S = 30.0
POLL_S = 1.0
CONNECT_TIMEOUT_S = 3.0
# Request headers not passed on: the caller's credentials and hop-by-hop ones.
_DROP_IN = {"host", "content-length", "transfer-encoding", "connection", "keep-alive", "authorization", "x-api-key",
            "accept-encoding", "x-llm-client"}
_DROP_OUT = {"content-length", "transfer-encoding", "connection", "keep-alive", "content-encoding"}

# llama-server endpoints that tokenize a request body on the HTTP thread and return {"input_tokens": N}.
# /slots exposes prompt.tokens.size() as n_prompt_tokens (only what has entered batches so far), not the full prompt.
_COUNT_PATH = {
    "v1/chat/completions": "v1/chat/completions/input_tokens",
    "chat/completions": "chat/completions/input_tokens",
    "v1/responses": "v1/responses/input_tokens",
    "responses": "responses/input_tokens",
    "v1/messages": "v1/messages/count_tokens",
}

Status = dict[str, Any]
OnStatus = Callable[[str, "Status | None"], None]

# When each conversation with an open request last saw it make progress (monotonic), for the stall watchdogs.
_PROGRESS: dict[str, float] = {}


def _progressed(conversation: str) -> None:
    _PROGRESS[conversation] = time.monotonic()


def progressing(conversation: str | None, within: float) -> bool:
    """Whether *conversation* has a local model request open that made progress in the last *within* seconds."""
    seen = _PROGRESS.get(conversation or "")
    return seen is not None and time.monotonic() - seen < within


def stall_cause(conversation: str | None) -> str:
    """How a stall watchdog names what a silent turn of *conversation* is stuck on."""
    if (conversation or "") in _PROGRESS:
        return "its local model request stopped making progress"
    return "likely stuck on a tool call or MCP child"


def client_label(conversation: str) -> str:
    """What the gate calls a conversation's requests (it keeps 40 characters)."""
    return f"claub:{conversation}"[:40]


def _token_of(request: Request) -> str:
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return request.headers.get("x-api-key", "").strip()


def describe(health: dict | None, running: list | None, slot: dict | None, label: str, model_label: str,
             rate: float | None, prompt_total: int | None = None) -> Status | None:
    """What a request labelled *label* waits on, from the gate's *health*, llama-swap's *running* models, the
    model's busy *slot* and the request's full *prompt_total* (each None when unknown). None: nothing to say."""
    if health:
        waiting = health.get("waiting_clients") or []
        current = health.get("current_client")
        if health.get("gaming_hold_seconds"):
            return {"status": "Waiting for the GPU (a game is running)", "phase": "queued", "progress": None}
        if label in waiting and current != label:
            other = "another conversation" if str(current or "").startswith("claub:") else (current or "another client")
            return {"status": f"Waiting for {other}", "phase": "queued", "progress": None}
    for model in running or ():
        if isinstance(model, dict) and model.get("state") in ("starting", "loading"):
            return {"status": f"Loading {model_label}", "phase": "loading", "progress": None}
    if slot and slot.get("is_processing"):
        decoded = ((slot.get("next_token") or [{}])[0] or {}).get("n_decoded") or 0
        if decoded <= 0:
            done = int(slot.get("n_prompt_tokens_processed") or 0) + int(slot.get("n_prompt_tokens_cache") or 0)
            if prompt_total and prompt_total > 0:
                done = min(done, prompt_total)
                return {"status": f"Reading the prompt · {done:,} / {prompt_total:,}", "phase": "prompt",
                        "progress": round(done / prompt_total, 3)}
            if done > 0 or int(slot.get("n_prompt_tokens") or 0) > 0:
                text = f"Reading the prompt · {done:,} tokens" if done > 0 else "Reading the prompt"
                return {"status": text, "phase": "prompt", "progress": None}
        if decoded > 0:
            speed = f" · {rate:.0f} tok/s" if rate else ""
            return {"status": f"Generating · {decoded:,} tokens{speed}", "phase": "generating", "progress": None}
    return None


class LocalModelProxy:
    """``/llm/{conversation}/{path}`` (see the module)."""

    def __init__(self, local: Callable[[], dict | None], token_of: Callable[[str], str | None],
                 on_status: OnStatus) -> None:
        # Read at each request: the instance's ``local_models`` (None: none) and a conversation's harness token.
        self.local, self.token_of, self.on_status = local, token_of, on_status
        self._session: aiohttp.ClientSession | None = None
        self._last_wake = 0.0
        # Open requests per conversation: the status goes when its last one ends.
        self._open: dict[str, int] = {}

    def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(auto_decompress=True)
        return self._session

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()

    def _status(self, conversation: str, status: Status | None) -> None:
        try:
            self.on_status(conversation, status)
        except Exception:
            log.exception("Could not report a local model's status for %s", conversation)

    async def _wake(self, wake: str | None, conversation: str) -> None:
        if not wake or time.monotonic() - self._last_wake < WAKE_DEBOUNCE_S:
            return
        self._last_wake = time.monotonic()
        try:
            async with self._http().post(wake, json={"reason": client_label(conversation)},
                                         timeout=aiohttp.ClientTimeout(total=10)) as r:
                log.info("Woke the local model server for %s (HTTP %s)", conversation, r.status)
        except Exception as exc:
            log.warning("The local model server's wake call failed: %r", exc)

    async def endpoint(self, request: Request) -> Response:
        conversation = request.path_params["conversation"]
        expected = self.token_of(conversation)
        if expected is None or not hmac.compare_digest(_token_of(request).encode(), expected.encode()):
            return JSONResponse({"error": {"message": "unknown conversation or wrong token"}}, status_code=401)
        local = self.local()
        if not local:
            return JSONResponse({"error": {"message": "this instance has no local_models"}}, status_code=404)
        key = fill_references(local["key"], os.environ, "local_models")
        wake = fill_references(local.get("wake"), os.environ, "local_models") if local.get("wake") else None
        body = await request.body()
        try:
            parsed = json.loads(body or b"{}")
            model = str(parsed.get("model") or "") if isinstance(parsed, dict) else ""
        except (ValueError, AttributeError):
            parsed = None
            model = ""
        count_path = _COUNT_PATH.get(request.path_params["path"].strip("/")) \
            if request.method == "POST" and isinstance(parsed, dict) else None
        # Drop "model" so a gate sitting in front of llama-swap skips slot-restore prep for the count-only call.
        count_body = json.dumps({k: v for k, v in parsed.items() if k != "model"}).encode() \
            if count_path else None
        label = client_label(conversation)
        headers = {k: v for k, v in request.headers.items() if k.lower() not in _DROP_IN}
        headers["Authorization"] = f"Bearer {key}"
        headers["X-LLM-Client"] = label
        url = f"{local['url']}/{request.path_params['path']}"
        if request.url.query:
            url += f"?{request.url.query}"
        model_label = ((local.get("models") or {}).get(model) or {}).get("label") or model or "the model"

        self._open[conversation] = self._open.get(conversation, 0) + 1
        _progressed(conversation)
        monitor: asyncio.Task | None = None
        upstream: aiohttp.ClientResponse | None = None
        try:
            # The gate can withhold headers through admission, loading and prompt processing.
            if local.get("status", True):
                monitor = asyncio.create_task(
                    self._watch(local, key, conversation, model, model_label, count_path, count_body))
            deadline = time.monotonic() + WAKE_WAIT_S
            while True:
                try:
                    upstream = await self._http().request(
                        request.method, url, data=body or None, headers=headers,
                        timeout=aiohttp.ClientTimeout(total=None, sock_connect=CONNECT_TIMEOUT_S, connect=None))
                    break
                except (aiohttp.ClientOSError, aiohttp.ServerDisconnectedError, asyncio.TimeoutError) as exc:
                    # A TCP relay can accept our connection, then reset it if the PC is asleep.
                    if time.monotonic() >= deadline:
                        log.warning("The local model server did not answer %s in %ss: %r", conversation,
                                    WAKE_WAIT_S, exc)
                        return JSONResponse({"error": {"message": "The local model server did not wake up."}},
                                            status_code=503)
                    self._status(conversation, {"status": "Waking the PC", "phase": "waking", "progress": None})
                    _progressed(conversation)
                    await self._wake(wake, conversation)
                    await asyncio.sleep(2)
            if monitor is None:
                self._status(conversation, None)
        except BaseException:
            self._closed(conversation, monitor)
            raise

        response_headers = {k: v for k, v in upstream.headers.items() if k.lower() not in _DROP_OUT}

        async def stream():
            try:
                async for chunk in upstream.content.iter_any():
                    _progressed(conversation)
                    yield chunk
            finally:
                upstream.release()
                self._closed(conversation, monitor)

        return StreamingResponse(stream(), status_code=upstream.status, headers=response_headers,
                                 media_type=upstream.headers.get("content-type"))

    def _closed(self, conversation: str, monitor: asyncio.Task | None) -> None:
        if monitor is not None:
            monitor.cancel()
        left = self._open.get(conversation, 1) - 1
        if left > 0:
            self._open[conversation] = left
        else:
            self._open.pop(conversation, None)
            _PROGRESS.pop(conversation, None)
            self._status(conversation, None)

    async def _get(self, url: str, key: str | None) -> Any:
        try:
            async with self._http().get(url, headers={"Authorization": f"Bearer {key}"} if key else {},
                                        timeout=aiohttp.ClientTimeout(total=2)) as r:
                if r.status != 200:
                    return None
                return await r.json(content_type=None)
        except Exception:
            return None

    async def _count_prompt(self, url: str, key: str | None, body: bytes, label: str) -> int | None:
        headers = {"Content-Type": "application/json", "X-LLM-Client": label}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        try:
            async with self._http().post(url, data=body, headers=headers,
                                         timeout=aiohttp.ClientTimeout(total=10)) as r:
                if r.status != 200:
                    return None
                data = await r.json(content_type=None)
        except Exception:
            return None
        total = data.get("input_tokens") if isinstance(data, dict) else None
        return total if isinstance(total, int) and not isinstance(total, bool) and total > 0 else None

    async def _watch(self, local: dict, key: str, conversation: str, model: str, model_label: str,
                     count_path: str | None = None, count_body: bytes | None = None) -> None:
        """Report what the open request waits on until it is cancelled (its response ended)."""
        label = client_label(conversation)
        last: tuple[float, int] | None = None
        rate: float | None = None
        seen: tuple | None = None
        prompt_total: int | None = None
        counted = False
        base = local["url"]
        while True:
            health, running = await asyncio.gather(
                self._get(f"{base}/_llm_gate/health", None),
                self._get(f"{base}/running", key),
            )
            mine = (health or {}).get("current_client") in (label, None)
            models = (running or {}).get("running") if isinstance(running, dict) else None
            matching = [m for m in models or () if m.get("model") == model]
            # An upstream request can load a model. Never initiate a load from the monitor.
            ready = any(m.get("state") == "ready" for m in matching)
            slots = None
            if model and mine and ready:
                if not counted and count_path and count_body is not None:
                    counted = True
                    body_to_count, count_body = count_body, None
                    slots, prompt_total = await asyncio.gather(
                        self._get(f"{base}/upstream/{model}/slots", key),
                        self._count_prompt(f"{base}/upstream/{model}/{count_path}", key, body_to_count, label),
                    )
                else:
                    slots = await self._get(f"{base}/upstream/{model}/slots", key)
            slot = next((s for s in slots if isinstance(s, dict) and s.get("is_processing")), None) \
                if isinstance(slots, list) and mine else None
            prompt_done: int | None = None
            if slot is not None:
                prompt_done = int(slot.get("n_prompt_tokens_processed") or 0) + int(slot.get("n_prompt_tokens_cache") or 0)
                decoded = ((slot.get("next_token") or [{}])[0] or {}).get("n_decoded") or 0
                now = time.monotonic()
                if last is not None and decoded > last[1] and now > last[0]:
                    rate = (decoded - last[1]) / (now - last[0])
                last = (now, decoded)
            status = describe(health, matching, slot, label, model_label, rate, prompt_total)
            if status is not None:
                self._status(conversation, status)
                # Waiting on the computer (queued, loading) is progress; reading and generating only when they advance.
                mark = (status["phase"], prompt_done, last[1] if last else None)
                if status["phase"] in ("queued", "loading") or mark != seen:
                    _progressed(conversation)
                seen = mark
            await asyncio.sleep(POLL_S)


__all__ = ["LocalModelProxy", "client_label", "describe", "progressing", "stall_cause"]
