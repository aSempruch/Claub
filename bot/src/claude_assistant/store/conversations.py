"""Conversations and the connector links that name them.

The core assigns every conversation its id (``c_`` + ULID) when it is
created. What a connector calls it (a Discord thread's snowflake; the app
calls it by its core id) is a row in ``connector_links``; a connector owns a
conversation exactly when such a row exists. A conversation has at most one
link per connector, and an external id names at most one conversation.

``updated_at`` is when the conversation was created or last got a message
(clients sort by it); titles, models and generations leave it alone.
"""
from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from claude_assistant.store.db import Database
from claude_assistant.store.derive import LIVE_S, Derived, Facts, derive
from claude_assistant.store.ids import new_id

ORIGINS = ("chat", "quick", "voice", "schedule", "heartbeat", "reminder", "memory", "agent", "api", "subagent")
# What the runtime is doing with a conversation (whether it is closed is ``closed_by``).
STATES = ("running", "queued", "waiting", "scheduled", "idle")
# Origins whose conversations clients and memory search do not list. A subagent's (``subagents``) is seen only
# through its parent's card.
HIDDEN_ORIGINS = ("memory", "subagent")
# Protocol v2 shows the conversations the app connector has (plan step 4, decision 6).
SHOWN_CONNECTOR = "app"
_SHOWN = ("c.hidden = 0 AND EXISTS (SELECT 1 FROM connector_links l"
          f" WHERE l.conversation_id = c.id AND l.connector = '{SHOWN_CONNECTOR}')")
# ``closed_by`` of a conversation its topic's close closed (``close:<topic id>``); any other value is the
# trash (``trash``, or ``user`` from before the trash was named), whose ``closed_at`` is when it went there.
TOPIC_CLOSE = "close:"
TRASH = "trash"
_TRASHED = f"(c.closed_by IS NOT NULL AND c.closed_by NOT LIKE '{TOPIC_CLOSE}%')"
# How long an ephemeral conversation stays after it went quiet (``expired``).
EPHEMERAL_S = 86400.0
# Ids per IN (...) list.
_CHUNK = 400


def _chunks(ids: Sequence[str]) -> Iterable[list[str]]:
    for i in range(0, len(ids), _CHUNK):
        yield list(ids[i:i + _CHUNK])


def _marks(ids: Sequence) -> str:
    return ",".join("?" * len(ids)) or "NULL"


def pinned_ids(db: Database, kind: str) -> list[str]:
    """The ids of *kind* (``topic`` or ``conversation``) in the instance's pins (``settings['pins']``)."""
    row = db.one("SELECT value FROM settings WHERE key='pins'")
    if row is None:
        return []
    try:
        items = json.loads(row["value"]).get("items", [])
    except (ValueError, AttributeError):
        return []
    return [i["id"] for i in items if isinstance(i, dict) and i.get("kind") == kind and isinstance(i.get("id"), str)]


def restamp_topics(db: Database, topic_ids: Iterable[str]) -> None:
    """Give each topic a new ``seq`` (its ``older`` count changed), without restamping its conversations.

    ``touched`` would restamp every conversation in it (``v3_topics_paths``),
    so the stamp is drawn here as the triggers draw it.
    """
    with db.transaction():
        for tid in dict.fromkeys(topic_ids):
            db.execute("INSERT INTO changes(kind, ref, at) VALUES ('stamp.topic', ?, ?)", (tid, time.time()))
            db.execute("UPDATE topics SET seq = last_insert_rowid() WHERE id=?", (tid,))
            db.execute("DELETE FROM changes WHERE seq = last_insert_rowid()")


def restamp_topics_of(db: Database, conversation_ids: Iterable[str]) -> None:
    rows = [db.one("SELECT topic_id FROM conversations WHERE id=?", (cid,)) for cid in conversation_ids]
    restamp_topics(db, [r["topic_id"] for r in rows if r is not None])


def revive(db: Database, conversation_id: str, at: float) -> None:
    """A message at *at* came to an open conversation outside the lists: it is live again (``derive``'s
    24-hour rule), said at once rather than at the next sweep, so its topic's ``older`` count drops."""
    if time.time() - at >= LIVE_S:
        return
    with db.transaction():
        if db.execute(
                "UPDATE conversations SET live=1 WHERE id=? AND live=0 AND closed_by IS NULL"
                " AND EXISTS (SELECT 1 FROM topics t WHERE t.id = conversations.topic_id AND t.state = 'open')",
                (conversation_id,)).rowcount:
            restamp_topics_of(db, [conversation_id])


class LinkConflict(ValueError):
    """The external id names another conversation, or the conversation already has another id there."""


@dataclass(frozen=True)
class Conversation:
    id: str
    topic_id: str
    origin: str
    title: str | None
    title_provisional: bool
    state: str
    pinned: bool
    hidden: bool
    model_override: str | None
    generation: int
    context_pct: float | None
    last_turn_at: float | None
    created_at: float
    updated_at: float
    # Who closed it: ``close:<topic id>`` when its topic's close did, else it is in the trash (``TRASH``);
    # None while it is open. ``closed_at`` is when (for the trash, when it went there).
    closed_by: str | None = None
    closed_at: float | None = None
    # Schema 3 (the change feed): the row's latest stamp, the read mark (a
    # ``messages.id``), what the feed last announced as live, the newest message or turn.
    seq: int = field(default=0, compare=False)
    read_through: int | None = field(default=None, compare=False)
    live: bool = field(default=False, compare=False)
    last_activity_at: float | None = field(default=None, compare=False)
    # Schema 7: the directory it starts in, when it names its own (else its topic's ``start_dir``).
    start_dir: str | None = None
    # Schema 8: its own voice model, ahead of its topic's ``voice.model``.
    voice_model_override: str | None = None
    # Schema 11: its process's live background tasks (``set_background``), each ``{id, description, kind,
    # started_at}``; empty when none.
    background: tuple[dict, ...] = field(default=(), compare=False)
    # Schema 12: the links pinned at its top (``pin_link``), each ``{url, title, at}``, in the order pinned.
    pinned_links: tuple[dict, ...] = field(default=(), compare=False)
    # Schema 15: the model its last turn ran on, as the API named it (``touch``); None before one.
    model: str | None = None
    # Schema 19: its own effort level, ahead of its topic's ``effort`` (protocol 2.23).
    effort_override: str | None = None
    # Schema 21: ephemeral (protocol 2.32): its topic's ``ephemeral`` setting was on when it was made; the apps
    # leave it out of Recent and ``expired`` finds it a day after it went quiet, unless ``set_ephemeral`` kept it.
    ephemeral: bool = False
    # Schema 27: it was kept (``set_ephemeral`` false), so its topic's ``quiet`` does not apply to it.
    kept: bool = False
    # Schema 23 (protocol 2.37): the user's messages its running turn has not taken in yet (``set_waiting``).
    waiting: int = 0
    # Schema 24 (protocol 2.38): the effort its calls run on, beside ``voice_model_override``; None: medium.
    voice_effort_override: str | None = None
    # Schema 22: a subagent's parent, the conversation whose agent started it (``subagents``); None for the rest.
    parent_id: str | None = None

    @property
    def trashed(self) -> bool:
        return self.closed_by is not None and not self.closed_by.startswith(TOPIC_CLOSE)

    @property
    def trashed_at(self) -> float | None:
        return self.closed_at if self.trashed else None


