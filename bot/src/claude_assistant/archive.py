"""The instance's searchable past, as the memory tools see it: a read view over the store.

Design: docs/superpowers/specs/2026-10-15-conversation-memory-design.md.

What an agent was told and what it wrote is the ``said`` text of the store's
messages (``store.messages``); its notes are the store's index of its
``memory/**/*.md`` files (``store.notes``). ``ConversationArchive`` is a
view of both over a set of topics, with the shapes the memory MCP, the
tidy-up check and the heartbeat read: conversations that hold something
said, their messages in the order they were said, and keyword search.

The memory tools see every topic of the instance (``ArchiveRegistry.for_conversation``),
ranked: the calling conversation's topic, then its ancestors, then the rest,
open topics before closed ones. The heartbeat and the tidy-ups see one
agent's topics (``ArchiveRegistry.get``). Search is SQLite FTS5: BM25
ranking with Porter stemming, no embeddings. Conversation ids are the
core's (``c_…``); a Discord thread id (or ``<#id>``) is accepted wherever an
agent passes a conversation, since older notes and replies name threads.
"""
from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from claude_assistant.store import Store
from claude_assistant.store.messages import rank_order
from claude_assistant.store.notes import NoteHit

__all__ = [
    "ArchiveRegistry", "Conversation", "ConversationArchive", "Hit", "Message", "NoteHit", "SearchResult",
    "query_terms",
]

# Message kinds; ``agent`` and ``api`` only in history from before 2026-11-14.
KINDS = ("chat", "quick", "schedule", "heartbeat", "voice", "agent", "api", "memory")
# Claub's own wake-ups: searchable, but ranked below conversations with people,
# whose matches they would otherwise crowd out (Hermes found the same with cron).
DEMOTED_KINDS = ("schedule", "heartbeat")
# Memory tidy-ups are the record of what changed in the notes, not history to recall.
HIDDEN_KINDS = ("memory",)
# Messages exchanged with people, which is what makes a tidy-up worth doing.
PEOPLE_KINDS = ("chat", "quick", "voice", "agent", "api")
# Searching past this many matching messages finds no better conversations.
_SCAN_LIMIT = 300


@dataclass(frozen=True)
class Message:
    id: int
    conversation: str
    role: str  # "user" or "assistant", as the memory tools have always shown it
    at: float
    text: str


@dataclass(frozen=True)
class Conversation:
    id: str
    kind: str
    title: str | None
    started_at: float
    updated_at: float
    message_count: int
    preview: str
    # The Discord thread the conversation is in, once it has one.
    thread_id: str | None = None
    # The topic it belongs to.
    topic_id: str | None = None
    topic: str | None = None


@dataclass(frozen=True)
class Hit:
    conversation: Conversation
    message: Message
    snippet: str


@dataclass(frozen=True)
class SearchResult:
    notes: list[NoteHit]
    hits: list[Hit]
    # True when no message held every term and any term was enough.
    broadened: bool


def query_terms(query: str) -> list[str]:
    """Quoted phrases and bare words; FTS5 operators and punctuation are dropped."""
    phrases = [p.strip() for p in re.findall(r'"([^"]*)"', query) if p.strip()]
    rest = re.sub(r'"[^"]*"?', " ", query)
    words = [w for w in re.findall(r"\w+", rest) if w.upper() not in ("AND", "OR", "NOT", "NEAR")]
    return phrases + words


def _match_expression(terms: list[str], any_term: bool) -> str:
    quoted = ['"' + term.replace('"', '""') + '"' for term in terms]
    return (" OR " if any_term else " AND ").join(quoted)


_SAID = "m.conversation_id = c.id AND m.said IS NOT NULL"
# ``updated_at`` here is when something was last said (not ``conversations.last_activity_at``, which turns and
# shown-only messages move too); ``messages_said_by_conversation`` makes it and ``started_at`` one lookup each.
_UPDATED_AT = f"(SELECT max(m.at) FROM messages m WHERE {_SAID})"
_CONVERSATIONS = (
    "SELECT c.id, c.origin, c.title, c.topic_id, t.title AS topic_title, t.state AS topic_state,"
    f" (SELECT min(m.at) FROM messages m WHERE {_SAID}) AS started_at,"
    f" {_UPDATED_AT} AS updated_at,"
    f" (SELECT count(*) FROM messages m WHERE {_SAID}) AS message_count,"
    f" (SELECT m.said FROM messages m WHERE {_SAID} ORDER BY (m.role != 'user'), m.at, m.id LIMIT 1) AS preview,"
    " (SELECT l.external_id FROM connector_links l WHERE l.conversation_id = c.id AND l.connector = 'discord')"
    " AS thread_id"
    " FROM conversations c JOIN topics t ON t.id = c.topic_id"
    f" WHERE EXISTS (SELECT 1 FROM messages m WHERE {_SAID})"
)


