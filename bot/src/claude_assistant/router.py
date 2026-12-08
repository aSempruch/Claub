from __future__ import annotations

from collections.abc import Container

from claude_assistant.store import Store


class Router:
    """Discord channel → agent, through the channel's link to the agent's top-level topic in the store."""

    def __init__(self, store: Store, agents: Container[str]) -> None:
        self._store = store
        self._agents = agents

    def route(self, channel_id: str) -> str | None:
        """The agent whose topic the channel is linked to, or None if unrecognized (or not configured here)."""
        topic = self._store.topics.by_link("discord", str(channel_id))
        agent = self._store.topics.agent_of(topic.id) if topic is not None else None
        return agent if agent in self._agents else None
