"""FastMCP server that lets an agent search and read the instance's past: the ``memory`` MCP.

Served at ``/memory/mcp`` on the bot's local MCP port. The agent and the
calling conversation come from the headers Claub writes into each process's
MCP config, as for the schedules server. Search and recent cover every topic
of the instance, ranked for the calling conversation (``ArchiveRegistry.for_conversation``):
its topic first, then its ancestors, then the rest, open before closed; a
result from another topic says which.
"""
from __future__ import annotations

import asyncio
from collections.abc import Iterable
from datetime import datetime

import fastmcp
from starlette.requests import Request

from claude_assistant.archive import ArchiveRegistry, Conversation, Hit, Message
from claude_assistant.embedded_mcp import HarnessAuth

# Characters of one message shown in full (the best match, or a read).
_FULL_CHARS = 4000
_NEIGHBOUR_CHARS = 600
_PREVIEW_CHARS = 160
MAX_SEARCH_RESULTS = 10
MAX_READ_WINDOW = 20


def _when(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _cut(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[:limit].rstrip() + f" … [{len(text) - limit} more characters]"


def _one_line(text: str, limit: int) -> str:
    return _cut(" ".join(text.split()), limit)


def _describe(c: Conversation, current: str | None, here: str | None = None) -> str:
    """Conversation header: title, kind, dates, size and where to find it (and its topic, when not *here*)."""
    title = f'"{c.title}"' if c.title else "(untitled)"
    span = _when(c.started_at)
    if _when(c.updated_at)[:10] != span[:10]:
        span += f" to {_when(c.updated_at)[:10]}"
    parts = [title, c.kind, span, f"{c.message_count} messages", f"conversation {c.id}"]
    if c.thread_id:
        parts.append(f"thread <#{c.thread_id}>")
    if here is not None and c.topic_id is not None and c.topic_id != here:
        parts.append(f"topic {c.topic}")
    if c.id == current:
        parts.append("this conversation")
    return " · ".join(parts)


def _message(m: Message, limit: int) -> str:
    return f"[{_when(m.at)}] {m.role} (message {m.id}):\n{_cut(m.text, limit)}"


def _parse_day(value: str | None, field: str) -> float | None:
    if not value:
        return None
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").timestamp()
    except ValueError:
        raise ValueError(f"{field} must be a date like 2026-03-21") from None


_NOTE_CHARS = 1500


def _note(n, here: str | None, where) -> str:
    """One note hit. One of another topic shows its own file's absolute path, its topic and its text:
    the same relative path would name the caller's own file, and the caller may not be able to open it."""
    head = n.path + (f" › {n.heading}" if n.heading else "")
    if here is None or n.topic_id in (None, here):
        return f"- {head}: {_one_line(n.snippet, 300)}"
    path = where(n.topic_id, n.path) if where else None
    head = (str(path) if path else n.path) + (f" › {n.heading}" if n.heading else "")
    return (f"- {head} (topic {n.topic}; another topic's note, its text follows):\n"
            f"  {_cut(n.text or n.snippet, _NOTE_CHARS)}")


def format_search(query: str, notes, hits: list[Hit], broadened: bool, neighbours: dict[int, list[Message]],
                  current: str | None, here: str | None = None, where=None) -> str:
    if not notes and not hits:
        return (
            f"Nothing in your notes or past conversations matches {query!r}. Try other or "
            "fewer words, or recent() to browse. This covers history only: it says "
            "nothing about the current state of the world."
        )
    out: list[str] = []
    if broadened:
        out.append("No single message held every word, so these match any of them.")
    if notes:
        out.append("Memory notes:")
        out.extend(_note(n, here, where) for n in notes)
    if hits:
        if notes:
            out.append("")
        out.append("Past conversations, best match first («» marks matching words):")
        for i, hit in enumerate(hits, 1):
            out.append(f"{i}. {_describe(hit.conversation, current, here)}")
            if i == 1:
                around = neighbours.get(hit.message.id, [])
                for m in around:
                    if m.id < hit.message.id:
                        out.append(_message(m, _NEIGHBOUR_CHARS))
                out.append(_message(hit.message, _FULL_CHARS))
                for m in around:
                    if m.id > hit.message.id:
                        out.append(_message(m, _NEIGHBOUR_CHARS))
            else:
                out.append(f"   [{_when(hit.message.at)}] {hit.message.role} (message {hit.message.id}): "
                           f"{_one_line(hit.snippet, 400)}")
        out.append(
            "\nTo see more of one, call read(conversation=..., around=<message>). A thread "
            "written as <#id> becomes a link when you post it."
        )
    return "\n".join(out)


def format_read(c: Conversation, messages: list[Message], around: int | None, window: int,
                current: str | None, here: str | None = None) -> str:
    out = [_describe(c, current, here)]
    total = len(messages)
    if around is not None:
        index = next((i for i, m in enumerate(messages) if m.id >= around), total - 1)
        start, end = max(index - window, 0), min(index + window + 1, total)
        shown = messages[start:end]
        if start:
            out.append(f"({start} earlier messages; read around message {shown[0].id} for more)")
        out.extend(_message(m, _FULL_CHARS) for m in shown)
        if end < total:
            out.append(f"({total - end} later messages; read around message {shown[-1].id} for more)")
    elif total > 2 * window:
        out.extend(_message(m, _FULL_CHARS) for m in messages[:window])
        out.append(f"({total - 2 * window} messages in between; read around message "
                   f"{messages[window].id} to see them)")
        out.extend(_message(m, _FULL_CHARS) for m in messages[-window:])
    else:
        out.extend(_message(m, _FULL_CHARS) for m in messages)
    return "\n\n".join(out)


def format_recent(conversations: list[Conversation], current: str | None, here: str | None = None) -> str:
    if not conversations:
        return "No conversations recorded yet."
    out = ["Recent conversations, this topic's first, newest first:"]
    for c in conversations:
        out.append(f"- {_describe(c, current, here)}")
        if c.preview:
            out.append(f"  {_one_line(c.preview, _PREVIEW_CHARS)}")
    return "\n".join(out)


def create_memory_server(
    archives: ArchiveRegistry,
    layout,
    agents: Iterable[str],
    *,
    auth: HarnessAuth,
) -> fastmcp.FastMCP:
    """Serve ``search``, ``read`` and ``recent`` over every topic, ranked for the calling conversation.

    The caller is the agent and conversation in the request's headers
    (``HarnessAuth.caller``), so results from that conversation are marked
    as this one; a call without them is refused.
    """
    # A live container (``AgentRuntime.known``): a topic made while the bot runs is known at once.
    known = agents
    mcp = fastmcp.FastMCP(name="claub-memory")

    @mcp.tool()
    async def search(
        query: str,
        limit: int = 5,
        after: str | None = None,
        before: str | None = None,
        request: Request = fastmcp.server.dependencies.CurrentRequest(),  # type: ignore[assignment]
    ) -> str:
        """Search the memory notes and every past conversation, this topic's first.

        Use it whenever the user refers to something from before ("what did we
        decide about X", "the place you found last month"), and before saying
        you don't know something they told you. Conversations include chats,
        voice calls, messages from other agents and Home Assistant, and your
        scheduled and heartbeat wake-ups. Tool calls and their output are not
        kept, only what was said.

        Matching is by keywords with word stemming, so use the distinctive
        words likely to appear (names, places, products), not a whole
        question. Every word must match; if none match at all, any word is
        enough. Put an exact phrase in double quotes.

        This is history, not the present: when the user points you at a live
        source, check that, and never conclude something doesn't exist only
        because your history lacks it.

        Args:
            query: Keywords or "quoted phrases".
            limit: Conversations to return (1-10, default 5). The best match
                comes with the messages around it; for the rest, call read.
            after: Only messages on or after this date (YYYY-MM-DD).
            before: Only messages before this date (YYYY-MM-DD).
        """
        agent, current = auth.caller(request, known)
        archive = archives.for_conversation(agent, current)
        # Fresh notes (one written just before is found), read off the event loop: the store's lock serializes it.
        await asyncio.to_thread(archives.sync_notes, layout, sorted(known))
        limit = min(max(int(limit), 1), MAX_SEARCH_RESULTS)
        result = archive.search(
            query, limit=limit,
            after=_parse_day(after, "after"), before=_parse_day(before, "before"),
        )
        neighbours: dict[int, list[Message]] = {}
        if result.hits:
            best = result.hits[0].message
            messages = archive.messages(best.conversation)
            index = next(i for i, m in enumerate(messages) if m.id == best.id)
            neighbours[best.id] = messages[max(index - 1, 0):index] + messages[index + 1:index + 2]
        return format_search(
            query, result.notes, result.hits, result.broadened, neighbours, current, archive.topic_id,
            lambda topic_id, path: archives.note_path(layout, topic_id, path),
        )

    @mcp.tool()
    async def read(
        conversation: str,
        around: int | None = None,
        window: int = 6,
        request: Request = fastmcp.server.dependencies.CurrentRequest(),  # type: ignore[assignment]
    ) -> str:
        """Read one of your past conversations, as search or recent listed it.

        Args:
            conversation: The conversation ID from search or recent (like
                c_01JD…). A Discord thread ID or <#thread> works too.
            around: A message number to center on, from search or an earlier
                read. Without it you get the start and end of the conversation,
                or all of it when it is short.
            window: Messages to show on each side (1-20, default 6).
        """
        agent, current = auth.caller(request, known)
        archive = archives.for_conversation(agent, current)
        found = archive.conversation(conversation.strip().removeprefix("<#").removesuffix(">"))
        if found is None or found.kind == "memory":
            return f"No conversation {conversation!r}. Use the ID that search or recent shows."
        window = min(max(int(window), 1), MAX_READ_WINDOW)
        return format_read(found, archive.messages(found.id), around, window, current, archive.topic_id)

    @mcp.tool()
    async def recent(
        limit: int = 10,
        request: Request = fastmcp.server.dependencies.CurrentRequest(),  # type: ignore[assignment]
    ) -> str:
        """List the most recent conversations, this topic's first, then newest first, with how each began.

        Args:
            limit: How many to list (1-30, default 10).
        """
        agent, current = auth.caller(request, known)
        limit = min(max(int(limit), 1), 30)
        archive = archives.for_conversation(agent, current)
        return format_recent(archive.recent(limit), current, archive.topic_id)

    return mcp