def _conversation(row: sqlite3.Row, privacy=None) -> Conversation:
    dec = privacy.decrypt if privacy is not None else (lambda v: v)
    return Conversation(
        id=row["id"], topic_id=row["topic_id"], origin=row["origin"], title=dec(row["title"]),
        title_provisional=bool(row["title_provisional"]), state=row["state"], pinned=bool(row["pinned"]),
        hidden=bool(row["hidden"]), model_override=row["model_override"], generation=row["generation"],
        context_pct=row["context_pct"], last_turn_at=row["last_turn_at"],
        created_at=row["created_at"], updated_at=row["updated_at"],
        closed_by=row["closed_by"], closed_at=row["closed_at"],
        seq=row["seq"], read_through=row["read_through"], live=bool(row["live"]),
        last_activity_at=row["last_activity_at"] if row["last_activity_at"] is not None else row["updated_at"],
        start_dir=row["start_dir"], voice_model_override=row["voice_model_override"],
        background=_json_list(dec(row["background"])), pinned_links=_json_list(dec(row["pinned_links"])),
        model=row["model"], effort_override=row["effort_override"], ephemeral=bool(row["ephemeral"]),
        kept=bool(row["kept"]),
        waiting=int(row["waiting"]), voice_effort_override=row["voice_effort_override"],
        parent_id=row["parent_id"],
    )


# Pinned links: how many one conversation keeps (pinning one more drops the oldest) and their sizes.
MAX_PINNED_LINKS = 8
MAX_LINK_URL = 2048
MAX_LINK_TITLE = 80


