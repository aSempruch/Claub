"""Embeds: a topic's conversations inside another app of the owner's, an *embedding app* (``claub.yaml`` ``embeds``).

An embed is config: its name, the topic its conversations are made in, and two optional endpoints of the app.
A conversation is the embed's when it has a connector link named after it, whose external id is the app's key
for the object the conversation is about (``app_v2/embeds.py`` finds or makes it).

- **Context before every turn** (``Embeds.context``): ``AgentRuntime._turn_on`` asks each linked embed with a
  ``context`` endpoint, whatever started the turn, and puts the answer before the message the agent receives,
  after the turn header, never in what the conversation records as said. A failure or a timeout is one line
  saying so, and the turn goes on.
- **Replies after every turn** (``Embeds.replied``): each turn that ends with a reply is posted to the
  ``replies`` endpoint in the background, retried twice, a last failure logged.

Both requests carry ``auto``: true when the turn was started through the embed's own messages route (its message's
source is ``embed``). Header values' ``${VAR}`` references are filled from the environment at each request, as MCP
servers' headers are (``grants.fill_references``).
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import aiohttp

from claude_assistant.file_sender import extract_files
from claude_assistant.grants import fill_references
from claude_assistant.reply_summary import split_summary

log = logging.getLogger(__name__)

# The source of a message sent through an embed's messages route (protocol ``MessageSource``).
EMBED_SOURCE = "embed"
# The most of an app's context a turn takes (UTF-8 bytes); the rest is cut.
CONTEXT_MAX_BYTES = 64 * 1024
# A reply post is tried once and then this many times more, this long apart (doubling).
REPLY_RETRIES = 2
RETRY_DELAY_S = 2.0


class _Unavailable(Exception):
    """An endpoint did not answer usefully; the message is the reason, short and without the URL."""


class Embeds:
    """The instance's embeds (``AssistantConfig.embeds``) and their requests to the embedding apps."""

    def __init__(self, embeds: Mapping[str, dict], store: Any, *, environ: Mapping[str, str] | None = None) -> None:
        self._embeds = dict(embeds)
        self.store = store
        self._environ = environ
        # The reply posts under way, kept until done.
        self._tasks: set[asyncio.Task] = set()

    def get(self, name: str) -> dict | None:
        return self._embeds.get(name)

    def listing(self) -> list[dict]:
        """``GET /embeds``: each embed's name and topic, by name."""
        return [{"name": name, "topic_id": spec["topic"]} for name, spec in sorted(self._embeds.items())]

    def _linked(self, conv: str, hook: str) -> list[tuple[str, str, dict]]:
        """(embed, key, endpoint) of each embed *conv* is linked to that has *hook* (``context``, ``replies``)."""
        if not self._embeds:
            return []
        return [(name, key, self._embeds[name][hook]) for name, key in self.store.conversations.links(conv).items()
                if name in self._embeds and self._embeds[name].get(hook)]

    # --- Context ---

    def asks(self, conv: str) -> bool:
        """Whether a turn in *conv* asks an embedding app for context."""
        return bool(self._linked(conv, "context"))

    async def context(self, conv: str, text: str, *, auto: bool) -> str:
        """What goes before *text* (the message about to be sent) in *conv*: a block per linked embed with a context
        endpoint, each ending in a blank line; "" for none. Never raises: a failure is a line naming it."""
        linked = self._linked(conv, "context")
        if not linked:
            return ""
        conversation = self.store.conversations.get(conv)
        topic_id = conversation.topic_id if conversation is not None else None
        first = not self.store.turns.replied_in_generation(conv)
        blocks = await asyncio.gather(*(
            self._context_block(name, endpoint, {"conversation_id": conv, "topic_id": topic_id, "key": key,
                                                 "text": text, "first": first, "auto": auto})
            for name, key, endpoint in linked))
        return "".join(blocks)

    async def _context_block(self, name: str, endpoint: dict, payload: dict) -> str:
        try:
            answer = await self._post(name, endpoint, payload, read=True)
            if not isinstance(answer, dict) or not isinstance(answer.get("context", 0), (str, type(None))):
                raise _Unavailable("its answer has no context string")
            context = answer["context"]
        except _Unavailable as exc:
            log.warning("Embed %s: no context for conversation %s (%s)", name, payload["conversation_id"], exc)
            return f"[context from {name} unavailable: {exc}]\n\n"
        except Exception:  # noqa: BLE001 (whatever went wrong, the turn goes on)
            log.exception("Embed %s: asking for the context of conversation %s failed", name, payload["conversation_id"])
            return f"[context from {name} unavailable: Claub could not ask for it]\n\n"
        if not context or not context.strip():
            return ""
        return f"[context from {name} — fresh this turn; not written by the user]\n{_cut(context)}\n[/context]\n\n"

    # --- Replies ---

    def replied(self, conv: str, message_id: int | None, reply: str, *, auto: bool, roots: Sequence[Path]) -> None:
        """A turn in *conv* ended with *reply* (recorded as message *message_id*; the runtime took out its quiet
        markers): post it, as clients show it, to each linked embed's replies endpoint, in the background."""
        linked = self._linked(conv, "replies")
        if not linked:
            return
        text = _shown(reply, roots)
        if not text:
            return
        for name, key, endpoint in linked:
            payload = {"conversation_id": conv, "key": key,
                       "message_id": None if message_id is None else f"m_{message_id}", "text": text, "auto": auto}
            task = asyncio.create_task(self._deliver(name, endpoint, payload))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _deliver(self, name: str, endpoint: dict, payload: dict) -> None:
        delay = RETRY_DELAY_S
        for attempt in range(REPLY_RETRIES + 1):
            try:
                await self._post(name, endpoint, payload, read=False)
                return
            except _Unavailable as exc:
                if attempt == REPLY_RETRIES:
                    log.warning("Embed %s: Could not post the reply %s of conversation %s after %d tries (%s)",
                                name, payload["message_id"], payload["conversation_id"], attempt + 1, exc)
                    return
            await asyncio.sleep(delay)
            delay *= 2

    async def close(self) -> None:
        """Stop the reply posts still under way (at shutdown)."""
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # --- HTTP ---

    async def _post(self, name: str, endpoint: dict, payload: dict, *, read: bool) -> Any:
        """POST *payload* as JSON to *endpoint*; its JSON answer when *read* (None when it is not JSON).
        ``_Unavailable`` for no answer in time, a failed connection or a status that is not 2xx."""
        environ = os.environ if self._environ is None else self._environ
        headers = fill_references(endpoint.get("headers") or {}, environ, f"embeds.{name}")
        timeout = float(endpoint["timeout"])
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as http:
                async with http.post(endpoint["url"], json=payload, headers=headers) as response:
                    if not 200 <= response.status < 300:
                        raise _Unavailable(f"HTTP {response.status}")
                    if not read:
                        return None
                    try:
                        return await response.json(content_type=None)
                    except ValueError:
                        return None
        except TimeoutError:
            raise _Unavailable(f"no answer within {timeout:g} s") from None
        except aiohttp.ClientError as exc:
            raise _Unavailable(type(exc).__name__) from None


# The blocks ``Embeds.context`` puts before a message: a context block, or the line saying it is unavailable.
_BLOCKS = re.compile(r"(?:\[context from [^\n]*\]\n(?:.*?\n\[/context\]\n)?\n)+", re.DOTALL)


def without_context(content: str) -> str:
    """*content* without the embedding apps' context blocks at its start (the scripted agent echoes the rest)."""
    match = _BLOCKS.match(content)
    return content[match.end():] if match else content


def _cut(context: str) -> str:
    """*context* within ``CONTEXT_MAX_BYTES`` of UTF-8, saying so when cut."""
    data = context.encode()
    if len(data) <= CONTEXT_MAX_BYTES:
        return context
    return data[:CONTEXT_MAX_BYTES].decode(errors="ignore").rstrip() + "\n[cut at 64 KB]"


def _shown(reply: str, roots: Sequence[Path]) -> str:
    """A reply as clients show it: no file markers or summary block."""
    text, _ = extract_files(reply, roots)
    return split_summary(text)[1].strip()
