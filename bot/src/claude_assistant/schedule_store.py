"""The agents' schedules, by agent name, over the store (``store.schedules``).

Entries keep the shape agents see through ``list_schedules``:
``{"id", "cron", "prompt", "one_shot"}``. Only ``active`` schedules are
listed; a one-shot that fired is ``done`` and one missed while the bot was
down is ``missed`` until its agent is told (``missed``, ``mark_reported``).
Mutations from the schedules MCP run under ``lock`` so a check and the write
after it are not interleaved with another request's.
"""
from __future__ import annotations

import asyncio
import time

from claude_assistant.cron_compat import next_fire_ts
from claude_assistant.store import Schedule, Store


def entry(s: Schedule, topic: str | None = None) -> dict:
    """A schedule as agents see it; *topic* names a child topic it belongs to."""
    out = {"id": s.id, "cron": s.cron, "prompt": s.prompt, "one_shot": s.one_shot}
    if topic is not None:
        out["topic"] = topic
    return out


class ScheduleStore:
    def __init__(self, store: Store) -> None:
        self.store = store
        self.lock = asyncio.Lock()

    def _topic(self, agent: str) -> str:
        return self.store.topics.id_of(agent)

    def agent_of(self, s: Schedule) -> str | None:
        return self.store.topics.agent_of(s.topic_id)

    def _subtree(self, agent: str) -> list[str]:
        """The agent's top-level topic and every topic below it."""
        topic = self.store.topics.by_agent(agent)
        return [] if topic is None else self.store.topics.subtree(topic.id)

    def list(self, agent: str) -> list[dict]:
        """The agent's active schedules, its child topics' too (each naming its topic)."""
        top = self.store.topics.by_agent(agent)
        out: list[dict] = []
        for topic_id in self._subtree(agent):
            title = None if topic_id == top.id else self.store.topics.get(topic_id).title
            out += [entry(s, title) for s in self.store.schedules.list(topic_id=topic_id)]
        return out

    def topic_for(self, agent: str, conversation: str | None, ref: str | None) -> str:
        """The topic a new schedule goes in: *ref* (id, title or folder of one of the agent's open topics),
        else the calling conversation's topic, else the agent's top-level one. ValueError for a bad *ref*."""
        if ref:
            topic = self.store.topics.find(ref)
            if topic is None or self.store.topics.agent_of(topic.id) != agent:
                raise ValueError(f"no topic {ref!r} of yours (give an id or title from list_topics)")
            if topic.state != "open":
                raise ValueError(f"the topic {topic.title!r} is closed")
            return topic.id
        current = self.store.conversations.get(conversation) if conversation else None
        if current is not None and self.store.topics.agent_of(current.topic_id) == agent:
            topic = self.store.topics.get(current.topic_id)
            if topic is not None and topic.state == "open":
                return topic.id
        return self._topic(agent)

    def all(self) -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = {}
        for s in self.store.schedules.list():
            agent = self.agent_of(s)
            if agent is not None:
                out.setdefault(agent, []).append(entry(s))
        return out

    def create(
        self, agent: str, *, cron: str, prompt: str, one_shot: bool, skip_chance: float = 0.0,
        now: float | None = None, conversation: str | None = None, topic_id: str | None = None,
    ) -> dict:
        """A new active schedule. A one-shot's ``fire_at`` is its cron's next time from now (absolute).

        *conversation* is the one that created it: ``created_by``, and its
        ``conversation_id`` when the store has it (the debug CLI's ``debug``
        is no conversation there). Without one, it was the agent.
        """
        now = time.time() if now is None else now
        fire_at = next_fire_ts(cron, now) if one_shot else None
        known = conversation is not None and self.store.conversations.get(conversation) is not None
        s = self.store.schedules.create(
            topic_id or self._topic(agent), kind="once" if one_shot else "cron", cron=cron, prompt=prompt, fire_at=fire_at,
            skip_chance=0.0 if one_shot else skip_chance, created_by=conversation or "agent",
            conversation_id=conversation if known else None,
        )
        return entry(s, None if s.topic_id == self._topic(agent) else self.store.topics.get(s.topic_id).title)

    def delete(self, agent: str, entry_id: str) -> bool:
        s = self.store.schedules.get(entry_id)
        if s is None or s.state != "active" or self.agent_of(s) != agent:
            return False
        return self.store.schedules.delete(entry_id)

    def missed(self, agent: str) -> list[Schedule]:
        """The agent's one-shots (its child topics' too) that were missed and not yet reported to it."""
        return [s for topic_id in self._subtree(agent) for s in self.store.schedules.list(topic_id=topic_id, states=("missed",))]

    def mark_reported(self, schedule_ids: list[str]) -> None:
        """The agent was told about these missed one-shots: they are done."""
        for schedule_id in schedule_ids:
            self.store.schedules.set_state(schedule_id, "done")
