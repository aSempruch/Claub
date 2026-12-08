"""The record of what fired, by agent name, over the store (``store.firings``).

Entries keep the shape the density check and the heartbeat read:
``{"agent", "schedule_id", "cron", "prompt", "one_shot", "skipped", "kind",
"fired_at"}`` with ``fired_at`` a naive local ISO time (the firing's start)
and ``kind`` ``schedule`` or ``heartbeat`` (chain wakes are ``heartbeat``
with ``schedule_id`` ``chain``, as before). A schedule firing counts once it
has started, unless it was skipped, missed or failed.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime

from claude_assistant.store import Firing, Store

log = logging.getLogger(__name__)

FIRING_HISTORY_RETENTION_DAYS = 30
CHAIN_WAKE_ID = "chain"
# Outcomes of firings that did not happen (they are kept, but count for nothing).
NOT_FIRED = ("skipped", "missed", "failed", "interrupted", "cancelled")


class FiringHistory:
    def __init__(self, store: Store, retention_days: int = FIRING_HISTORY_RETENTION_DAYS) -> None:
        self.store = store
        self._retention_days = retention_days

    @staticmethod
    def _entry(f: Firing, agent: str | None) -> dict | None:
        if agent is None:
            return None
        return {
            "agent": agent,
            "schedule_id": f.schedule_id,
            "cron": f.cron or "",
            "prompt": f.prompt if f.prompt is not None else (f.reason or ""),
            "one_shot": bool(f.one_shot),
            "skipped": f.outcome in NOT_FIRED,
            "kind": "schedule" if f.lane == "schedule" else "heartbeat",
            "fired_at": datetime.fromtimestamp(f.started_at).isoformat(),
        }

    def _agents(self) -> dict[str, str | None]:
        """Each topic's agent (``Topics.agent_of``: its own label, else its nearest labelled ancestor's), from one
        read of the tree."""
        topics = {t.id: t for t in self.store.topics.all()}
        agents: dict[str, str | None] = {}

        def of(topic_id: str | None, depth: int = 0) -> str | None:
            if topic_id is None or topic_id not in topics or depth > 1000:
                return None
            if topic_id not in agents:
                topic = topics[topic_id]
                agents[topic_id] = topic.agent if topic.agent is not None else of(topic.parent_id, depth + 1)
            return agents[topic_id]

        for topic_id in topics:
            of(topic_id)
        return agents

    def _entries(self, days: float, agent: str | None = None) -> list[dict]:
        """The firings of the last *days* (of *agent* only, in one query, when given)."""
        cutoff = time.time() - days * 86400
        if agent is not None:
            firings = self.store.firings.since(cutoff, agent=agent)
            return [e for e in (self._entry(f, agent) for f in firings) if e is not None]
        firings = self.store.firings.since(cutoff)
        agents = self._agents() if firings else {}
        return [e for e in (self._entry(f, agents.get(f.topic_id)) for f in firings) if e is not None]

    def record(
        self, agent: str, schedule_id: str, cron: str, prompt: str, one_shot: bool, skipped: bool = False,
        kind: str = "schedule", fired_at: datetime | None = None,
    ) -> None:
        """Record a firing that is over at once (a heartbeat wake, a skip); prune past the retention window.

        *fired_at* (naive local, default now) is for firings recorded after the fact.
        """
        now = time.time() if fired_at is None else fired_at.timestamp()
        lane = "schedule" if kind == "schedule" else ("chain" if schedule_id == CHAIN_WAKE_ID else "heartbeat")
        self.store.firings.start(
            lane=lane, topic_id=self.store.topics.id_of(agent), schedule_id=schedule_id, cron=cron or None,
            prompt=prompt, one_shot=one_shot, reason=None if lane == "schedule" else prompt, started_at=now,
            ended_at=now, outcome="skipped" if skipped else "fired",
        )
        self.prune()

    def prune(self) -> None:
        self.store.firings.prune(time.time() - self._retention_days * 86400)

    def recent(self, days: int = 7) -> list[dict]:
        """Firings from the last N days."""
        return self._entries(days)

    def count_recent_kind(self, agent: str, kind: str, hours: int) -> int:
        """Firings of *kind* that happened for *agent* within the last *hours*."""
        return sum(1 for e in self._entries(hours / 24, agent) if e["kind"] == kind and not e["skipped"])

    def recent_for_agent(self, agent: str, days: int = 7, kind: str = "schedule") -> list[dict]:
        """Firings of *kind* that happened for *agent* in the last N days."""
        return [e for e in self._entries(days, agent) if e["kind"] == kind and not e["skipped"]]

    def all(self) -> list[dict]:
        """Every retained firing."""
        return self._entries(self._retention_days)
