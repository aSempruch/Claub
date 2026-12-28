"""The ``topics`` harness server: an agent sees its topic's place in the tree and makes children of it.

Built in like ``schedules`` and ``memory``: each process gets its entry,
naming its conversation (``HarnessAuth.caller``). The calling
conversation's topic is "this topic". The agent may create child topics of
it (they inherit its settings and grants, so nothing is gained) and rename
those children; it cannot move, close or regrant anything. Changes are
logged as ``agent:<conversation>``. It also keeps an ephemeral conversation
(``keep_conversation``, ``AgentRuntime.keep``).
"""
from __future__ import annotations

import json
import logging
from collections.abc import Iterable

import fastmcp
from starlette.requests import Request

from claude_assistant.embedded_mcp import HarnessAuth
from claude_assistant.store.topics import Topic, TopicError
from claude_assistant.thread_titles import MAX_TITLE_CHARS

log = logging.getLogger(__name__)

# What ``keep_conversation`` answers: the topic's own instructions are for quick commands (short, spoken replies).
KEPT = (
    "Kept: the user is notified of your replies here and can come back to them. Speed no longer matters. For research "
    "or a comparison, look in several sources and check what the answer depends on; for an errand, get the details "
    "right and carry it through. The reply is read, not only heard: give it the length and formatting it needs."
)


def _describe(runtime, agent: str, topic: Topic) -> dict:
    out = {"id": topic.id, "title": topic.title, "folder": str(runtime.topic_folder(agent, topic))}
    if topic.state != "open":
        out["state"] = topic.state
    return out


def create_topics_server(runtime, agents: Iterable[str], *, auth: HarnessAuth) -> fastmcp.FastMCP:
    """Serve ``list_topics``, ``create_topic`` and ``rename_topic`` for the calling conversation's topic."""
    # A live container (``AgentRuntime.known``): a topic made while the bot runs is known at once.
    known = agents
    mcp = fastmcp.FastMCP(name="claub-topics")

    def this_topic(request: Request) -> tuple[str, str, Topic]:
        agent, conversation = auth.caller(request, known)
        return agent, conversation, runtime.conversation_topic(agent, conversation)

    @mcp.tool()
    async def list_topics(request: Request = fastmcp.server.dependencies.CurrentRequest()) -> str:  # type: ignore[assignment]
        """Where this conversation sits in the topic tree: its topic, the topics above it, and its children.

        Each has an id, a title and a folder (inside your workspace) for its
        files, its TOPIC.md and its memory/ notes.
        """
        try:
            agent, _, topic = this_topic(request)
        except ValueError as exc:
            return f"Error: {exc}"
        store = runtime.store
        chain = store.topics.chain(topic.id)[1:]
        return json.dumps({
            "this": _describe(runtime, agent, topic),
            "chain": [_describe(runtime, agent, t) for t in chain],
            "children": [_describe(runtime, agent, t) for t in store.topics.children(topic.id)],
        })

    @mcp.tool()
    async def create_topic(
        title: str,
        request: Request = fastmcp.server.dependencies.CurrentRequest(),  # type: ignore[assignment]
    ) -> str:
        """Make a child topic of this conversation's topic, for a strand of work that deserves its own place.

        It inherits this topic's settings and connections, and gets a
        folder of its own (returned) for its files, TOPIC.md and memory/
        notes. This conversation stays where it is: say so when you suggest
        continuing the work in the new topic.

        Args:
            title: A short name for the topic.
        """
        try:
            agent, conversation, topic = this_topic(request)
            child = runtime.store.topics.create_child(topic.id, title, actor=f"agent:{conversation}")
        except (ValueError, TopicError) as exc:
            return f"Error: {exc}"
        folder = runtime.topic_folder(agent, child)
        folder.mkdir(parents=True, exist_ok=True)
        log.info("%s made topic %s (%s) under %s", conversation, child.id, child.title, topic.id)
        return json.dumps(_describe(runtime, agent, child))

    @mcp.tool()
    async def rename_topic(
        topic_id: str,
        title: str,
        request: Request = fastmcp.server.dependencies.CurrentRequest(),  # type: ignore[assignment]
    ) -> str:
        """Rename a child of this conversation's topic (its folder keeps its name, so paths stay valid).

        Args:
            topic_id: The child's id, from list_topics or create_topic.
            title: Its new title.
        """
        try:
            _, conversation, topic = this_topic(request)
            child = runtime.store.topics.get(topic_id)
            if child is None or child.parent_id != topic.id:
                return f"Error: {topic_id!r} is not a child of this conversation's topic"
            renamed = runtime.store.topics.rename(child.id, title, actor=f"agent:{conversation}")
        except (ValueError, TopicError) as exc:
            return f"Error: {exc}"
        return f"Renamed {renamed.id} to {renamed.title!r}"

    @mcp.tool()
    async def keep_conversation(
        title: str,
        request: Request = fastmcp.server.dependencies.CurrentRequest(),  # type: ignore[assignment]
    ) -> str:
        """Make this quick conversation an ordinary one: it shows in Recent, its replies notify the user, and it is
        not deleted. For something they will come back to, not for a command or a quick question. Only where your
        instructions say conversations are quick ones.

        Args:
            title: What it is about, in two to four words.
        """
        title = " ".join((title or "").split())[:MAX_TITLE_CHARS]
        if not title:
            return "Error: title: say what it is about"
        try:
            agent, conversation = auth.caller(request, known)
        except ValueError as exc:
            return f"Error: {exc}"
        return KEPT if await runtime.keep(agent, conversation, title) else "It is an ordinary conversation already."

    return mcp
