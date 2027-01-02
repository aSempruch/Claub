"""Protocol v2's wire shapes, built from the store (``protocol/v2/schema.json`` is the contract).

Everything a client sees is serialised here from stored facts when it is
read (plan step 4, decision 2): a topic's ``resolved`` settings and avatar,
a conversation's topic path, attention, bucket and last message. The schema
is strict, so every field is always present and nothing extra is sent.

Ids on the wire (decision 11): topics and conversations by their core ids,
a message as ``m_<messages.id>`` (its ``order`` is that id), a turn as
``u_<turns.id>``.
"""
from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from starlette.responses import JSONResponse

from claude_assistant import icons
from claude_assistant.config import default_voice_model
from claude_assistant.machines import is_private
from claude_assistant.model_catalog import DEFAULT_PINNED_MODELS
from claude_assistant.providers import backend_of
from claude_assistant.schedule_words import summary as schedule_summary
from claude_assistant.store import Store
from claude_assistant.store.continuations import Continuation
from claude_assistant.store.conversations import Conversation, pinned_ids
from claude_assistant.store.derive import Derived, Facts
from claude_assistant.store.feed import FeedRow
from claude_assistant.store.messages import Message
from claude_assistant.store.schedules import Firing, Schedule
from claude_assistant.store.topics import PALETTE, Sourced, Topic, machine_mcp_names, resolve_sourced
from claude_assistant.subagents import card_json

API = "/app/v2"
PROTOCOL = {"major": 2, "minor": 56}
# Upload limits (the app connector enforces them).
LIMITS = {"upload_bytes": 20 * 1024 * 1024, "message_files": 100, "message_bytes": 100 * 20 * 1024 * 1024}
# Origins on the wire; the store's ``agent`` and ``api`` (old archives) show as chat.
ORIGINS = ("chat", "quick", "voice", "schedule", "heartbeat", "reminder", "system")
RUN_STATES = ("idle", "queued", "running")
DEFAULT_TITLE = "New conversation"
DEFAULT_CEILING = "nag"


class BadRequest(Exception):
    """A refused request of either protocol (its status, code and message); the routes answer it with ``error``."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def error(status: int, code: str, message: str, details: dict | None = None) -> JSONResponse:
    """The error body of spec section 13."""
    body: dict[str, Any] = {"error": code, "message": message}
    if details is not None:
        body["details"] = details
    return JSONResponse(body, status_code=status)


def _subagent_json(m: Message) -> dict | None:
    """A ``subagent`` notice's card (2.35); None on every other message."""
    if m.notice != "subagent" or not m.subagent:
        return None
    try:
        card = json.loads(m.subagent)
    except ValueError:
        return None
    return card_json(card) if isinstance(card, dict) and isinstance(card.get("id"), str) else None


def _secret_json(m: Message) -> dict | None:
    """A ``secret`` notice's ``SecretRequest`` (2.18); None on every other message."""
    if m.notice != "secret" or not m.secret:
        return None
    try:
        s = json.loads(m.secret)
        wire = {"id": str(s["id"]), "label": str(s["label"]), "reason": str(s.get("reason") or ""),
                "state": str(s["state"]), "expires_at": float(s["expires_at"])}
        # What an app encrypts the answer with (2.54), only while the request waits.
        return {**wire, "seal": s["seal"]} if s.get("seal") else wire
    except (ValueError, KeyError, TypeError):
        return None


def message_wire_id(message_id: int) -> str:
    return f"m_{message_id}"


def parse_message_id(wire: str) -> int | None:
    """``m_<n>`` to n; None for anything else."""
    if not isinstance(wire, str) or not wire.startswith("m_") or not wire[2:].isdigit():
        return None
    return int(wire[2:])


def turn_wire_id(turn_id: int | None) -> str | None:
    return None if turn_id is None else f"u_{turn_id}"


