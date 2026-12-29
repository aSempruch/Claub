"""Topics: the tree conversations belong to, and the settings that inherit down it.

The tree has one root (the inbox, which only contains the top-level topics)
and below it the top-level topics, each found by its ``agent`` label (the
name its processes answer to, which the voice path uses). A
topic may have children; a child has no label of its own and belongs to its
top-level ancestor's (``agent_of``). Every topic below the root has a
folder, ``workspace/topics/<slug>-<last 6 of its id>``.

``settings`` holds a topic's own settings (``SETTING_KEYS``). ``resolve``
walks root → topic: for scalars the nearest topic that sets one wins, for
the mappings ``voice`` and ``heartbeat`` each key does; ``grants`` (server
name → the tools of it the topic may use) can only narrow down the tree.
Every change is written to ``topic_log`` with who made it.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from claude_assistant import browser, icons
from claude_assistant.store.db import Database
from claude_assistant.store.ids import new_id

ROOT_TITLE = "Inbox"

# A topic's own settings. ``grants`` maps an MCP server name to the tools
# of it the topic may use: ``["*"]`` all of them (and any it gains), or
# those tool names only. A server the topic may not use is not named.
# ``model`` is the topic's model;
# ``channel_model`` is a Discord ``/model`` default set in its channel, which
# wins over it and is the only one a failed process start may drop.
SETTING_KEYS = (
    "model", "channel_model", "effort", "voice", "grants", "browser_profile", "skills", "avatar", "heartbeat",
    # Step 4 (protocol v2): the loudest reach step in the topic, which pushes it gets, and its colour.
    "ceiling", "notify", "color",
    # What the topic is for (the message router reads it) and the autocompact threshold.
    "description", "compact_pct",
    # The directory its conversations start in (an absolute path; a conversation may name its own).
    "start_dir",
    # The topic's own emoji (protocol 2.14) or Material Design icon (2.44, its name): drawn instead of its
    # monogram's letter. Never inherited; a topic has at most one of the two.
    "emoji", "icon",
    # Protocol 2.32: whether conversations made in it are ephemeral (``Conversations.create`` reads it).
    "ephemeral",
    # Protocol 2.43: whether its conversations are quiet (no unread, badge or push; not in Recent). Read live.
    "quiet",
)
# The values of ``ceiling``, ``notify`` and ``color``.
STEPS = ("quiet", "bubble", "nag", "call")
NOTIFY = ("all", "needs_you", "none")
PALETTE = ("red", "orange", "amber", "green", "teal", "cyan", "blue", "indigo", "pink", "slate")
# What a ``topic_log`` row records (checked here, not by SQL, so later steps can add some).
ACTIONS = ("create", "rename", "close", "reopen", "set", "seed", "move", "instructions", "lock", "unlock")
# Settings whose keys inherit one by one rather than as a whole.
_MERGED = ("voice", "heartbeat")
# Settings that belong to their topic alone: a topic without one has none, whatever its parent has.
_OWN = ("emoji", "icon")
# Settings that replace each other: setting one removes the other.
_EXCLUSIVE = {"emoji": "icon", "icon": "emoji"}
# An emoji is one short sequence (a ZWJ family, a flag, a keycap): at most this many code points.
EMOJI_MAX = 16


class BadSetting(ValueError):
    """A setting value this key does not take (``key`` names it)."""

    def __init__(self, key: str, message: str) -> None:
        super().__init__(message)
        self.key = key


def tools_rule(value: Any, where: str) -> list[str]:
    """A grant's tools: ``["*"]`` (all), some tool names, or ``[]`` (none: a server Claub defines is then not
    there, one of the user's own is denied whole)."""
    if (not isinstance(value, list) or not all(isinstance(t, str) and t for t in value)
            or ("*" in value and value != ["*"])):
        raise BadSetting(where.split('.')[0], f"{where}: expected [\"*\"], a list of tool names or []")
    return value