def _message(m) -> Message:
    return Message(m.id, m.conversation_id, "assistant" if m.role == "agent" else m.role, m.at, m.said)


class ConversationArchive:
    """The past of a set of topics: what was said in their conversations, and their notes.

    *topic_id* is the topic it is for. *scope* lists the topics it covers
    (default: *topic_id* alone; None in ``for_conversation``: every topic).
    *rank* orders search and recent results by topic, first ones first
    (default: *topic_id*).
    """

    _ALL = object()

    def __init__(
        self, store: Store, topic_id: str, *, scope: list[str] | None | object = _ALL, rank: list[str] | None = None,
    ) -> None:
        self._store = store
        self._db = store.db
        self.topic_id = topic_id
        self.scope: list[str] | None = [topic_id] if scope is ConversationArchive._ALL else scope  # type: ignore[assignment]
        self.rank: list[str] = [topic_id] if rank is None else rank

    def _in_scope(self, column: str = "c.topic_id") -> tuple[str, tuple]:
        if self.scope is None:
            return "", ()
        return f"{column} IN ({','.join('?' * len(self.scope)) or 'NULL'})", tuple(self.scope)

    # --- Reading ---

    def _conversations(self, where: str = "", params: tuple = (), order: str = "", limit: int | None = None,
                       order_params: tuple = ()) -> list[Conversation]:
        scope, scope_params = self._in_scope()
        clauses = [w for w in (scope, where) if w]
        filters = "".join(f" AND {w}" for w in clauses)
        params = (*scope_params, *params)
        if limit is not None:
            # The page first, on what it is ordered by alone; then the counts and previews of its rows only.
            ids = [r[0] for r in self._db.all(
                f"SELECT c.id, {_UPDATED_AT} AS updated_at FROM conversations c JOIN topics t ON t.id = c.topic_id"
                f" WHERE EXISTS (SELECT 1 FROM messages m WHERE {_SAID}){filters} {order} LIMIT ?",
                (*params, *order_params, limit))]
            if not ids:
                return []
            rows = {r["id"]: r for r in self._db.all(
                _CONVERSATIONS + f" AND c.id IN ({','.join('?' * len(ids))})", tuple(ids))}
            return [self._conversation(rows[i]) for i in ids if i in rows]
        rows = self._db.all(_CONVERSATIONS + filters + (f" {order}" if order else ""), (*params, *order_params))
        return [self._conversation(r) for r in rows]

    def _conversation(self, r: sqlite3.Row) -> Conversation:
        p = self._db.privacy
        return Conversation(
            id=r["id"], kind=r["origin"], title=p.decrypt(r["title"]), started_at=r["started_at"],
            updated_at=r["updated_at"], message_count=r["message_count"], preview=p.decrypt(r["preview"]) or "",
            thread_id=r["thread_id"], topic_id=r["topic_id"], topic=p.decrypt(r["topic_title"]),
        )

    def conversation(self, conversation: str) -> Conversation | None:
        """A conversation by its id, or by a connector's id for it (a Discord thread)."""
        found = self._conversations("c.id = ?", (conversation,))
        if not found:
            found = self._conversations(
                "c.id IN (SELECT conversation_id FROM connector_links WHERE external_id = ?)", (conversation,),
            )
        return found[0] if found else None

    def recent(self, limit: int = 10, include_hidden: bool = False) -> list[Conversation]:
        """By *rank* (this topic's first), open topics before closed, then newest first."""
        hidden = "" if include_hidden else f"c.origin NOT IN ({','.join('?' * len(HIDDEN_KINDS))})"
        return self._conversations(
            hidden, () if include_hidden else HIDDEN_KINDS,
            f"ORDER BY {rank_order('c.topic_id', self.rank)}, t.state = 'closed', updated_at DESC", limit,
            order_params=tuple(self.rank),
        )

    def conversations_since(self, since: float) -> list[Conversation]:
        """Conversations with something said after *since*, newest first, tidy-ups excluded."""
        return self._conversations(
            f"c.origin NOT IN ({','.join('?' * len(HIDDEN_KINDS))}) AND EXISTS "
            f"(SELECT 1 FROM messages m WHERE {_SAID} AND m.at > ?)",
            (*HIDDEN_KINDS, since), "ORDER BY updated_at DESC",
        )

    def messages(self, conversation: str) -> list[Message]:
        """What was said in a conversation of this topic (by its id or a connector's id), in order."""
        scope, scope_params = self._in_scope("topic_id")
        row = self._db.one(
            "SELECT id FROM conversations WHERE " + (f"{scope} AND " if scope else "") + "(id=? OR id IN"
            " (SELECT conversation_id FROM connector_links WHERE external_id=?)) ORDER BY id=? DESC LIMIT 1",
            (*scope_params, conversation, conversation, conversation),
        )
        return [_message(m) for m in self._store.messages.said_in(row["id"])] if row else []

    def last_message_at(self) -> float | None:
        """When anything was last said to or by the agent, tidy-ups included."""
        scope, params = self._in_scope()
        return self._db.one(
            "SELECT max(m.at) FROM messages m JOIN conversations c ON c.id = m.conversation_id"
            " WHERE m.said IS NOT NULL" + (f" AND {scope}" if scope else ""),
            params,
        )[0]

    def last_tidy_at(self) -> float | None:
        """When the last memory tidy-up started (its first message)."""
        scope, params = self._in_scope()
        return self._db.one(
            "SELECT max(first) FROM (SELECT min(m.at) AS first FROM messages m"
            " JOIN conversations c ON c.id = m.conversation_id"
            " WHERE c.origin = 'memory' AND m.said IS NOT NULL" + (f" AND {scope}" if scope else "") + " GROUP BY c.id)",
            params,
        )[0]

    def chars_since(self, since: float) -> int:
        """Characters exchanged with people after *since*: no wake-ups or tidy-ups."""
        scope, params = self._in_scope()
        return self._db.one(
            "SELECT coalesce(sum(length(m.said)), 0) FROM messages m JOIN conversations c ON c.id = m.conversation_id"
            f" WHERE m.at > ? AND m.kind IN ({','.join('?' * len(PEOPLE_KINDS))})" + (f" AND {scope}" if scope else ""),
            (since, *PEOPLE_KINDS, *params),
        )[0]

    # --- Search ---

    def search(
        self, query: str, limit: int = 5, after: float | None = None, before: float | None = None,
    ) -> SearchResult:
        """Best-matching notes and conversations for *query*.

        Every term must match; when nothing does, any term will. Each
        conversation appears once, at its best-matching message, and those of
        Claub's own wake-ups rank below conversations with people. Notes are
        searched only without a date filter.
        """
        terms = query_terms(query)
        if not terms:
            return SearchResult([], [], False)
        for any_term in (False, True):
            expression = _match_expression(terms, any_term)
            notes = self._notes(expression) if after is None and before is None else []
            hits = self._search_messages(expression, limit, after, before)
            if notes or hits or len(terms) == 1:
                return SearchResult(notes, hits, any_term)
        return SearchResult([], [], True)

    def _search_messages(self, expression: str, limit: int, after: float | None, before: float | None) -> list[Hit]:
        rows = self._store.messages.search(
            None, expression, scan=_SCAN_LIMIT, exclude_origins=HIDDEN_KINDS,
            demote_origins=DEMOTED_KINDS, after=after, before=before, topic_ids=self.scope, rank=self.rank,
        )
        best: dict[str, object] = {}
        for row in rows:
            best.setdefault(row.message.conversation_id, row)
            if len(best) >= limit:
                break
        conversations = {
            c.id: c for c in self._conversations(f"c.id IN ({','.join('?' * len(best))})", tuple(best))
        } if best else {}
        return [
            Hit(conversation=conversations[cid], message=_message(row.message), snippet=row.snippet)
            for cid, row in best.items() if cid in conversations
        ]

    # --- Notes ---

    def _notes(self, expression: str) -> list[NoteHit]:
        return self._store.notes.search(None, expression, limit=3, rank=self.rank, topic_ids=self.scope)

    def sync_notes(self, workspace: Path) -> None:
        """Re-index the workspace's ``memory/**/*.md`` files that changed, as this archive's topic's notes."""
        self._store.notes.sync(self.topic_id, workspace)