@dataclass
class Tree:
    """The topics as read once for one answer, and what is resolved from them."""

    topics: dict[str, Topic]
    defaults: dict[str, Any]
    # Each topic's (``older``, ``trashed``) conversation counts, counted once for the answer.
    counts: dict[str, tuple[int, int]] = field(default_factory=dict)
    # The user's own MCP servers (``Topics.reported``): granted whole where no topic narrows them.
    reported: frozenset[str] = frozenset()
    # claub.yaml's machines: a private one's calls never default to a cloud voice model.
    machines: dict[str, dict] = field(default_factory=dict)
    _resolved: dict[str, dict[str, Sourced]] = field(default_factory=dict)

    def chain(self, topic_id: str) -> list[Topic]:
        out: list[Topic] = []
        current: str | None = topic_id
        while current is not None and current in self.topics and len(out) < 1000:
            out.append(self.topics[current])
            current = self.topics[current].parent_id
        return out[::-1]

    def resolved(self, topic_id: str) -> dict[str, Sourced]:
        if topic_id not in self._resolved:
            chain = self.chain(topic_id)
            resolved = resolve_sourced(chain, self.defaults, self.reported | machine_mcp_names(chain, self.machines))
            voice = resolved["voice"]
            if not voice.value.get("model"):
                # What its calls run on when nothing names their model, so a client can show it.
                model = resolved["channel_model"].value or resolved["model"].value
                machine = next((t.machine for t in chain if t.machine), None)
                model = default_voice_model(self.defaults.get("voice_models") or {}, backend_of(model),
                                            private=is_private(self.machines, machine)) or model
                if model:
                    resolved["voice"] = Sourced({**voice.value, "model": model}, voice.from_id)
            self._resolved[topic_id] = resolved
        return self._resolved[topic_id]

    def path(self, topic_id: str) -> list[dict]:
        """From the top-level topic down to *topic_id*; the root alone for an Inbox conversation. Below a
        machine's top-level topic the path starts under it (each machine has its own tab, named after it)."""
        chain = [t for t in self.chain(topic_id) if t.parent_id is not None] or self.chain(topic_id)[:1]
        if len(chain) > 1 and chain[0].machine:
            chain = chain[1:]
        return [{"id": t.id, "title": t.title,
                 "color": self.resolved(t.id)["color"].value if t.parent_id is not None else None,
                 "emoji": t.settings.get("emoji"), "icon_path": icon_path(t)} for t in chain]


def icon_path(topic: Topic) -> str | None:
    """The SVG path (24x24) of the topic's own ``icon`` setting (2.44), None when it has none."""
    name = topic.settings.get("icon")
    return icons.path(name) if isinstance(name, str) else None