def clean_link(url: object, title: object = None) -> tuple[str, str]:
    """A pinnable (url, title): an http(s) URL, a title of at most ``MAX_LINK_TITLE`` characters (default: the
    URL's host and path); ``ValueError`` saying what is wrong."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("A pinned link needs a url.")
    url = url.strip()
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(f"{url!r} is not an http(s) link.")
    if len(url) > MAX_LINK_URL:
        raise ValueError(f"A pinned link is at most {MAX_LINK_URL} characters.")
    if title is not None and not isinstance(title, str):
        raise ValueError("A pinned link's title is text.")
    text = " ".join((title or "").split()) or (parts.netloc + parts.path.rstrip("/"))
    return url, text if len(text) <= MAX_LINK_TITLE else text[:MAX_LINK_TITLE - 1] + "…"


def _json_list(stored: str | None) -> tuple[dict, ...]:
    if not stored:
        return ()
    try:
        tasks = json.loads(stored)
    except ValueError:
        return ()
    return tuple(t for t in tasks if isinstance(t, dict)) if isinstance(tasks, list) else ()


class Conversations:
    def __init__(self, db: Database) -> None:
        self._db = db

    def create(
        self, topic_id: str, origin: str, *, link: tuple[str, str | None] | None = None,
        title: str | None = None, title_provisional: bool = False, start_dir: str | None = None,
        conversation_id: str | None = None, parent_id: str | None = None,
    ) -> Conversation:
        """A new conversation in *topic_id*, with its connector *link* in the same transaction (an external id
        of None: the connector calls it by its core id, as the app does), starting in *start_dir* if given.
        It is *conversation_id* when given: the id reserved for a prepared agent (``AgentRuntime.prepare``).
        A subagent's (origin ``subagent``) names its *parent_id* and is always ephemeral: it goes a day after it
        went quiet (``expired``)."""
        if origin not in ORIGINS:
            raise ValueError(f"unknown origin {origin!r}")
        now = time.time()
        conversation_id = conversation_id or new_id("c", now)
        with self._db.transaction():
            priv = self._db.privacy.is_private_topic(topic_id)
            stored_title = self._db.privacy.encrypt(priv, title)
            self._db.execute(
                "INSERT INTO conversations(id, topic_id, origin, title, title_provisional, hidden,"
                " created_at, updated_at, last_activity_at, live, start_dir, ephemeral, parent_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)",
                (conversation_id, topic_id, origin, stored_title, int(title_provisional and title is not None),
                 int(origin in HIDDEN_ORIGINS), now, now, now, start_dir,
                 int(origin == "subagent" or self._ephemeral_topic(topic_id)), parent_id),
            )
            if link is not None:
                self.link(conversation_id, link[0], link[1] or conversation_id)
            return self._get(conversation_id)

    def _ephemeral_topic(self, topic_id: str) -> bool:
        """The topic's ``ephemeral`` setting after inheritance: the nearest topic up its chain that sets it."""
        row = self._db.one(
            "WITH RECURSIVE up(id, parent_id, settings, depth) AS ("
            " SELECT id, parent_id, settings, 0 FROM topics WHERE id=?"
            " UNION ALL SELECT t.id, t.parent_id, t.settings, up.depth + 1 FROM topics t JOIN up ON t.id = up.parent_id)"
            " SELECT json_extract(settings, '$.ephemeral') AS on_ FROM up"
            " WHERE json_type(settings, '$.ephemeral') IN ('true', 'false') ORDER BY depth LIMIT 1",
            (topic_id,))
        return bool(row is not None and row["on_"])

    def set_ephemeral(self, conversation_id: str, ephemeral: bool) -> None:
        """Make the conversation ephemeral, or keep it (false: an ordinary one from now on, whose replies count
        even in a ``quiet`` topic)."""
        self._db.execute("UPDATE conversations SET ephemeral=?, kept=? WHERE id=?",
                         (int(ephemeral), int(not ephemeral), conversation_id))

    def expired(self, now: float | None = None, idle_s: float = EPHEMERAL_S) -> list[Conversation]:
        """Ephemeral conversations quiet for *idle_s*, with nothing still going on in them: no turn or background
        task, no open reminder, active schedule or pending continuation, and not pinned. Unread ones go too."""
        now = time.time() if now is None else now
        pinned = pinned_ids(self._db, "conversation")
        rows = self._db.all(
            "SELECT c.* FROM conversations c WHERE c.ephemeral = 1 AND c.state = 'idle' AND c.background IS NULL"
            " AND coalesce(c.last_activity_at, c.updated_at) <= ?"
            " AND NOT EXISTS (SELECT 1 FROM reminders r WHERE r.conversation_id = c.id AND r.state IN ('open', 'snoozed'))"
            " AND NOT EXISTS (SELECT 1 FROM schedules s WHERE s.conversation_id = c.id AND s.state = 'active')"
            " AND NOT EXISTS (SELECT 1 FROM continuations k WHERE k.conversation_id = c.id AND k.state = 'pending')"
            # A subagent waits while its parent is doing something.
            " AND NOT EXISTS (SELECT 1 FROM conversations p WHERE p.id = c.parent_id"
            " AND (p.state != 'idle' OR p.background IS NOT NULL))"
            + (f" AND c.id NOT IN ({_marks(pinned)})" if pinned else ""),
            [now - idle_s, *pinned])
        return [self._row_conv(r) for r in rows]

    def _row_conv(self, row: sqlite3.Row) -> Conversation:
        return _conversation(row, self._db.privacy)

    def delete(self, conversation_id: str) -> list[tuple[str, str | None, str]]:
        """Delete the conversation and everything recorded of it (messages, turns, sessions, links, its finished
        reminders); its attachments' rows lose their message and the orphan sweep removes them. Returns the
        sessions it had, ``(session_id, cwd, backend)``, so their transcripts can go too; ``KeyError`` when
        there is no such conversation. The feed announces the deletion (``deleted``)."""
        with self._db.transaction():
            row = self._db.one("SELECT topic_id FROM conversations WHERE id=?", (conversation_id,))
            if row is None:
                raise KeyError(conversation_id)
            was_private = self._db.privacy.is_private_topic(row["topic_id"])
            # Its subagents go with it (their rows by the foreign key), their transcripts too.
            family = [conversation_id, *(r["id"] for r in self._db.all(
                "SELECT id FROM conversations WHERE parent_id=?", (conversation_id,)))]
            sessions = [(r["session_id"], r["cwd"], r["backend"] or "claude") for r in self._db.all(
                f"SELECT session_id, cwd, backend FROM sessions WHERE conversation_id IN ({_marks(family)})", family)]
            self._db.execute(f"DELETE FROM reminders WHERE conversation_id IN ({_marks(family)})", family)
            self._db.execute("DELETE FROM conversations WHERE parent_id=?", (conversation_id,))
            self._db.execute("DELETE FROM conversations WHERE id=?", (conversation_id,))
            restamp_topics(self._db, [row["topic_id"]])
            if was_private:
                self._db.privacy.search_index.invalidate_messages()
            return sessions

    def get(self, conversation_id: str) -> Conversation | None:
        row = self._db.one("SELECT * FROM conversations WHERE id=?", (conversation_id,))
        return self._row_conv(row) if row else None

    def children(self, conversation_id: str) -> list[Conversation]:
        """The subagents of *conversation_id*, oldest first."""
        return [self._row_conv(r) for r in self._db.all(
            "SELECT * FROM conversations WHERE parent_id=? ORDER BY created_at, id", (conversation_id,))]

    def get_many(self, ids: Iterable[str]) -> dict[str, Conversation]:
        """The conversations among *ids* that exist, by id (``get`` for many, a query per 400)."""
        out: dict[str, Conversation] = {}
        for chunk in _chunks(list(dict.fromkeys(ids))):
            for row in self._db.all(f"SELECT * FROM conversations WHERE id IN ({_marks(chunk)})", chunk):
                out[row["id"]] = self._row_conv(row)
        return out

    def _get(self, conversation_id: str) -> Conversation:
        conversation = self.get(conversation_id)
        if conversation is None:
            raise KeyError(conversation_id)
        return conversation

    def by_link(self, connector: str, external_id: str) -> Conversation | None:
        row = self._db.one(
            "SELECT c.* FROM connector_links l JOIN conversations c ON c.id = l.conversation_id"
            " WHERE l.connector=? AND l.external_id=?",
            (connector, str(external_id)),
        )
        return self._row_conv(row) if row else None

    def get_or_create_by_link(
        self, connector: str, external_id: str, *, topic_id: str, origin: str,
    ) -> Conversation:
        """The conversation *connector* calls *external_id*, created in *topic_id* if there is none.

        One transaction, so two messages racing for a brand-new thread get
        one conversation and one link.
        """
        with self._db.transaction():
            existing = self.by_link(connector, external_id)
            if existing is not None:
                return existing
            return self.create(topic_id, origin, link=(connector, str(external_id)))

    def link(self, conversation_id: str, connector: str, external_id: str) -> None:
        """Record that *connector* calls the conversation *external_id*; a repeat is a no-op."""
        external_id = str(external_id)
        with self._db.transaction():
            row = self._db.one(
                "SELECT conversation_id FROM connector_links WHERE connector=? AND external_id=?",
                (connector, external_id),
            )
            if row is not None:
                if row["conversation_id"] == conversation_id:
                    return
                raise LinkConflict(f"{connector} {external_id} already names {row['conversation_id'] or 'a topic'}")
            other = self.external_id(conversation_id, connector)
            if other is not None:
                raise LinkConflict(f"{conversation_id} is already {connector} {other}")
            self._db.execute(
                "INSERT INTO connector_links(connector, external_id, conversation_id, created_at)"
                " VALUES (?, ?, ?, ?)",
                (connector, external_id, conversation_id, time.time()),
            )

    def external_id(self, conversation_id: str, connector: str) -> str | None:
        """What *connector* calls the conversation, or None when it has no link there."""
        row = self._db.one(
            "SELECT external_id FROM connector_links WHERE conversation_id=? AND connector=?",
            (conversation_id, connector),
        )
        return row["external_id"] if row else None

    def links(self, conversation_id: str) -> dict[str, str]:
        """Every connector's name for the conversation: ``{connector: external_id}``."""
        rows = self._db.all(
            "SELECT connector, external_id FROM connector_links WHERE conversation_id=? ORDER BY created_at, connector",
            (conversation_id,),
        )
        return {r["connector"]: r["external_id"] for r in rows}

    def links_many(self, ids: Iterable[str]) -> dict[str, dict[str, str]]:
        """``links`` of each of *ids* (``{}`` for one without any), a query per 400."""
        out: dict[str, dict[str, str]] = {i: {} for i in dict.fromkeys(ids)}
        for chunk in _chunks(list(out)):
            for row in self._db.all(
                    "SELECT conversation_id, connector, external_id FROM connector_links"
                    f" WHERE conversation_id IN ({_marks(chunk)}) ORDER BY created_at, connector", chunk):
                out[row["conversation_id"]][row["connector"]] = row["external_id"]
        return out

    def linked_to(
        self, connector: str, *, topic_id: str | None = None, topic_ids: list[str] | None = None,
        limit: int = 50, before: float | None = None, include_closed: bool = True,
    ) -> list[tuple[Conversation, str]]:
        """The conversations *connector* has (in *topic_id*, or any of *topic_ids*), with its id for each.

        Newest ``updated_at`` first; ``before`` is the previous page's oldest ``updated_at``.
        """
        sql = (
            "SELECT c.*, l.external_id FROM connector_links l JOIN conversations c ON c.id = l.conversation_id"
            " WHERE l.connector=?"
        )
        args: list = [connector]
        if topic_id is not None:
            topic_ids = [topic_id]
        if topic_ids is not None:
            sql += f" AND c.topic_id IN ({','.join('?' * len(topic_ids)) or 'NULL'})"
            args.extend(topic_ids)
        if not include_closed:
            sql += " AND c.closed_by IS NULL"
        if before is not None:
            sql += " AND c.updated_at < ?"
            args.append(before)
        sql += " ORDER BY c.updated_at DESC, c.rowid DESC LIMIT ?"
        args.append(limit)
        return [(self._row_conv(r), r["external_id"]) for r in self._db.all(sql, args)]

    def set_title(self, conversation_id: str, title: str, *, provisional: bool = False) -> None:
        """Title the conversation. A provisional title never replaces a final one."""
        guard = " AND (title IS NULL OR title_provisional=1)" if provisional else ""
        priv = self._db.privacy.is_private_conversation(conversation_id)
        stored_title = self._db.privacy.encrypt(priv, title)
        self._db.execute(
            f"UPDATE conversations SET title=?, title_provisional=? WHERE id=?{guard}",
            (stored_title, int(provisional), conversation_id),
        )

    def touch(self, conversation_id: str, *, context_pct: float | None = None, model: str | None = None,
              at: float | None = None) -> None:
        """Note a turn that ended at *at* (default now), with the context reading it left and the model it ran
        on, if known."""
        at = time.time() if at is None else at
        self._db.execute(
            "UPDATE conversations SET last_turn_at=?, context_pct=COALESCE(?, context_pct), model=COALESCE(?, model)"
            " WHERE id=?",
            (at, context_pct, model, conversation_id),
        )

    def set_context(self, conversation_id: str, pct: float | None) -> None:
        """Replace a stale reading after compaction without changing the last activity time."""
        self._db.execute("UPDATE conversations SET context_pct=? WHERE id=?", (pct, conversation_id))

    def bump_generation(self, conversation_id: str) -> int:
        """Start the conversation's next generation (``/clear``); returns it."""
        with self._db.transaction():
            cursor = self._db.execute(
                "UPDATE conversations SET generation=generation+1, context_pct=NULL WHERE id=?",
                (conversation_id,),
            )
            if cursor.rowcount == 0:
                raise KeyError(conversation_id)
            return self._get(conversation_id).generation

    def generation(self, conversation_id: str) -> int:
        row = self._db.one("SELECT generation FROM conversations WHERE id=?", (conversation_id,))
        if row is None:
            raise KeyError(conversation_id)
        return row["generation"]

    def set_state(self, conversation_id: str, state: str) -> None:
        """What the runtime is doing with the conversation: ``queued``, ``running`` or ``idle``."""
        if state not in STATES:
            raise ValueError(f"unknown conversation state {state!r}")
        self._db.execute("UPDATE conversations SET state=? WHERE id=?", (state, conversation_id))

    def restore(self, conversation_id: str) -> bool:
        """Take the conversation out of the trash, or open it again where its topic's close closed it
        (a message arrived in it); whether it was either.

        It is back in the lists: ``live`` says so at once, and its topic's
        counts are announced.
        """
        with self._db.transaction():
            reopened = self._db.execute(
                "UPDATE conversations SET closed_by=NULL, closed_at=NULL, live=1 WHERE id=? AND closed_by IS NOT NULL",
                (conversation_id,),
            ).rowcount > 0
            if reopened:
                restamp_topics_of(self._db, [conversation_id])
            return reopened

    def set_waiting(self, conversation_id: str, count: int) -> None:
        """How many of the user's messages wait for its running turn to take them in; a change is announced."""
        self._db.execute("UPDATE conversations SET waiting=? WHERE id=? AND waiting IS NOT ?",
                         (count, conversation_id, count))

    def set_background(self, conversation_id: str, tasks: list[dict]) -> None:
        """Its process's live background tasks now (none: ``[]``); a change is announced in the feed."""
        stored = json.dumps(tasks, separators=(",", ":")) if tasks else None
        if self._db.privacy.is_private_conversation(conversation_id):
            row = self._db.one("SELECT background FROM conversations WHERE id=?", (conversation_id,))
            if row is not None and self._db.privacy.decrypt(row["background"]) == stored:
                return
            self._db.execute("UPDATE conversations SET background=? WHERE id=?",
                             (self._db.privacy.encrypt(True, stored), conversation_id))
            return
        self._db.execute("UPDATE conversations SET background=? WHERE id=? AND background IS NOT ?",
                         (stored, conversation_id, stored))

    def pin_link(self, conversation_id: str, url: str, title: str | None = None, *, at: float | None = None) -> tuple[dict, ...]:
        """Pin *url* at the conversation's top (``clean_link`` checks it; ``ValueError``). A link already pinned
        keeps its place and takes the new title; past ``MAX_PINNED_LINKS`` the oldest goes. Returns them all."""
        url, title = clean_link(url, title)
        with self._db.transaction():
            current = self.get(conversation_id)
            if current is None:
                raise LookupError(conversation_id)
            links = [dict(link) for link in current.pinned_links]
            same = next((link for link in links if link.get("url") == url), None)
            if same is not None:
                same["title"] = title
            else:
                links.append({"url": url, "title": title, "at": time.time() if at is None else at})
            return self._set_pinned_links(conversation_id, links[-MAX_PINNED_LINKS:])

    def unpin_link(self, conversation_id: str, url: str) -> bool:
        """Unpin *url*; whether it was pinned."""
        with self._db.transaction():
            current = self.get(conversation_id)
            if current is None:
                raise LookupError(conversation_id)
            links = [link for link in current.pinned_links if link.get("url") != str(url).strip()]
            if len(links) == len(current.pinned_links):
                return False
            self._set_pinned_links(conversation_id, links)
            return True

    def set_pinned_links(self, conversation_id: str, links: Sequence[dict]) -> tuple[dict, ...]:
        """Its pinned links are *links* now (the app's reorder or unpin): each ``{url, title}``, checked by
        ``clean_link``; one pinned before keeps when it was pinned. ``ValueError`` for a bad one or too many."""
        if len(links) > MAX_PINNED_LINKS:
            raise ValueError(f"A conversation pins at most {MAX_PINNED_LINKS} links.")
        with self._db.transaction():
            current = self.get(conversation_id)
            if current is None:
                raise LookupError(conversation_id)
            before = {link.get("url"): link.get("at") for link in current.pinned_links}
            out: list[dict] = []
            for link in links:
                if not isinstance(link, dict):
                    raise ValueError("A pinned link is {url, title}.")
                url, title = clean_link(link.get("url"), link.get("title"))
                if any(o["url"] == url for o in out):
                    continue
                out.append({"url": url, "title": title, "at": before.get(url) or time.time()})
            return self._set_pinned_links(conversation_id, out)

    def _set_pinned_links(self, conversation_id: str, links: list[dict]) -> tuple[dict, ...]:
        stored = json.dumps(links, separators=(",", ":"), ensure_ascii=False) if links else None
        if self._db.privacy.is_private_conversation(conversation_id):
            row = self._db.one("SELECT pinned_links FROM conversations WHERE id=?", (conversation_id,))
            if row is not None and self._db.privacy.decrypt(row["pinned_links"]) == stored:
                return tuple(links)
            self._db.execute("UPDATE conversations SET pinned_links=? WHERE id=?",
                             (self._db.privacy.encrypt(True, stored), conversation_id))
            return tuple(links)
        self._db.execute("UPDATE conversations SET pinned_links=? WHERE id=? AND pinned_links IS NOT ?",
                         (stored, conversation_id, stored))
        return tuple(links)

    def with_background(self) -> list[tuple[str, tuple[dict, ...]]]:
        """Every conversation with stored background tasks and the tasks, oldest conversation first. At start (before
        ``reset_states``) these are the ones a stop ended."""
        return [(row["id"], _json_list(self._db.privacy.decrypt(row["background"]))) for row in self._db.all(
            "SELECT id, background FROM conversations WHERE background IS NOT NULL ORDER BY created_at, id")]

    def reset_states(self) -> int:
        """At start: no turn is queued or running any more, nor any background task (all live in memory, or in
        processes that are gone); returns how many turns were."""
        self._db.execute("UPDATE conversations SET background=NULL WHERE background IS NOT NULL")
        self._db.execute("UPDATE conversations SET waiting=0 WHERE waiting != 0")
        return self._db.execute(
            "UPDATE conversations SET state='idle' WHERE state IN ('queued', 'running')",
        ).rowcount

    def set_model_override(self, conversation_id: str, model: str | None) -> None:
        """The conversation's own ``/model``, or None to fall back to its topic's."""
        self._db.execute(
            "UPDATE conversations SET model_override=? WHERE id=?",
            (model, conversation_id),
        )

    def set_voice_model_override(self, conversation_id: str, model: str | None) -> None:
        """The model its calls run on, or None to fall back to its topic's ``voice.model``."""
        self._db.execute(
            "UPDATE conversations SET voice_model_override=? WHERE id=?",
            (model, conversation_id),
        )

    def set_voice_effort_override(self, conversation_id: str, effort: str | None) -> None:
        """The effort its calls run on, or None for a call's default (medium)."""
        self._db.execute(
            "UPDATE conversations SET voice_effort_override=? WHERE id=?",
            (effort, conversation_id),
        )

    def set_effort_override(self, conversation_id: str, effort: str | None) -> None:
        """The conversation's own effort level, or None to fall back to its topic's."""
        self._db.execute(
            "UPDATE conversations SET effort_override=? WHERE id=?",
            (effort, conversation_id),
        )

    def count(self) -> int:
        return self._db.one("SELECT COUNT(*) FROM conversations")[0]

    # --- What protocol v2 shows (the change feed, schema 3) ---

    def move(self, conversation_id: str, topic_id: str) -> None:
        """Put the conversation in another topic (its messages stay; its reminders go with it)."""
        with self._db.transaction():
            before = self._db.one("SELECT topic_id FROM conversations WHERE id=?", (conversation_id,))
            if self._db.execute(
                    "UPDATE conversations SET topic_id=? WHERE id=?", (topic_id, conversation_id)).rowcount == 0:
                raise KeyError(conversation_id)
            if before is not None and before["topic_id"] != topic_id:
                restamp_topics(self._db, [before["topic_id"], topic_id])
            self._db.execute("UPDATE reminders SET topic_id=? WHERE conversation_id=? AND topic_id != ?",
                             (topic_id, conversation_id, topic_id))
            if before is not None:
                old_priv = self._db.privacy.is_private_topic(before["topic_id"])
                new_priv = self._db.privacy.is_private_topic(topic_id)
                if old_priv != new_priv:
                    self._rewrite_privacy(conversation_id, new_priv)

    def _rewrite_privacy(self, conversation_id: str, private: bool) -> None:
        p = self._db.privacy

        def _rewrite(rows, table: str, pk: str, cols: tuple[str, ...]) -> None:
            for r in rows:
                vals = [p.encrypt(private, p.decrypt(r[c])) for c in cols]
                if any(vals[i] != r[cols[i]] for i in range(len(cols))):
                    sets = ", ".join(f"{c}=?" for c in cols)
                    self._db.execute(f"UPDATE {table} SET {sets} WHERE {pk}=?", (*vals, r[pk]))

        _rewrite(self._db.all("SELECT id, title, background, pinned_links FROM conversations WHERE id=?",
                              (conversation_id,)), "conversations", "id", ("title", "background", "pinned_links"))
        _rewrite(self._db.all(
            "SELECT id, shown, said, summary, activity, secret, subagent FROM messages WHERE conversation_id=?",
            (conversation_id,)), "messages", "id", ("shown", "said", "summary", "activity", "secret", "subagent"))
        _rewrite(self._db.all("SELECT id, error FROM turns WHERE conversation_id=?", (conversation_id,)),
                 "turns", "id", ("error",))
        _rewrite(self._db.all("SELECT id, message FROM continuations WHERE conversation_id=?", (conversation_id,)),
                 "continuations", "id", ("message",))
        _rewrite(self._db.all("SELECT id, text FROM reminders WHERE conversation_id=?", (conversation_id,)),
                 "reminders", "id", ("text",))
        p.search_index.invalidate_messages()

    def trash(self, conversation_id: str) -> bool:
        """Move the conversation to the trash (it leaves the lists, ``closed_at`` says since when); whether it was open.

        Nothing deletes it yet. One its topic's close closed goes to the trash too.
        """
        with self._db.transaction():
            trashed = self._db.execute(
                "UPDATE conversations SET closed_by=?, closed_at=? WHERE id=?"
                f" AND (closed_by IS NULL OR closed_by LIKE '{TOPIC_CLOSE}%')",
                (TRASH, time.time(), conversation_id)).rowcount > 0
            if trashed:
                restamp_topics_of(self._db, [conversation_id])
            return trashed

    def delete_empty(self, conversation_id: str) -> bool:
        """Delete a conversation that has no message (a create that failed after it was made); whether it did."""
        return self._db.execute(
            "DELETE FROM conversations WHERE id=? AND NOT EXISTS (SELECT 1 FROM messages WHERE conversation_id=?)",
            (conversation_id, conversation_id)).rowcount > 0

    def read(self, conversation_id: str, through: int) -> bool:
        """Alan has seen *through* (a shown message of the conversation): the mark moves there, never back.

        ``KeyError`` when it is not a shown message of this conversation; returns whether the mark moved.
        """
        row = self._db.one("SELECT 1 FROM messages WHERE id=? AND conversation_id=? AND shown IS NOT NULL",
                           (through, conversation_id))
        if row is None:
            raise KeyError(f"no shown message {through} in {conversation_id}")
        return self.mark_read(conversation_id, through)

    def unread(self, conversation_id: str) -> None:
        """Show the conversation as unread again: the mark goes just before its newest agent message."""
        newest = self._db.one("SELECT max(id) FROM messages WHERE conversation_id=? AND role='agent'"
                              " AND shown IS NOT NULL", (conversation_id,))
        if newest is None or newest[0] is None:
            return
        before = self._db.one("SELECT max(id) FROM messages WHERE conversation_id=? AND shown IS NOT NULL AND id < ?",
                              (conversation_id, newest[0]))
        self._db.execute("UPDATE conversations SET read_through=? WHERE id=?", (before[0], conversation_id))

    def settle(self, now: float | None = None) -> list[str]:
        """Write ``live`` where the derived value differs from what was last announced; returns those changed.

        Each change stamps the conversation, so a client following the feed
        learns that it left (or rejoined) the lists, which time alone does:
        the 24-hour rule (spec section 6). Run by the 10-minute sweep.
        """
        now = time.time() if now is None else now
        announced = [self._row_conv(r) for r in self._db.all(f"SELECT c.* FROM conversations c WHERE {_SHOWN} AND c.live=1")]
        seen = {c.id for c in announced}
        candidates = announced + [c for c in self._candidates(now) if c.id not in seen]
        derived = self.derived(candidates, now)
        changed = [c.id for c in candidates if c.id in derived and derived[c.id][1].live != c.live]
        if changed:
            with self._db.transaction():
                for cid in changed:
                    self._db.execute("UPDATE conversations SET live=? WHERE id=?", (int(derived[cid][1].live), cid))
                # Their topics' ``older`` counts changed with them.
                restamp_topics_of(self._db, changed)
        return changed

    def counts(self) -> dict[str, tuple[int, int]]:
        """For each topic, (older, trashed): of the conversations v2 shows directly in it, how many are
        outside the live list but not in the trash, and how many are in the trash.

        ``older`` reads ``live`` as last announced (the sweep settles it
        within ``SWEEP_S``), so one grouped count serves every topic of an answer.
        """
        return {r[0]: (int(r[1]), int(r[2])) for r in self._db.all(
            f"SELECT c.topic_id, sum(NOT {_TRASHED} AND (c.live = 0 OR c.closed_by IS NOT NULL OR t.state != 'open')),"
            f" sum({_TRASHED}) FROM conversations c JOIN topics t ON t.id = c.topic_id WHERE {_SHOWN}"
            " GROUP BY c.topic_id")}

    def mark_read(self, conversation_id: str, message_id: int) -> bool:
        """Move the read mark forward to *message_id* (never back); whether it moved."""
        return self._db.execute(
            "UPDATE conversations SET read_through=? WHERE id=? AND coalesce(read_through, 0) < ?",
            (message_id, conversation_id, message_id)).rowcount > 0

    def shown(self, conversation_id: str) -> Conversation | None:
        """The conversation, when v2 shows it: it has an ``app`` link and is not hidden."""
        row = self._db.one(f"SELECT c.* FROM conversations c WHERE c.id=? AND {_SHOWN}", (conversation_id,))
        return self._row_conv(row) if row else None

    def shown_many(self, ids: Iterable[str]) -> dict[str, Conversation]:
        """The conversations among *ids* that v2 shows (``shown`` for many), by id."""
        out: dict[str, Conversation] = {}
        for chunk in _chunks(list(dict.fromkeys(ids))):
            for row in self._db.all(f"SELECT c.* FROM conversations c WHERE c.id IN ({_marks(chunk)}) AND {_SHOWN}",
                                    chunk):
                out[row["id"]] = self._row_conv(row)
        return out

    def facts(self, ids: Sequence[str]) -> dict[str, Facts]:
        """The facts each conversation's derived fields come from (``store.derive``), in a few queries."""
        out: dict[str, Facts] = {}
        pinned = set(pinned_ids(self._db, "conversation"))
        for chunk in _chunks(list(dict.fromkeys(ids))):
            marks, args = _marks(chunk), chunk
            base = {r["id"]: r for r in self._db.all(
                f"SELECT c.id, c.read_through, t.state AS topic_state FROM conversations c"
                f" JOIN topics t ON t.id = c.topic_id WHERE c.id IN ({marks})", args)}
            unread = dict(self._db.all(
                "SELECT m.conversation_id, count(*) FROM messages m JOIN conversations c ON c.id = m.conversation_id"
                f" WHERE m.conversation_id IN ({marks}) AND m.role='agent' AND m.shown IS NOT NULL"
                " AND m.id > coalesce(c.read_through, 0) GROUP BY m.conversation_id", args))
            wrote = {r[0] for r in self._db.all(
                f"SELECT DISTINCT conversation_id FROM messages WHERE conversation_id IN ({marks}) AND role='user'", args)}
            outcome = dict(self._db.all(
                "SELECT conversation_id, max(id) FROM messages WHERE conversation_id IN ({}) AND shown IS NOT NULL"
                " AND (role='agent' OR (role='notice' AND notice='failure')) GROUP BY conversation_id".format(marks), args))
            failures = {r[0] for r in self._db.all(
                f"SELECT id FROM messages WHERE id IN ({_marks(list(outcome.values()))}) AND role='notice'",
                list(outcome.values()))}
            last = dict(self._db.all(
                f"SELECT conversation_id, max(id) FROM messages WHERE conversation_id IN ({marks}) AND shown IS NOT NULL"
                " GROUP BY conversation_id", args))
            reminders = {r[0] for r in self._db.all(
                f"SELECT DISTINCT conversation_id FROM reminders WHERE conversation_id IN ({marks})"
                " AND state='open' AND paused_by IS NULL", args)}
            pending: dict[str, tuple[str, float]] = {}
            for cid, at, kind in self._db.all(
                f"SELECT conversation_id, snoozed_until, 'snooze' FROM reminders WHERE conversation_id IN ({marks})"
                " AND state='snoozed' AND snoozed_until IS NOT NULL AND paused_by IS NULL"
                f" UNION ALL SELECT conversation_id, next_fire_at, 'schedule' FROM schedules"
                f" WHERE conversation_id IN ({marks}) AND state='active' AND next_fire_at IS NOT NULL", args + args):
                if cid not in pending or at < pending[cid][1]:
                    pending[cid] = (kind, at)
            turns: dict[str, tuple[int, float]] = {}
            compaction: dict[str, str] = {}
            for cid, turn, started, kind, state in self._db.all(
                f"SELECT conversation_id, id, coalesce(started_at, queued_at), kind, state FROM turns WHERE conversation_id IN ({marks})"
                " AND state IN ('queued', 'running') ORDER BY state = 'running', id DESC", args):
                if kind == "compact":
                    compaction[cid] = state
                turns[cid] = (turn, started)  # the last one written wins: a running turn, else the oldest queued
            for cid, row in base.items():
                mark = row["read_through"] or 0
                out[cid] = Facts(
                    unread=int(unread.get(cid, 0)), user_wrote=cid in wrote, open_reminder=cid in reminders,
                    failed_after_mark=outcome.get(cid) in failures and outcome[cid] > mark,
                    pending=pending.get(cid), topic_open=row["topic_state"] == "open", pinned=cid in pinned,
                    compaction=compaction.get(cid),
                    turn_id=turns[cid][0] if cid in turns else None,
                    turn_started_at=turns[cid][1] if cid in turns else None, last_message_id=last.get(cid),
                )
        return out

    def derived(self, conversations: Sequence[Conversation], now: float | None = None,
                facts: dict[str, Facts] | None = None) -> dict[str, tuple[Facts, Derived]]:
        """Each conversation's facts and derived fields at *now*."""
        now = time.time() if now is None else now
        facts = self.facts([c.id for c in conversations]) if facts is None else facts
        quiet = self.quiet_topics() if conversations else frozenset()
        return {c.id: (facts[c.id], derive(
            origin=c.origin, run=c.state, closed=c.closed_by is not None,
            last_activity_at=c.last_activity_at or c.updated_at, facts=facts[c.id], now=now,
            background=bool(c.background), quiet=c.origin == "subagent" or (c.topic_id in quiet and not c.kept)))
            for c in conversations if c.id in facts}

    def quiet_topics(self) -> frozenset[str]:
        """The topics whose ``quiet`` setting is on after inheritance (protocol 2.43): the nearest topic up the
        chain that sets it decides. Read live, so turning it on or off reaches the conversations already there
        (a topic's write restamps them, ``Topics.set_setting``)."""
        rows = self._db.all("SELECT id, parent_id, json_type(settings, '$.quiet') AS q FROM topics")
        own = {r["id"]: (r["parent_id"], None if r["q"] is None else r["q"] == "true") for r in rows}
        resolved: dict[str, bool] = {}

        def quiet(topic_id: str | None) -> bool:
            path: list[str] = []
            value = False
            while topic_id is not None and topic_id in own and topic_id not in resolved:
                path.append(topic_id)
                parent, setting = own[topic_id]
                if setting is not None:
                    value = setting
                    break
                topic_id = parent
            else:
                value = resolved.get(topic_id, False) if topic_id is not None else False
            for t in path:
                resolved[t] = value
            return value
        return frozenset(t for t in own if quiet(t))

    def _maybe_live(self, now: float) -> tuple[str, list]:
        """A condition on ``c`` that every conversation ``derive`` finds live at *now* meets (a superset), and its
        arguments: open, in an open topic, and recent, running, unread, with a reminder or a schedule, or pinned."""
        pinned = pinned_ids(self._db, "conversation")
        return (
            "c.closed_by IS NULL AND EXISTS (SELECT 1 FROM topics t WHERE t.id = c.topic_id AND t.state = 'open')"
            " AND (coalesce(c.last_activity_at, c.updated_at) > ? OR c.state != 'idle' OR c.background IS NOT NULL"
            " OR EXISTS (SELECT 1 FROM messages m WHERE m.conversation_id = c.id AND m.shown IS NOT NULL"
            "   AND m.role IN ('agent', 'notice') AND m.id > coalesce(c.read_through, 0))"
            " OR EXISTS (SELECT 1 FROM reminders r WHERE r.conversation_id = c.id AND r.state IN ('open', 'snoozed'))"
            " OR EXISTS (SELECT 1 FROM schedules s WHERE s.conversation_id = c.id AND s.state = 'active'"
            "   AND s.next_fire_at IS NOT NULL)"
            f" OR c.id IN ({_marks(pinned)}))",
            [now - LIVE_S, *pinned])

    def _candidates(self, now: float) -> list[Conversation]:
        """Shown, open conversations in open topics that could be live at *now* (``derive`` decides)."""
        maybe, args = self._maybe_live(now)
        rows = self._db.all(f"SELECT c.* FROM conversations c WHERE {_SHOWN} AND {maybe}", args)
        return [self._row_conv(r) for r in rows]

    def live(self, now: float | None = None) -> list[tuple[Conversation, Facts, Derived]]:
        """Every live conversation v2 shows, with its facts and derived fields."""
        now = time.time() if now is None else now
        candidates = self._candidates(now)
        derived = self.derived(candidates, now)
        return [(c, *derived[c.id]) for c in candidates if c.id in derived and derived[c.id][1].live]

    def live_ids(self, now: float | None = None) -> list[str]:
        return [c.id for c, _, _ in self.live(now)]

    def pinned(self) -> list[Conversation]:
        """The pinned conversations v2 shows (live or not)."""
        ids = pinned_ids(self._db, "conversation")
        rows = self._db.all(f"SELECT c.* FROM conversations c WHERE c.id IN ({_marks(ids)}) AND {_SHOWN}", ids)
        return [self._row_conv(r) for r in rows]

    def for_topic(
        self, topic_ids: Sequence[str] | None, *, scope: str = "live", q: str | None = None,
        before: tuple[float, str] | None = None, limit: int = 50, now: float | None = None,
    ) -> tuple[list[tuple[Conversation, Facts, Derived]], bool]:
        """A page of the conversations v2 shows (in *topic_ids*, or all), newest activity first; and whether more follow.

        *scope* is ``live`` (derived), ``all`` (but the trash) or ``trash``; *q* filters by
        title, ignoring case; *before* is the last row's (activity time, id)
        from the previous page. Order: ``last_activity_at`` then id, both descending.
        """
        if scope not in ("live", "all", "trash"):
            raise ValueError(f"unknown scope {scope!r}")
        now = time.time() if now is None else now
        where, args = [_SHOWN], []
        if topic_ids is not None:
            where.append(f"c.topic_id IN ({_marks(topic_ids)})")
            args += list(topic_ids)
        where.append(_TRASHED if scope == "trash" else f"NOT {_TRASHED}")
        priv_ids = self._db.privacy.private_topic_ids()
        has_private = bool(priv_ids) and (topic_ids is None or any(tid in priv_ids for tid in topic_ids))
        q_lower = q.lower() if q else None
        if q and not has_private:
            where.append("instr(lower(coalesce(c.title, '')), lower(?)) > 0")
            args.append(q)
        if scope == "live":  # most of what is not live stays out of the batches; ``derive`` still decides
            maybe, maybe_args = self._maybe_live(now)
            where.append(maybe)
            args += maybe_args
        activity = "coalesce(c.last_activity_at, c.updated_at)"
        page: list[tuple[Conversation, Facts, Derived]] = []
        cursor = before
        while len(page) <= limit:
            batch_where, batch_args = list(where), list(args)
            if cursor is not None:
                # The first term bounds the range of conversations_by_activity the scan starts from.
                batch_where.append(f"{activity} <= ? AND ({activity} < ? OR c.id < ?)")
                batch_args += [cursor[0], cursor[0], cursor[1]]
            rows = self._db.all(
                f"SELECT c.* FROM conversations c WHERE {' AND '.join(batch_where)}"
                f" ORDER BY {activity} DESC, c.id DESC LIMIT ?", (*batch_args, max(limit + 1, 50)))
            if not rows:
                break
            batch = [self._row_conv(r) for r in rows]
            derived = self.derived(batch, now)
            for c in batch:
                if q_lower is not None and has_private and q_lower not in (c.title or "").lower():
                    continue
                facts, d = derived[c.id]
                if scope != "live" or d.live:
                    page.append((c, facts, d))
            cursor = (batch[-1].last_activity_at, batch[-1].id)
        return page[:limit], len(page) > limit