class ArchiveRegistry:
    """Archive views: one agent's topics (heartbeat, tidy-ups), or every topic ranked for a conversation."""

    def __init__(
        self, store: Store, private_machines: Callable[[], Iterable[str]] = tuple,
        isolated_machines: Callable[[], Iterable[str]] = tuple,
    ) -> None:
        self.store = store
        # Private machines (``machines.is_private``): hidden from every other topic (including other private
        # machines). Isolated machines (``machines.is_isolated``): see only their own machine's subtree.
        self.private_machines = private_machines
        self.isolated_machines = isolated_machines

    def get(self, agent: str) -> ConversationArchive:
        """The agent's top-level topic and the topics below it."""
        if not re.fullmatch(r"[A-Za-z0-9_-]+", agent):
            raise ValueError(f"invalid agent name {agent!r}")
        topic_id = self.store.topics.id_of(agent)
        return ConversationArchive(self.store, topic_id, scope=self.store.topics.subtree(topic_id))

    def for_conversation(self, agent: str, conversation: str | None) -> ConversationArchive:
        """Every topic *conversation* may search, ranked for *conversation*: its topic, then its ancestors, then the
        rest. A conversation the store does not know (the debug CLI's) ranks from the agent's top-level topic."""
        found = self.store.conversations.get(conversation) if conversation else None
        topic_id = found.topic_id if found else self.store.topics.id_of(agent)
        rank = [t.id for t in reversed(self.store.topics.chain(topic_id))]
        return ConversationArchive(self.store, topic_id, scope=self._visible_from(topic_id), rank=rank)

    def _visible_from(self, topic_id: str) -> list[str] | None:
        """The topics *topic_id*'s conversations may search and read: only its own machine's subtree when it is on an
        isolated machine; otherwise every non-private topic plus *topic_id*'s own private machine's subtree (never
        another private machine's)."""
        for name in self.isolated_machines():
            top = self.store.topics.machine_topic(name)
            if top is not None:
                subtree = self.store.topics.subtree(top.id)
                if topic_id in subtree:
                    return subtree
        hidden: set[str] = set()
        for name in self.private_machines():
            top = self.store.topics.machine_topic(name)
            if top is not None:
                subtree = self.store.topics.subtree(top.id)
                if topic_id not in subtree:
                    hidden.update(subtree)
        if not hidden:
            return None
        return [t.id for t in self.store.topics.all() if t.id not in hidden]

    def note_path(self, layout, topic_id: str, path: str) -> Path | None:
        """The file a note of *topic_id* is in (its *path* is relative to that topic's folder)."""
        try:
            return layout.folder_path(topic_id) / path
        except LookupError:
            return None

    def sync_notes(self, layout, agents: list[str] | None = None) -> None:
        """Bring the notes index of every topic (of *agents*' top-level topics, when given) up to date.

        The tree is read once: each topic's agent (``Topics.agent_of``) and folder (``Layout.folder_path``: in
        its machine's folder beside the workspace when its top-level topic is a machine's) come from it. It
        reads the files and blocks; the memory tools run it in a thread.
        """
        topics = {t.id: t for t in self.store.topics.all()}
        for topic in topics.values():
            agent, top = None, topic
            current, steps = topic, 0
            while current is not None and steps <= 1000:
                if agent is None and current.agent is not None:
                    agent = current.agent
                parent = topics.get(current.parent_id) if current.parent_id is not None else None
                if parent is not None and parent.parent_id is None:
                    top = current  # the child of the root: the top-level topic
                current, steps = parent, steps + 1
            if agent is None or (agents is not None and agent not in agents) or not topic.folder:
                continue
            machine = top.machine if top.parent_id is not None else None
            self.store.notes.sync(topic.id, layout.folder_in(topic.folder, machine))

    def close(self) -> None:
        """Nothing to close: the store owns the connection."""