class Wire:
    """Serialises the store's records as protocol v2's resources.

    *grantable* names the connections a topic could be given, with the tools
    of each its parent allows, *avatar_url*
    the URL a resolved ``avatar`` setting is served at (or None), *push*
    each sender's health; they belong to the connector and the runtime.
    """

    def __init__(
        self, store: Store, reach: Any, *, defaults: dict[str, Any], instance: str,
        grantable: Callable[[Topic, Tree], dict[str, list[str]]], avatar_url: Callable[[Topic, str], str | None],
        push: Callable[[], dict[str, str]], capabilities: Callable[[], list[str]],
        machines: dict[str, dict] | None = None,
    ) -> None:
        self.store, self.reach = store, reach
        # claub.yaml's machines: which are private (``Topic.private``).
        self.machines = machines or {}
        self.defaults = defaults
        self.instance = instance
        self._grantable, self._avatar_url, self._push, self._capabilities = grantable, avatar_url, push, capabilities

    # --- Topics ---

    def tree(self) -> Tree:
        """The topics now. A top-level topic without its colour (made since the start) gets one stored first,
        which stamps it, so the colour every client sees is the same and is announced."""
        topics = self.store.topics.all()
        root = next((t.id for t in topics if t.parent_id is None), None)
        if any(t.parent_id == root and t.settings.get("color") not in PALETTE for t in topics if root):
            self.store.topics.ensure_colors()
            topics = self.store.topics.all()
        return Tree({t.id: t for t in topics}, self.defaults, self.store.conversations.counts(),
                    self.store.topics.reported(), self.machines)

    def topic_json(self, topic: Topic, tree: Tree, pinned: set[str] | None = None) -> dict:
        resolved = tree.resolved(topic.id)
        pinned = set(pinned_ids(self.store.db, "topic")) if pinned is None else pinned
        avatar = resolved["avatar"].value
        grantable = self._grantable(topic, tree)
        return {
            # The root's stored title ("Inbox", from before the router) is never shown: clients go by ``root``.
            "id": topic.id, "parent_id": topic.parent_id, "root": topic.parent_id is None,
            "title": topic.title if topic.parent_id is not None else "",
            "position": int(topic.position),
            "state": topic.state, "locked": topic.locked, "pinned": topic.id in pinned,
            "avatar_url": self._avatar_url(topic, avatar) if isinstance(avatar, str) and avatar else None,
            "settings": dict(topic.settings),
            "icon_path": icon_path(topic),
            "resolved": {key: {"value": s.value, "from": s.from_id} for key, s in resolved.items()},
            "grantable": sorted(grantable), "tools": grantable,
            "created_at": topic.created_at, "updated_at": topic.updated_at, "closed_at": topic.closed_at,
            "older": tree.counts.get(topic.id, (0, 0))[0], "trashed": tree.counts.get(topic.id, (0, 0))[1],
            # The machine whose tree it is in (2.15; ``claub.yaml`` ``machines``), else absent: an agent's topic.
            **({"machine": machine} if (machine := self._machine(topic, tree)) else {}),
            # Its machine is private (2.42; ``machines.is_private``): its pickers offer only local models.
            **({"private": True} if machine and is_private(self.machines, machine) else {}),
            "seq": int(topic.seq),
        }

    @staticmethod
    def _machine(topic: Topic, tree: Tree) -> str | None:
        """The machine of *topic*'s top-level topic (``Topics.machine_of`` over the tree already read)."""
        while topic.parent_id is not None:
            parent = tree.topics.get(topic.parent_id)
            if parent is None or parent.parent_id is None:
                return topic.machine
            topic = parent
        return None

    def topics_json(self, tree: Tree) -> list[dict]:
        pinned = set(pinned_ids(self.store.db, "topic"))
        ordered = sorted(tree.topics.values(), key=lambda t: (t.parent_id is not None, t.position, t.id))
        return [self.topic_json(t, tree, pinned) for t in ordered]

    # --- Messages ---

    @staticmethod
    def message_json(m: Message) -> dict:
        kind = "text" if m.role in ("user", "agent") else (m.notice or "note")
        activity = None
        if m.activity:
            try:
                activity = json.loads(m.activity)
            except ValueError:
                activity = None
        text = m.shown or ""
        return {
            "id": message_wire_id(m.id), "order": int(m.id), "conversation_id": m.conversation_id,
            "turn_id": turn_wire_id(m.turn_id), "role": m.role, "kind": kind, "text": text,
            "activity": activity,
            "attachments": [{"id": a.id, "name": a.name, "mime": a.mime, "size": int(a.size)} for a in m.attachments],
            "reminder_id": m.reminder_id, "client_id": m.client_id, "steered": bool(m.steered),
            "source": m.source if m.role == "user" else None, "at": m.at, "seq": int(m.seq),
            "summary": m.summary if m.role == "agent" else None,
            "secret": _secret_json(m),
            "subagent": _subagent_json(m),
            "taken_at": m.taken_at,
            **({"accepted_at": m.accepted_at} if m.accepted_at is not None else {}),
        }

    # --- Conversations ---

    def conversation_json(self, c: Conversation, facts: Facts, d: Derived, tree: Tree,
                          last: Message | None, links: dict[str, str],
                          continuation: Continuation | None) -> dict:
        run = c.state if c.state in RUN_STATES else "idle"
        return {
            "id": c.id, "topic_id": c.topic_id, "topic_path": tree.path(c.topic_id),
            "title": c.title or DEFAULT_TITLE, "title_provisional": bool(c.title_provisional) or not c.title,
            "origin": c.origin if c.origin in ORIGINS else "chat",
            "run": run, "turn_id": turn_wire_id(facts.turn_id),
            "run_started_at": facts.turn_started_at if run != "idle" else None,
            # The user's messages its running turn has not taken in yet (2.37): the apps' Send now.
            **({"compaction": facts.compaction} if facts.compaction else {}),
            "waiting": c.waiting if run == "running" else 0,
            "background_tasks": [{"id": str(t.get("id", "")), "description": str(t.get("description", "")),
                                  "kind": str(t.get("kind", "task")), "started_at": float(t.get("started_at") or 0),
                                  "detail": t.get("detail") if isinstance(t.get("detail"), str) else None}
                                 for t in c.background],
            "pinned_links": [{"url": str(link.get("url", "")), "title": str(link.get("title", "")),
                              "at": float(link.get("at") or 0)} for link in c.pinned_links],
            # Its agent's pending continuation (2.29): it carries on here at a time, or once Claub restarts (2.47).
            "continuation": ({"set_at": continuation.created_at, "due_at": continuation.due_at,
                              "after_restart": continuation.after_restart}
                             if continuation is not None else None),
            "attention": d.attention, "attention_reasons": list(d.reasons),
            "pending": {"kind": d.pending[0], "at": d.pending[1]} if d.pending else None,
            "bucket": d.bucket, "live": d.live, "closed": c.closed_by is not None and not c.trashed,
            "trashed_at": c.trashed_at, "pinned": facts.pinned,
            "unread": int(d.unread),
            "read_through": message_wire_id(c.read_through) if c.read_through else None,
            "last_message": self.message_json(last) if last is not None else None,
            "last_activity_at": c.last_activity_at or c.updated_at,
            "model_override": c.model_override, "voice_model_override": c.voice_model_override,
            "voice_effort_override": c.voice_effort_override,
            "effort_override": c.effort_override, "ephemeral": c.ephemeral, "quiet": d.quiet,
            "context_pct": c.context_pct, "model": c.model,
            "links": {k: v for k, v in links.items() if k != "app"},
            "created_at": c.created_at, "seq": int(c.seq),
        }

    def conversations_json(self, rows: Sequence[tuple[Conversation, Facts, Derived]], tree: Tree | None = None) -> list[dict]:
        tree = tree or self.tree()
        last = self.store.messages.shown_many([f.last_message_id for _, f, _ in rows if f.last_message_id])
        links = self.store.conversations.links_many([c.id for c, _, _ in rows])
        continuations = self.store.continuations.pending_many([c.id for c, _, _ in rows])
        return [self.conversation_json(c, f, d, tree, last.get(f.last_message_id), links[c.id], continuations.get(c.id))
                for c, f, d in rows]

    def conversations_by_id(self, ids: Iterable[str], tree: Tree | None = None) -> dict[str, dict]:
        """The conversations v2 shows among *ids*, serialised, by id."""
        wanted = list(dict.fromkeys(ids))
        found = self.store.conversations.shown_many(wanted)
        shown = [found[i] for i in wanted if i in found]
        derived = self.store.conversations.derived(shown)
        rows = [(c, *derived[c.id]) for c in shown if c.id in derived]
        return {row["id"]: row for row in self.conversations_json(rows, tree)}

    # --- Reminders, schedules, pins, settings, the server ---

    @staticmethod
    def reminder_json(r: Any) -> dict:
        return {
            "id": r.id, "topic_id": r.topic_id, "conversation_id": r.conversation_id, "text": r.text,
            "reminder": bool(r.reminder), "step": r.step.label, "top_step": r.top_step.label, "state": r.state,
            "snoozed_until": r.snoozed_until, "next_escalation_at": r.next_escalation_at,
            "created_at": r.created_at, "updated_at": r.updated_at,
            "outcomes": [o.to_json() for o in r.outcomes], "seq": int(r.seq),
        }

    @staticmethod
    def schedule_json(s: Schedule, last: Firing | None) -> dict:
        paused_by = None
        if s.state == "paused":
            paused_by = "topic_closed" if (s.paused_by or "").startswith("close:") else "user"
        return {
            "id": s.id, "topic_id": s.topic_id, "conversation_id": s.conversation_id, "kind": s.kind, "cron": s.cron,
            "fire_at": s.fire_at, "next_fire_at": s.next_fire_at, "summary": schedule_summary(s.kind, s.cron, s.fire_at),
            "prompt": s.prompt,
            "skip_chance": float(s.skip_chance), "state": s.state, "paused_by": paused_by,
            "last_firing": None if last is None else {
                "at": last.started_at, "outcome": last.outcome or "running", "conversation_id": last.conversation_id},
            "seq": int(s.seq),
        }

    def schedules_json(self, schedules: Sequence[Schedule]) -> list[dict]:
        last = self.store.firings.last_for([s.id for s in schedules])
        return [self.schedule_json(s, last.get(s.id)) for s in schedules]

    def pins_json(self) -> dict:
        row = self.store.setting("pins")
        items: list[dict] = []
        if row is not None:
            try:
                items = [{"kind": i["kind"], "id": i["id"]} for i in json.loads(row[0]).get("items", [])
                         if isinstance(i, dict) and i.get("kind") in ("topic", "conversation") and isinstance(i.get("id"), str)]
            except (ValueError, AttributeError):
                items = []
        return {"items": items, "seq": row[1] if row else 0}

    def settings_json(self) -> dict:
        settings = self.reach.settings() if self.reach is not None else None
        row = self.store.setting("reach")
        quiet = None
        if settings is not None and settings.quiet_hours is not None:
            q = settings.quiet_hours
            quiet = {"start": q.start, "end": q.end, "ceiling": q.ceiling.label,
                     "timezone": q.timezone or os.environ.get("TZ") or "UTC"}
        escalation = settings.escalation.to_json() if settings is not None else {
            "bubble_to_nag_s": 3600, "nag_to_call_s": 3600, "nag_repeat_s": 1800, "snooze_s": 1800, "ring_s": 45}
        return {"quiet_hours": quiet, "escalation": {k: int(v) for k, v in escalation.items()},
                "default_ceiling": settings.default_ceiling.label if settings is not None else DEFAULT_CEILING,
                "pinned_models": list(settings.pinned_models if settings is not None else DEFAULT_PINNED_MODELS),
                "model_efforts": dict(settings.model_efforts) if settings is not None else {},
                "tab_order": list(settings.tab_order) if settings is not None else [],
                "seq": row[1] if row else 0}

    def push_json(self) -> dict:
        return dict(self._push())

    def server_json(self) -> dict:
        return {"protocol": dict(PROTOCOL), "instance": self.instance, "capabilities": list(self._capabilities()),
                "push": self.push_json(), "limits": dict(LIMITS)}

    # --- The feed ---

    def feed_items(self, rows: Sequence[FeedRow]) -> list[dict]:
        """The items for *rows*, as each resource is now.

        An item's ``seq`` is its resource's own: a resource restamped since
        the rows were read (or deleted) is left out here, and comes in a
        later page at its new number.
        """
        tree = self.tree()
        by_kind: dict[str, list[FeedRow]] = {}
        for row in rows:
            by_kind.setdefault(row.kind, []).append(row)
        bodies: dict[tuple[str, str], dict] = {}
        pinned = set(pinned_ids(self.store.db, "topic"))
        for row in by_kind.get("topic", []):
            if row.id in tree.topics:
                bodies[("topic", row.id)] = self.topic_json(tree.topics[row.id], tree, pinned)
        if by_kind.get("conversation"):
            for cid, body in self.conversations_by_id([r.id for r in by_kind["conversation"]], tree).items():
                bodies[("conversation", cid)] = body
        if by_kind.get("message"):
            for mid, m in self.store.messages.shown_many([int(r.id) for r in by_kind["message"]]).items():
                bodies[("message", str(mid))] = self.message_json(m)
        for row in by_kind.get("reminder", []):
            r = self.reach.get(row.id) if self.reach is not None else None
            if r is not None:
                bodies[("reminder", row.id)] = self.reminder_json(r)
        if by_kind.get("schedule"):
            found = [s for s in (self.store.schedules.get(r.id) for r in by_kind["schedule"]) if s is not None]
            for body in self.schedules_json(found):
                bodies[("schedule", body["id"])] = body
        if by_kind.get("pins"):
            bodies[("pins", "pins")] = self.pins_json()
        if by_kind.get("settings"):
            bodies[("settings", "reach")] = self.settings_json()
        items = []
        for row in rows:
            if row.kind.startswith("deleted."):
                items.append({"type": "deleted", "seq": row.seq, "kind": row.kind.removeprefix("deleted."), "id": row.id})
                continue
            body = bodies.get((row.kind, row.id))
            if body is None or body["seq"] != row.seq:
                continue
            items.append({"type": row.kind, "seq": row.seq, row.kind: body})
        return items