def check_setting(key: str, value: Any) -> Any:
    """Validate one setting's value (None removes it); ``BadSetting`` names the key. The admin command and v2 use it."""
    if key not in SETTING_KEYS:
        raise BadSetting(key, f"unknown setting {key!r}; known: {', '.join(SETTING_KEYS)}")
    if value is None:
        return None
    if key in ("model", "channel_model"):
        if not isinstance(value, str):
            raise BadSetting(key, "model: expected a model name")
        _validate_model(value)
    elif key == "effort":
        if value not in _effort_levels():
            raise BadSetting(key, f"effort: one of {', '.join(_effort_levels())}")
    elif key == "voice":
        if not isinstance(value, dict) or set(value) - {"model", "name", "effort"} or not all(isinstance(v, str) for v in value.values()):
            raise BadSetting(key, 'voice: expected {"model": "…", "effort": "…", "name": "…"} (any may be left out)')
        if "model" in value:
            try:
                _validate_model(value["model"])
            except BadSetting as exc:
                raise BadSetting(key, f"voice.{exc}") from None
        if "effort" in value and value["effort"] not in _effort_levels():
            raise BadSetting(key, f"voice.effort: one of {', '.join(_effort_levels())}")
    elif key == "heartbeat":
        if not isinstance(value, dict) or set(value) - {"enabled", "median_minutes"}:
            raise BadSetting(key, 'heartbeat: expected {"enabled": true|false, "median_minutes": 5-720}')
        if "enabled" in value and not isinstance(value["enabled"], bool):
            raise BadSetting(key, "heartbeat.enabled: true or false")
        minutes = value.get("median_minutes", 90)
        if not isinstance(minutes, int) or isinstance(minutes, bool) or not 5 <= minutes <= 720:
            raise BadSetting(key, "heartbeat.median_minutes: an integer from 5 to 720")
    elif key == "grants":
        if not isinstance(value, dict):
            raise BadSetting(key, 'grants: expected {"server": ["*"], "other": ["tool", …]}')
        for server, tools in value.items():
            tools_rule(tools, f"grants.{server}")
    elif key == "skills":
        if not isinstance(value, list) or not all(isinstance(s, str) and s for s in value):
            raise BadSetting(key, "skills: expected a list of skill names")
    elif key == "browser_profile":
        try:
            browser.check_profile(value)
        except ValueError as exc:
            raise BadSetting(key, str(exc)) from None
    elif key == "avatar":
        if not isinstance(value, str) or not value.strip():
            raise BadSetting(key, "avatar: expected a URL")
    elif key == "ceiling":
        if value not in STEPS:
            raise BadSetting(key, f"ceiling: one of {', '.join(STEPS)}")
    elif key == "notify":
        if value not in NOTIFY:
            raise BadSetting(key, f"notify: one of {', '.join(NOTIFY)}")
    elif key == "color":
        if value not in PALETTE:
            raise BadSetting(key, f"color: one of {', '.join(PALETTE)}")
    elif key == "emoji":
        if (not isinstance(value, str) or not value or value != value.strip() or len(value) > EMOJI_MAX
                or any(ch.isspace() for ch in value) or value.isascii()):
            raise BadSetting(key, f"emoji: one emoji (up to {EMOJI_MAX} code points, no spaces)")
    elif key == "icon":
        if not icons.exists(value):
            raise BadSetting(key, "icon: the name of a Material Design icon (thermometer, sail-boat)")
    elif key in ("ephemeral", "quiet"):
        if not isinstance(value, bool):
            raise BadSetting(key, f"{key}: true or false")
    elif key == "description":
        if not isinstance(value, str):
            raise BadSetting(key, "description: expected text")
    elif key == "compact_pct":
        if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 100:
            raise BadSetting(key, "compact_pct: an integer from 1 to 100")
    elif key == "start_dir":
        from claude_assistant.config import check_directory  # noqa: PLC0415

        try:
            check_directory(value, "start_dir")
        except ValueError as exc:
            raise BadSetting(key, str(exc)) from None
    return value



def _validate_model(value: str) -> None:
    from claude_assistant.config import validate_model  # noqa: PLC0415

    try:
        validate_model(value)
    except ValueError as exc:
        raise BadSetting("model", str(exc)) from None


def _effort_levels():
    from claude_assistant.config import VALID_EFFORT_LEVELS  # noqa: PLC0415

    return VALID_EFFORT_LEVELS


class TopicError(ValueError):
    """A tree operation that is not allowed (closing the root, a child of a closed topic, …)."""


class MachineRule(TopicError):
    """A move that would take a topic into or out of a machine's tree (``Topic.machine``), or put a machine below a topic."""


class Cycle(TopicError):
    """A topic cannot move into itself or below itself."""


class ParentClosed(TopicError):
    """The parent is closed."""


@dataclass(frozen=True)
class Topic:
    id: str
    parent_id: str | None
    agent: str | None
    title: str
    state: str
    locked: bool
    position: int
    settings: dict[str, Any]
    created_at: float
    updated_at: float
    folder: str | None = None
    closed_by: str | None = None
    closed_at: float | None = field(default=None, compare=False)
    seq: int = field(default=0, compare=False)
    # The machine (``claub.yaml`` ``machines``) a top-level topic is the tree of; None for agents and below the top.
    machine: str | None = None


@dataclass(frozen=True)
class ResolvedSettings:
    """A topic's settings with what it inherits; ``None`` (or empty) means unset all the way up.

    ``grants`` is None when nothing on the way down narrows them: every
    connection the instance and the topic's agent define, with no tool
    rules of their own. ``chain`` runs from the root to the topic.
    """

    topic: Topic
    chain: tuple[Topic, ...]
    agent: str | None
    model: str | None = None
    channel_model: str | None = None
    effort: str | None = None
    voice: dict[str, Any] = field(default_factory=dict)
    grants: dict[str, list[str]] | None = None
    browser_profile: str | None = None
    skills: list[str] | None = None
    avatar: str | None = None
    heartbeat: dict[str, Any] = field(default_factory=dict)
    ceiling: str | None = None
    notify: str | None = None
    color: str | None = None
    description: str | None = None
    compact_pct: int | None = None
    start_dir: str | None = None
    emoji: str | None = None
    # Its own Material Design icon's name (protocol 2.44), never inherited.
    icon: str | None = None
    ephemeral: bool | None = None
    quiet: bool | None = None

    @property
    def top(self) -> Topic | None:
        """The top-level topic of the chain (None for the root)."""
        return self.chain[1] if len(self.chain) > 1 else None

    @property
    def machine(self) -> str | None:
        """The machine whose tree the topic is in (its top-level topic's), or None for an agent's topic."""
        top = self.top
        return top.machine if top is not None else None


def narrow_tools(parent: list[str], child: list[str]) -> list[str]:
    """The tools both allow: ``*`` stands for whatever the other side names (empty: none)."""
    if "*" in parent:
        return list(child)
    if "*" in child:
        return list(parent)
    return [tool for tool in child if tool in parent]


def machine_mcp_names(chain: Iterable[Topic], machines: dict[str, dict]) -> frozenset[str]:
    """The MCP servers enabled by default on this topic's machine."""
    machine = next((topic.machine for topic in chain if topic.machine), None)
    return frozenset(machines.get(machine, {}).get("mcp_servers", {}))


def narrow_grants(
    parent: dict[str, list[str]] | None, child: dict[str, list[str]], reported: Iterable[str] = (),
) -> dict[str, list[str]]:
    """What a child's grants come to under its parent's: only servers both name with a tool both allow.

    A default server (reported from the user's config or enabled on the machine) is allowed unless narrowed,
    so a topic that does not name it names it ``["*"]``, and its ``[]``
    (none of it) is kept rather than dropped.
    """
    reported = set(reported)
    child = {**{server: ["*"] for server in reported}, **child}
    if parent is None:
        narrowed = {server: list(tools) for server, tools in child.items()}
    else:
        narrowed = {server: narrow_tools(parent[server], tools) for server, tools in child.items() if server in parent}
    return {server: tools for server, tools in narrowed.items() if tools or server in reported}


def slug(title: str) -> str:
    """A folder-safe form of *title*: lower case, letters and digits joined by hyphens."""
    text = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    return text[:40].strip("-") or "topic"


@dataclass(frozen=True)
class Sourced:
    """A setting after inheritance and the topic it comes from (None: the instance default)."""

    value: Any
    from_id: str | None


def resolve_sourced(
    chain: list[Topic] | tuple[Topic, ...], defaults: dict[str, Any], reported: Iterable[str] = (),
) -> dict[str, Sourced]:
    """``Topics.resolve``'s rules over *chain* (root to the topic), keeping which topic each value comes from.

    Every known key is there (unset all the way up: *defaults*' value, from
    None), and every unknown key any topic of the chain carries.
    """
    keys = list(SETTING_KEYS) + sorted({k for t in chain for k in t.settings} - set(SETTING_KEYS))
    out: dict[str, Sourced] = {}
    for key in keys:
        if key in _MERGED:
            value, source = dict(defaults.get(key) or {}), None
            for topic in chain:
                own = topic.settings.get(key)
                if isinstance(own, dict) and own:
                    value.update(own)
                    source = topic.id
            out[key] = Sourced(value, source)
        elif key in _OWN:
            own = chain[-1].settings.get(key) if chain else None
            out[key] = Sourced(own, chain[-1].id) if own is not None else Sourced(None, None)
        elif key == "grants":
            grants, source = None, None
            for depth, topic in enumerate(chain):
                if "grants" not in topic.settings:
                    continue
                if depth == 0:  # the root's grants are its own; below it each level narrows
                    if len(chain) == 1:
                        grants, source = dict(topic.settings["grants"]), topic.id
                else:
                    grants, source = narrow_grants(grants, topic.settings["grants"], reported), topic.id
            out[key] = Sourced(grants, source) if source else Sourced(defaults.get("grants"), None)
        else:
            found = next((t for t in reversed(chain) if key in t.settings), None)
            out[key] = Sourced(found.settings[key], found.id) if found else Sourced(defaults.get(key), None)
    return out


def _topic(row: sqlite3.Row, privacy=None) -> Topic:
    title = privacy.decrypt(row["title"]) if privacy is not None else row["title"]
    return Topic(
        id=row["id"], parent_id=row["parent_id"], agent=row["agent"], title=title,
        state=row["state"], locked=bool(row["locked"]), position=row["position"],
        settings=json.loads(row["settings"]), created_at=row["created_at"], updated_at=row["updated_at"],
        folder=row["folder"], closed_by=row["closed_by"], closed_at=row["closed_at"], seq=row["seq"],
        machine=row["machine"],
    )


def _json(value: Any) -> str | None:
    return None if value is None else json.dumps(value, sort_keys=True)


class Topics:
    def __init__(self, db: Database) -> None:
        self._db = db
        self.machines: dict[str, dict] = {}

    def ensure_root(self) -> None:
        """Make the root if there is none."""
        now = time.time()
        with self._db.transaction():
            if self._root_row() is None:
                self._db.execute(
                    "INSERT INTO topics(id, parent_id, agent, title, settings, created_at, updated_at)"
                    " VALUES (?, NULL, NULL, ?, ?, ?, ?)",
                    (new_id("t", now), ROOT_TITLE, json.dumps({"grants": {}}), now, now),
                )

    def top_level(self, open_only: bool = True) -> list[Topic]:
        """The root's children, in their order (open ones only, by default)."""
        root = self._root_row()
        if root is None:
            return []
        return [t for t in self.children(root["id"]) if not open_only or t.state == "open"]

    def _next_position(self, parent_id: str) -> int:
        return self._db.one("SELECT coalesce(max(position), -1) + 1 FROM topics WHERE parent_id=?", (parent_id,))[0]

    # --- Reads ---

    def _root_row(self) -> sqlite3.Row | None:
        return self._db.one("SELECT * FROM topics WHERE parent_id IS NULL")

    def _row_topic(self, row: sqlite3.Row) -> Topic:
        return _topic(row, self._db.privacy)

    def root(self) -> Topic:
        row = self._root_row()
        if row is None:
            raise LookupError("the topic tree has no root yet (ensure_root)")
        return self._row_topic(row)

    def get(self, topic_id: str) -> Topic | None:
        row = self._db.one("SELECT * FROM topics WHERE id=?", (topic_id,))
        return self._row_topic(row) if row else None

    def _get(self, topic_id: str) -> Topic:
        topic = self.get(topic_id)
        if topic is None:
            raise KeyError(f"no topic {topic_id!r}")
        return topic

    def by_agent(self, agent: str) -> Topic | None:
        row = self._db.one("SELECT * FROM topics WHERE agent=?", (agent,))
        return self._row_topic(row) if row else None

    def id_of(self, agent: str) -> str:
        """The topic id of *agent*; KeyError for an agent without a topic."""
        row = self._db.one("SELECT id FROM topics WHERE agent=?", (agent,))
        if row is None:
            raise KeyError(f"no topic for agent {agent!r}")
        return row["id"]

    def agent_of(self, topic_id: str) -> str | None:
        """The agent a topic belongs to: its own label, else its top-level ancestor's (None for the root)."""
        row = self._db.one(
            "WITH RECURSIVE up(id, parent_id, agent) AS ("
            " SELECT id, parent_id, agent FROM topics WHERE id=?"
            " UNION ALL SELECT t.id, t.parent_id, t.agent FROM topics t JOIN up ON t.id = up.parent_id)"
            " SELECT agent FROM up WHERE agent IS NOT NULL LIMIT 1",
            (topic_id,),
        )
        return row["agent"] if row else None

    def all(self) -> list[Topic]:
        return [self._row_topic(r) for r in self._db.all("SELECT * FROM topics ORDER BY parent_id IS NOT NULL, position, id")]

    def chain(self, topic_id: str) -> list[Topic]:
        """The topics from the root down to *topic_id*; KeyError for an unknown topic."""
        chain: list[Topic] = []
        current: str | None = topic_id
        while current is not None:
            topic = self._get(current)
            chain.append(topic)
            current = topic.parent_id
            if len(chain) > 1000:
                raise RuntimeError(f"the topic tree has a cycle at {topic_id}")
        return chain[::-1]

    def children(self, topic_id: str) -> list[Topic]:
        return [self._row_topic(r) for r in self._db.all(
            "SELECT * FROM topics WHERE parent_id=? ORDER BY position, id", (topic_id,))]

    def subtree(self, topic_id: str) -> list[str]:
        """The ids of *topic_id* and every topic below it, the topic first."""
        rows = self._db.all(
            "WITH RECURSIVE down(id, depth) AS (SELECT id, 0 FROM topics WHERE id=?"
            " UNION ALL SELECT t.id, depth + 1 FROM topics t JOIN down ON t.parent_id = down.id)"
            " SELECT id FROM down ORDER BY depth, id",
            (topic_id,),
        )
        return [r["id"] for r in rows]

    def find(self, ref: str) -> Topic | None:
        """A topic by id, agent label, folder, or exact title (when only one topic has it)."""
        for column in ("id", "agent", "folder"):
            row = self._db.one(f"SELECT * FROM topics WHERE {column}=?", (ref,))
            if row is not None:
                return self._row_topic(row)
        if self._db.privacy.private_machines:
            matches = [t for t in self.all() if t.title == ref]
            return matches[0] if len(matches) == 1 else None
        rows = self._db.all("SELECT * FROM topics WHERE title=?", (ref,))
        return self._row_topic(rows[0]) if len(rows) == 1 else None

    # --- Connector links (a Discord channel names a top-level topic) ---

    def link(self, topic_id: str, connector: str, external_id: str, *, actor: str = "claub") -> None:
        """Record that *connector* calls the topic *external_id*, replacing the topic's earlier id there."""
        external_id = str(external_id)
        with self._db.transaction():
            self._get(topic_id)
            row = self._db.one(
                "SELECT topic_id, conversation_id FROM connector_links WHERE connector=? AND external_id=?",
                (connector, external_id),
            )
            if row is not None:
                if row["topic_id"] == topic_id:
                    return
                raise TopicError(f"{connector} {external_id} already names {row['topic_id'] or row['conversation_id']}")
            before = self.external_id(topic_id, connector)
            self._db.execute("DELETE FROM connector_links WHERE topic_id=? AND connector=?", (topic_id, connector))
            self._db.execute(
                "INSERT INTO connector_links(connector, external_id, topic_id, created_at) VALUES (?, ?, ?, ?)",
                (connector, external_id, topic_id, time.time()),
            )
            self._log(topic_id, actor, "set", f"link.{connector}", before, external_id)

    def by_link(self, connector: str, external_id: str) -> Topic | None:
        row = self._db.one(
            "SELECT t.* FROM connector_links l JOIN topics t ON t.id = l.topic_id"
            " WHERE l.connector=? AND l.external_id=?",
            (connector, str(external_id)),
        )
        return self._row_topic(row) if row else None

    def external_id(self, topic_id: str, connector: str) -> str | None:
        """What *connector* calls the topic (a Discord channel id), or None."""
        row = self._db.one(
            "SELECT external_id FROM connector_links WHERE topic_id=? AND connector=?", (topic_id, connector))
        return row["external_id"] if row else None

    # --- Settings ---

    def settings(self, topic_id: str) -> dict[str, Any]:
        """The topic's own settings (``resolve`` adds what it inherits)."""
        row = self._db.one("SELECT settings FROM topics WHERE id=?", (topic_id,))
        if row is None:
            raise KeyError(topic_id)
        return json.loads(row["settings"])

    def set_setting(self, topic_id: str, key: str, value: Any, *, actor: str = "claub") -> dict[str, Any]:
        """Set one of the topic's settings, or remove it with ``None``; returns them all. Logged."""
        if key not in SETTING_KEYS:
            raise TopicError(f"unknown topic setting {key!r} (known: {', '.join(SETTING_KEYS)})")
        with self._db.transaction():
            settings = self.settings(topic_id)
            before = settings.get(key)
            if value is None:
                settings.pop(key, None)
            else:
                settings[key] = value
            changes = [(key, before, value)] if before != value else []
            other = _EXCLUSIVE.get(key)
            if value is not None and other in settings:
                changes.append((other, settings.pop(other), None))
            if changes:
                self._db.execute(
                    "UPDATE topics SET settings=?, updated_at=? WHERE id=?",
                    (json.dumps(settings, sort_keys=True), time.time(), topic_id),
                )
                for name, old, new in changes:
                    self._log(topic_id, actor, "set", name, old, new)
                self._touch_subtree(topic_id)
        return settings

    def machine_of(self, topic_id: str) -> str | None:
        """The machine whose tree *topic_id* is in, or None (an agent's topic, the root)."""
        chain = self.chain(topic_id)
        return chain[1].machine if len(chain) > 1 else None

    def machine_topic(self, name: str) -> Topic | None:
        """The top-level topic of machine *name*, if it has one."""
        row = self._db.one("SELECT * FROM topics WHERE machine=?", (name,))
        return self._row_topic(row) if row is not None else None

    def ensure_machine(self, name: str, title: str, *, actor: str = "claub") -> Topic:
        """Machine *name*'s top-level topic, made (like ``create_top_level``, label from *name*) when it has none."""
        found = self.machine_topic(name)
        if found is not None:
            return found
        with self._db.transaction():
            topic = self.create_top_level(title, actor=actor, label=name, copy_grants=False)
            self._db.execute("UPDATE topics SET machine=? WHERE id=?", (name, topic.id))
            self._db.privacy.invalidate_topics()
            self._log(topic.id, actor, "set", "machine", None, name)
            return self._get(topic.id)

    # --- Stamps (the change feed, schema 3) ---

    def _below(self, topic_id: str) -> list[str]:
        return self.subtree(topic_id)[1:]

    def _touch_subtree(self, topic_id: str) -> None:
        """Restamp every topic below *topic_id* (and so their conversations): what they inherit changed.

        The topic's own write stamps it; the triggers stamp each touched
        topic and the conversations in it.
        """
        below = self._below(topic_id)
        if below:
            self._db.execute(
                f"UPDATE topics SET touched = touched + 1 WHERE id IN ({','.join('?' * len(below))})", below)

    def _touch_conversations_below(self, topic_id: str) -> None:
        """Restamp the conversations of every topic below *topic_id*: the topic path they carry changed."""
        below = self._below(topic_id)
        if below:
            self._db.execute(
                f"UPDATE conversations SET touched = touched + 1 WHERE topic_id IN ({','.join('?' * len(below))})",
                below)

    def ensure_defaults_stamped(self, defaults_hash: str) -> bool:
        """Restamp every topic when the instance defaults (*defaults_hash*) changed since the last start.

        A topic's ``resolved`` shows instance defaults where nothing up its
        chain sets a value, so a deploy can change it with no write to any
        topic. Returns whether it restamped. Plan decision 19.
        """
        with self._db.transaction():
            row = self._db.one("SELECT value FROM meta WHERE key='resolved_defaults'")
            if row is not None and row["value"] == defaults_hash:
                return False
            self._db.execute(
                "INSERT INTO meta(key, value) VALUES ('resolved_defaults', ?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (defaults_hash,))
            if row is not None:
                self._db.execute("UPDATE topics SET touched = touched + 1")
            return row is not None

    def known_tools(self) -> dict[str, list[str]]:
        """Each connection's tools as a process last listed them (``meta.mcp_tools``); absent until one ran."""
        row = self._db.one("SELECT value FROM meta WHERE key='mcp_tools'")
        return json.loads(row["value"]) if row is not None else {}

    def reported(self) -> frozenset[str]:
        """The servers of the user's own Claude config a process has reported (``meta.mcp_reported``), by
        ``grants.tool_server`` name: allowed unless a topic narrows them. None on generated config."""
        row = self._db.one("SELECT value FROM meta WHERE key='mcp_reported'")
        return frozenset(json.loads(row["value"])) if row is not None else frozenset()

    def learn_tools(self, seen: dict[str, list[str]], reported: Iterable[str] = (),
                    narrowed: dict[str, list[str]] | None = None) -> None:
        """Keep the tools a process listed for its servers (``claude_process.mcp_tools``); the other
        servers keep theirs, and a server seen with none keeps those learnt before (it is only recorded).
        *reported* (those of them from the user's own config) join ``reported``. The tools of *narrowed*
        servers (a process whose grant narrows them lists only what is left, and any tool they gained since)
        are added to those known. A change restamps every topic, since each shows what its parent allows."""
        with self._db.transaction():
            known = self.known_tools()
            seen = {server: tools for server, tools in seen.items() if tools or server not in known}
            for server, tools in (narrowed or {}).items():
                seen[server] = sorted(set(known.get(server, [])) | set(tools))
            before = self.reported()
            more = set(reported) - before
            if all(known.get(server) == tools for server, tools in seen.items()) and not more:
                return
            for key, value in (("mcp_tools", {**known, **seen}), ("mcp_reported", sorted(before | more))):
                self._db.execute(
                    "INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, json.dumps(value, sort_keys=True)))
            self._db.execute("UPDATE topics SET touched = touched + 1")

    def resolve(self, topic_id: str) -> ResolvedSettings:
        """The topic's settings with what it inherits from root to it.

        The root is the inbox, not a ceiling: a top-level topic's grants
        narrow the connections its agent can have, not the root's.
        """
        chain = self.chain(topic_id)
        reported = self.reported() | machine_mcp_names(chain, self.machines)
        values: dict[str, Any] = {key: {} for key in _MERGED}
        grants: dict[str, list[str]] | None = None
        for depth, topic in enumerate(chain):
            for key in SETTING_KEYS:
                if key not in topic.settings:
                    continue
                value = topic.settings[key]
                if key == "grants":
                    # The root's grants are its own; below it each level narrows.
                    if depth == 0:
                        grants = dict(value) if len(chain) == 1 else None
                    else:
                        grants = narrow_grants(grants, value, reported)
                elif key in _MERGED and isinstance(value, dict):
                    values[key] = {**values[key], **value}
                elif key in _OWN and topic is not chain[-1]:
                    continue
                else:
                    values[key] = value
        return ResolvedSettings(
            topic=chain[-1], chain=tuple(chain), agent=next((t.agent for t in reversed(chain) if t.agent), None),
            model=values.get("model"), channel_model=values.get("channel_model"), effort=values.get("effort"), voice=values["voice"], grants=grants,
            browser_profile=values.get("browser_profile"), skills=values.get("skills"),
            avatar=values.get("avatar"), heartbeat=values["heartbeat"],
            ceiling=values.get("ceiling"), notify=values.get("notify"), color=values.get("color"),
            description=values.get("description"), compact_pct=values.get("compact_pct"),
            start_dir=values.get("start_dir"),
            emoji=values.get("emoji"), icon=values.get("icon"), ephemeral=values.get("ephemeral"), quiet=values.get("quiet"),
        )

    def resolve_sourced(self, topic_id: str, defaults: dict[str, Any] | None = None) -> dict[str, Sourced]:
        """Every setting of the topic after inheritance, with the topic it comes from (protocol v2's ``resolved``)."""
        chain = self.chain(topic_id)
        return resolve_sourced(chain, defaults or {}, self.reported() | machine_mcp_names(chain, self.machines))

    def ensure_colors(self, *, actor: str = "claub") -> list[str]:
        """Give every top-level topic without a ``color`` the next palette name no sibling uses; returns those coloured.

        Stored, so a colour never changes by itself (shared design 10a).
        """
        root = self._root_row()
        if root is None:
            return []
        coloured = []
        with self._db.transaction():
            tops = self.children(root["id"])
            used = [t.settings.get("color") for t in tops]
            for topic in tops:
                if topic.settings.get("color") in PALETTE:
                    continue
                free = [c for c in PALETTE if c not in used]
                color = free[0] if free else PALETTE[len(used) % len(PALETTE)]
                used.append(color)
                self.set_setting(topic.id, "color", color, actor=actor)
                coloured.append(topic.id)
        return coloured

    def grant(self, topic_id: str, server: str, tools: list[str] | None = None, *, actor: str,
              available: list[str] | None = None) -> dict[str, list[str]]:
        """Add *server* (with *tools*, default all of them) to the topic's grants; returns them.

        A topic that had no grants of its own starts from what it inherited
        (*available*, the servers it could reach: needed then, so a grant
        never silently drops the rest).
        """
        own = self.settings(topic_id).get("grants")
        if own is None:
            inherited = self.resolve(topic_id).grants
            if inherited is None:
                if available is None:
                    raise TopicError("this topic inherits every connection; name the ones it may keep")
                inherited = {name: ["*"] for name in available}
            own = inherited
        own = {**own, server: list(tools or ["*"])}
        self.set_setting(topic_id, "grants", own, actor=actor)
        return own

    def revoke(self, topic_id: str, server: str, *, actor: str, available: list[str] | None = None) -> dict[str, list[str]]:
        """Remove *server* from the topic's grants (and so from every topic below it); returns them.

        A server of the user's own config (``reported``) is allowed when not named, so it is narrowed to
        ``[]`` instead."""
        own = self.settings(topic_id).get("grants")
        if own is None:
            inherited = self.resolve(topic_id).grants
            if inherited is None:
                if available is None:
                    raise TopicError("this topic inherits every connection; name the ones it may keep")
                inherited = {name: ["*"] for name in available}
            own = dict(inherited)
        own = {name: tools for name, tools in own.items() if name != server}
        if server in self.reported() | machine_mcp_names(self.chain(topic_id), self.machines):
            own[server] = []
        self.set_setting(topic_id, "grants", own, actor=actor)
        return own

    # --- Tree operations ---

    def create_child(self, parent_id: str, title: str, *, actor: str) -> Topic:
        """A new open child of *parent_id*, last among its siblings, with its folder name. Logged."""
        title = title.strip()
        if not title:
            raise TopicError("a topic needs a title")
        now = time.time()
        with self._db.transaction():
            parent = self._get(parent_id)
            if parent.state != "open":
                raise TopicError(f"{parent.title} is closed")
            if parent.parent_id is None:
                raise TopicError("a topic below the root is a top-level topic (create_top_level)")
            topic_id = new_id("t", now)
            folder = f"{slug(title)}-{topic_id[-6:].lower()}"
            priv = self._db.privacy.is_private_topic(parent_id)
            stored_title = self._db.privacy.encrypt(priv, title)
            self._db.execute(
                "INSERT INTO topics(id, parent_id, title, position, folder, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (topic_id, parent_id, stored_title, self._next_position(parent_id), folder, now, now),
            )
            self._db.privacy.invalidate_topics()
            self._log(topic_id, actor, "create", None, None, {"title": title, "parent": parent_id, "folder": folder})
            return self._get(topic_id)

    def create_top_level(self, title: str, *, actor: str, label: str | None = None,
                         copy_grants: bool = True) -> Topic:
        """A new open top-level topic, last below the root, copying Inbox grants once by default.

        Its label (the name its processes answer to) comes from the title
        and is unique; its folder is the label and the id's end. The caller
        makes the folder.
        """
        title = title.strip()
        if not title:
            raise TopicError("a topic needs a title")
        now = time.time()
        with self._db.transaction():
            root = self._root_row()
            if root is None:
                raise LookupError("the topic tree has no root yet")
            grants = _topic(root).settings.get("grants", {}) if copy_grants else {}
            base = label or slug(title)
            label, n = base, 2
            while self._db.one("SELECT 1 FROM topics WHERE agent=?", (label,)) is not None:
                label, n = f"{base}-{n}", n + 1
            topic_id = new_id("t", now)
            folder = f"{label}-{topic_id[-6:].lower()}"
            self._db.execute(
                "INSERT INTO topics(id, parent_id, agent, title, position, settings, folder, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (topic_id, root["id"], label, title, self._next_position(root["id"]), json.dumps({"grants": grants}),
                 folder, now, now),
            )
            self._log(topic_id, actor, "create", None, None,
                      {"title": title, "parent": root["id"], "folder": folder, "label": label})
            return self._get(topic_id)

    def top_of(self, topic_id: str) -> str | None:
        """The top-level topic above (or being) *topic_id*; None for the root."""
        chain = self.chain(topic_id)
        return chain[1].id if len(chain) > 1 else None

    def move(self, topic_id: str, parent_id: str, before_id: str | None, *, actor: str) -> Topic:
        """Put *topic_id* under *parent_id*, before *before_id* (None: last); positions stay dense. Logged.

        The same parent reorders. Into itself or below itself is ``Cycle``, a
        closed parent ``ParentClosed``.
        A topic that becomes top-level gets a label; one that stops being
        top-level gives its label up (its conversations run as their new
        top-level topic's). What it inherits and the paths below it change,
        so the subtree and its conversations are restamped.
        """
        with self._db.transaction():
            topic, parent = self._get(topic_id), self._get(parent_id)
            if topic.parent_id is None:
                raise TopicError("the root cannot move")
            if parent_id in self.subtree(topic_id):
                raise Cycle(f"{topic.title} cannot move into itself or below itself")
            if parent.state != "open":
                raise ParentClosed(f"{parent.title} is closed")
            if topic.machine is not None and parent.parent_id is not None:
                raise MachineRule(f"{topic.title} is the machine {topic.machine} and stays a top-level topic")
            here = topic.machine or self.machine_of(topic_id)
            there = None if parent.parent_id is None else self.machine_of(parent_id)
            if topic.machine is None and here != there:
                raise MachineRule(f"{topic.title} cannot move between "
                                  f"{'the machine ' + here if here else 'the agents'} and "
                                  f"{'the machine ' + there if there else 'the agents'}")
            to_top = parent.parent_id is None
            siblings = [t.id for t in self.children(parent_id) if t.id != topic_id]
            if before_id is not None and before_id not in siblings:
                raise TopicError("before_id is not a child of parent_id")
            old_parent = topic.parent_id
            now = time.time()
            if old_parent != parent_id:
                for i, sid in enumerate(t.id for t in self.children(old_parent) if t.id != topic_id):
                    self._db.execute("UPDATE topics SET position=? WHERE id=? AND position IS NOT ?", (i, sid, i))
            index = siblings.index(before_id) if before_id is not None else len(siblings)
            siblings.insert(index, topic_id)
            label = topic.agent
            if to_top and label is None:
                base = slug(topic.title)
                label, n = base, 2
                while self._db.one("SELECT 1 FROM topics WHERE agent=?", (label,)) is not None:
                    label, n = f"{base}-{n}", n + 1
            elif not to_top:
                label = None
            self._db.execute("UPDATE topics SET parent_id=?, agent=?, updated_at=? WHERE id=?",
                             (parent_id, label, now, topic_id))
            self._db.privacy.invalidate_topics()
            for i, sid in enumerate(siblings):
                self._db.execute("UPDATE topics SET position=? WHERE id=? AND position IS NOT ?", (i, sid, i))
            if old_parent != parent_id:
                self._log(topic_id, actor, "move", "parent_id", old_parent, parent_id)
                self._touch_subtree(topic_id)
                self._touch_conversations_below(topic_id)
            return self._get(topic_id)

    def set_locked(self, topic_id: str, locked: bool, *, actor: str) -> Topic:
        """Lock (guards deletion only) or unlock a topic. Logged."""
        with self._db.transaction():
            topic = self._get(topic_id)
            if topic.locked != locked:
                self._db.execute("UPDATE topics SET locked=?, updated_at=? WHERE id=?",
                                 (int(locked), time.time(), topic_id))
                self._log(topic_id, actor, "lock" if locked else "unlock", None, topic.locked, locked)
            return self._get(topic_id)

    def rename(self, topic_id: str, title: str, *, actor: str) -> Topic:
        """Retitle a topic; its folder keeps its name. Logged."""
        title = title.strip()
        if not title:
            raise TopicError("a topic needs a title")
        with self._db.transaction():
            topic = self._get(topic_id)
            if topic.title != title:
                priv = self._db.privacy.is_private_child_topic(topic_id)
                stored_title = self._db.privacy.encrypt(priv, title)
                self._db.execute("UPDATE topics SET title=?, updated_at=? WHERE id=?", (stored_title, time.time(), topic_id))
                self._log(topic_id, actor, "rename", None, topic.title, title)
                self._touch_conversations_below(topic_id)
            return self._get(topic_id)

    def close(self, topic_id: str, *, actor: str) -> list[str]:
        """Close *topic_id* and every topic below it, in one transaction; returns the ids closed.

        Their conversations leave the live lists, and their active schedules
        and open reminders are paused; each is marked ``close:<topic_id>``, so
        ``reopen`` undoes exactly this (what was closed or paused already
        keeps its own mark). The root cannot be closed.
        """
        now = time.time()
        mark = f"close:{topic_id}"
        with self._db.transaction():
            topic = self._get(topic_id)
            if topic.parent_id is None:
                raise TopicError("the root cannot be closed")
            ids = self.subtree(topic_id)
            marks = ",".join("?" * len(ids))
            closed = [r["id"] for r in self._db.all(
                f"SELECT id FROM topics WHERE id IN ({marks}) AND state='open'", ids)]
            done = {}
            if closed:
                closing = ",".join("?" * len(closed))
                self._db.execute(
                    f"UPDATE topics SET state='closed', closed_by=?, updated_at=?, closed_at=? WHERE id IN ({closing})",
                    (mark, now, now, *closed))
            done["conversations"] = self._db.execute(
                f"UPDATE conversations SET closed_by=?, closed_at=? WHERE closed_by IS NULL AND topic_id IN ({marks})",
                (mark, now, *ids)).rowcount
            done["schedules"] = self._db.execute(
                f"UPDATE schedules SET state='paused', paused_by=?, updated_at=?"
                f" WHERE state='active' AND topic_id IN ({marks})", (mark, now, *ids)).rowcount
            done["reminders"] = self._db.execute(
                f"UPDATE reminders SET paused_by=?, updated_at=? WHERE paused_by IS NULL"
                f" AND state IN ('open', 'snoozed') AND (topic_id IN ({marks})"
                f" OR conversation_id IN (SELECT id FROM conversations WHERE topic_id IN ({marks})))",
                (mark, now, *ids, *ids)).rowcount
            for closed_id in closed:
                self._log(closed_id, actor, "close", None, "open", "closed" if closed_id != topic_id else
                          {"state": "closed", **done})
            return closed

    def reopen(self, topic_id: str, *, actor: str) -> list[str]:
        """Undo ``close(topic_id)``: what it closed opens, what it paused runs again; returns the topics opened.

        Recurring schedules are armed at their next time, one-shots at their
        own (a past one then fires late or is missed, as after a stop). What
        was closed or paused otherwise stays so.
        """
        from claude_assistant.cron_compat import next_fire_ts  # noqa: PLC0415

        now = time.time()
        mark = f"close:{topic_id}"
        with self._db.transaction():
            topic = self._get(topic_id)
            if topic.closed_by != mark:
                raise TopicError(f"{topic.title} was not closed by its own close (closed_by {topic.closed_by!r})")
            opened = [r["id"] for r in self._db.all("SELECT id FROM topics WHERE closed_by=?", (mark,))]
            self._db.execute(
                "UPDATE topics SET state='open', closed_by=NULL, closed_at=NULL, updated_at=? WHERE closed_by=?",
                (now, mark))
            done = {"conversations": self._db.execute(
                "UPDATE conversations SET closed_by=NULL, closed_at=NULL WHERE closed_by=?", (mark,)).rowcount}
            schedules = self._db.all("SELECT id, kind, cron, fire_at FROM schedules WHERE paused_by=?", (mark,))
            for s in schedules:
                fire_at = s["fire_at"] if s["kind"] == "once" else next_fire_ts(s["cron"], now)
                self._db.execute(
                    "UPDATE schedules SET state='active', paused_by=NULL, fire_at=?, next_fire_at=?, updated_at=?"
                    " WHERE id=?", (fire_at, fire_at, now, s["id"]))
            done["schedules"] = len(schedules)
            done["reminders"] = self._db.execute(
                "UPDATE reminders SET paused_by=NULL, updated_at=? WHERE paused_by=?", (now, mark)).rowcount
            for opened_id in opened:
                self._log(opened_id, actor, "reopen", None, "closed",
                          "open" if opened_id != topic_id else {"state": "open", **done})
            return opened

    def note_conversation_reopened(self, topic_id: str, conversation_id: str, actor: str) -> None:
        """Log that a message reopened a closed conversation of *topic_id*."""
        self._log(topic_id, actor, "reopen", f"conversation {conversation_id}", "closed", "open")

    # --- Log ---

    def _log(self, topic_id: str, actor: str, action: str, key: str | None, before: Any, after: Any) -> None:
        if action not in ACTIONS:
            raise ValueError(f"unknown topic log action {action!r}")
        priv = self._db.privacy.is_private_topic(topic_id)
        self._db.execute(
            "INSERT INTO topic_log(topic_id, at, actor, action, key, before, after) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (topic_id, time.time(), actor, action, key,
             self._db.privacy.encrypt(priv, _json(before)),
             self._db.privacy.encrypt(priv, _json(after))),
        )

    def log(self, topic_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """The newest changes, to one topic or all, newest first."""
        where, args = ("WHERE topic_id=?", [topic_id]) if topic_id else ("", [])
        rows = self._db.all(f"SELECT * FROM topic_log {where} ORDER BY id DESC LIMIT ?", (*args, limit))
        p = self._db.privacy
        return [{
            "topic_id": r["topic_id"], "at": r["at"], "actor": r["actor"], "action": r["action"], "key": r["key"],
            "before": json.loads(p.decrypt(r["before"])) if r["before"] is not None else None,
            "after": json.loads(p.decrypt(r["after"])) if r["after"] is not None else None,
        } for r in rows]
