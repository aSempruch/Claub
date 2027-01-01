"""Messages, their attachments and the turns log.

One row per message with two texts (plan decision 5):

- ``shown``: what clients display (the app). NULL for what no client
  showed: a Discord turn's text (Discord keeps its own record), a voice
  call's utterances, a reply that posted nothing.
- ``said``: what the agent was told or wrote, the text memory search
  indexes. NULL for notices and for messages no turn saw (``reach_user``).

A message's ``seq`` comes from the one change sequence (``changes``) and is
drawn in the transaction that writes the row. When a message is first
recorded by its turn and shown later (``show``), it is given a new ``seq``
then, so ``seq`` is the number of its latest change, which is what a client
catching up after ``seq`` needs.

Roles are ``user``, ``agent`` and ``notice``.
"""
from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from claude_assistant.store.conversations import revive
from claude_assistant.store.db import Database

ROLES = ("user", "agent", "notice")
# A notice's kind (``messages.notice``): a failed turn, Claub's own remark, a turn's activity, a call,
# a compaction of the conversation's context, a secret its agent asks the user for (``secret_requests``), a
# subagent its agent started (``subagents``: the notice carries its card).
NOTICES = ("failure", "note", "activity", "call", "compaction", "secret", "wake", "subagent")
# What a client's send did (``messages.disposition``).
DISPOSITIONS = ("started", "queued", "steered")
# Turn states, in the order a turn goes through them.
TURN_STATES = ("queued", "running", "replied", "failed", "dropped")


@dataclass(frozen=True)
class Attachment:
    id: str
    name: str
    mime: str
    size: int
    path: str
    message_id: int | None = None


@dataclass(frozen=True)
class Message:
    id: int
    seq: int
    conversation_id: str
    turn_id: int | None
    role: str
    kind: str
    shown: str | None
    said: str | None
    reminder_id: str | None
    at: float
    attachments: tuple[Attachment, ...] = ()
    # Schema 3 (protocol v2): the id the sending client gave, and what its send did; whether it joined a
    # running turn; where a user message was written; a notice's kind; a finished turn's activity (JSON).
    client_id: str | None = field(default=None, compare=False)
    disposition: str | None = field(default=None, compare=False)
    steered: bool = field(default=False, compare=False)
    source: str | None = field(default=None, compare=False)
    notice: str | None = field(default=None, compare=False)
    activity: str | None = field(default=None, compare=False)
    # Schema 10: the glance an agent put ahead of its reply (``reply_summary``); *shown* is then the report.
    summary: str | None = field(default=None, compare=False)
    # Schema 17: a ``secret`` notice's request (``secret_requests.SecretRequest`` as JSON), never its value.
    secret: str | None = field(default=None, compare=False)
    # Schema 22: a ``subagent`` notice's card (``subagents``, JSON ``{id, description, model, status, ...}``).
    subagent: str | None = field(default=None, compare=False)
    # Schema 28: when the running turn took this steered message in; None while it waits, or when it did not steer.
    accepted_at: float | None = field(default=None, compare=False)
    taken_at: float | None = field(default=None, compare=False)


@dataclass(frozen=True)
class MessageHit:
    message: Message
    snippet: str


def _attachment(row: sqlite3.Row) -> Attachment:
    return Attachment(row["id"], row["name"], row["mime"], row["size"], row["path"], row["message_id"])


class Messages:
    def __init__(self, db: Database) -> None:
        self._db = db

    # --- Writing ---

    def record(
        self, conversation_id: str, role: str, kind: str, *, shown: str | None = None, said: str | None = None,
        turn_id: int | None = None, reminder_id: str | None = None, attachments: Iterable[str] = (),
        at: float | None = None, client_id: str | None = None, source: str | None = None, notice: str | None = None,
        activity: str | None = None, summary: str | None = None, secret: str | None = None,
        subagent: str | None = None,
    ) -> Message:
        """Write one message, claiming *attachments* (upload ids) and drawing its ``seq``, in one transaction.

        A ``KeyError`` for an unknown conversation or an attachment that is
        unknown or already claimed rolls everything back, as does a
        *client_id* another message has (``sqlite3.IntegrityError``). A
        notice says its kind (*notice*, one of ``NOTICES``); nothing reads
        it from the text.
        """
        if role not in ROLES:
            raise ValueError(f"unknown role {role!r}")
        if shown is None and said is None:
            raise ValueError("a message needs shown or said text")
        if (role == "notice") != (notice is not None):
            raise ValueError("a notice, and only a notice, has a notice kind")
        if notice is not None and notice not in NOTICES:
            raise ValueError(f"unknown notice kind {notice!r}")
        at = time.time() if at is None else at
        with self._db.transaction():
            if self._db.one("SELECT 1 FROM conversations WHERE id=?", (conversation_id,)) is None:
                raise KeyError(f"unknown conversation {conversation_id!r}")
            p = self._db.privacy
            priv = p.is_private_conversation(conversation_id)
            seq = self._db.next_seq("message", conversation_id, at=at)
            cursor = self._db.execute(
                "INSERT INTO messages(seq, conversation_id, turn_id, role, kind, shown, said, reminder_id, at,"
                " client_id, source, notice, activity, summary, secret, subagent)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (seq, conversation_id, turn_id, role, kind,
                 p.encrypt(priv, shown), p.encrypt(priv, said), reminder_id, at, client_id, source, notice,
                 p.encrypt(priv, activity), p.encrypt(priv, summary), p.encrypt(priv, secret),
                 p.encrypt(priv, subagent)),
            )
            message_id = int(cursor.lastrowid)
            if priv and said is not None:
                p.search_index.add_message(message_id, said)
            self._claim(message_id, attachments)
            self._db.execute(
                "UPDATE conversations SET updated_at=max(updated_at, ?) WHERE id=?", (at, conversation_id),
            )
            revive(self._db, conversation_id, at)
            return self._get(message_id)

    def show(
        self, message_id: int, shown: str, *, attachments: Iterable[str] = (), reminder_id: str | None = None,
        summary: str | None = None,
    ) -> Message:
        """Add what a client shows to a message its turn recorded; it gets a new ``seq``, in one transaction."""
        now = time.time()
        with self._db.transaction():
            row = self._db.one("SELECT conversation_id FROM messages WHERE id=?", (message_id,))
            if row is None:
                raise KeyError(f"unknown message {message_id!r}")
            p = self._db.privacy
            priv = p.is_private_conversation(row["conversation_id"])
            seq = self._db.next_seq("message", row["conversation_id"], at=now)
            self._db.execute(
                "UPDATE messages SET shown=?, summary=?, seq=?, reminder_id=COALESCE(?, reminder_id) WHERE id=?",
                (p.encrypt(priv, shown), p.encrypt(priv, summary), seq, reminder_id, message_id),
            )
            self._claim(message_id, attachments)
            self._db.execute(
                "UPDATE conversations SET updated_at=max(updated_at, ?) WHERE id=?", (now, row["conversation_id"]),
            )
            return self._get(message_id)

    def set_secret(self, message_id: int, secret: str, *, unless_closed: bool = True) -> Message | None:
        """Replace a ``secret`` notice's request (JSON); it gets a new ``seq``, in one transaction.

        With *unless_closed*, a request that is no longer ``pending`` is left as it is and None returned, so an
        answer and an expiry racing each other settle it once."""
        with self._db.transaction():
            row = self._db.one("SELECT conversation_id, secret FROM messages WHERE id=? AND notice='secret'",
                               (message_id,))
            if row is None:
                raise KeyError(f"unknown secret notice {message_id!r}")
            p = self._db.privacy
            existing = p.decrypt(row["secret"])
            if unless_closed and (existing is None or json.loads(existing).get("state") != "pending"):
                return None
            priv = p.is_private_conversation(row["conversation_id"])
            seq = self._db.next_seq("message", row["conversation_id"])
            self._db.execute("UPDATE messages SET secret=?, seq=? WHERE id=?",
                             (p.encrypt(priv, secret), seq, message_id))
            return self._get(message_id)

    def _secret_row(self, request_id: str) -> tuple[str, dict] | None:
        """(conversation id, the request as stored) of secret request *request_id*, or None when unknown."""
        rows = self._db.all("SELECT conversation_id, secret FROM messages WHERE notice='secret' AND secret IS NOT NULL")
        p = self._db.privacy
        for row in rows:
            raw = p.decrypt(row["secret"])
            if raw is None:
                continue
            try:
                data = json.loads(raw)
            except ValueError:
                continue
            if isinstance(data, dict) and data.get("id") == request_id:
                return row["conversation_id"], data
        return None

    def secret_state(self, request_id: str) -> str | None:
        """The stored state of secret request *request_id*, or None when unknown."""
        found = self._secret_row(request_id)
        return found[1].get("state") if found else None

    def secret_conversation(self, request_id: str) -> str | None:
        """The conversation secret request *request_id* was asked in, or None when unknown."""
        found = self._secret_row(request_id)
        return found[0] if found else None

    def subagent_card(self, conversation_id: str, subagent_id: str) -> Message | None:
        """The ``subagent`` notice of *conversation_id* carrying subagent *subagent_id*'s card."""
        rows = self._db.all(
            "SELECT * FROM messages WHERE conversation_id=? AND notice='subagent' AND subagent IS NOT NULL"
            " ORDER BY id DESC", (conversation_id,))
        for message in self._with_attachments(rows):
            if message.subagent is None:
                continue
            try:
                if json.loads(message.subagent).get("id") == subagent_id:
                    return message
            except ValueError:
                continue
        return None

    def subagent_cards(self, conversation_id: str | None = None, *, status: str | None = None) -> list[Message]:
        """The ``subagent`` notices of *conversation_id* (every conversation's when None), oldest first; only those
        whose card's status is *status* when given."""
        where, args = ["notice='subagent'", "subagent IS NOT NULL"], []
        if conversation_id is not None:
            where.append("conversation_id=?")
            args.append(conversation_id)
        messages = self._with_attachments(self._db.all(f"SELECT * FROM messages WHERE {' AND '.join(where)} ORDER BY id",
                                                       args))
        if status is None:
            return messages
        out: list[Message] = []
        for message in messages:
            if message.subagent is None:
                continue
            try:
                if json.loads(message.subagent).get("status") == status:
                    out.append(message)
            except ValueError:
                continue
        return out

    def set_subagent(self, message_id: int, card: str, shown: str) -> Message:
        """Replace a ``subagent`` notice's card (JSON) and text; it gets a new ``seq``, in one transaction."""
        with self._db.transaction():
            row = self._db.one("SELECT conversation_id FROM messages WHERE id=? AND notice='subagent'", (message_id,))
            if row is None:
                raise KeyError(f"unknown subagent notice {message_id!r}")
            p = self._db.privacy
            priv = p.is_private_conversation(row["conversation_id"])
            seq = self._db.next_seq("message", row["conversation_id"])
            self._db.execute("UPDATE messages SET subagent=?, shown=?, seq=? WHERE id=?",
                             (p.encrypt(priv, card), p.encrypt(priv, shown), seq, message_id))
            return self._get(message_id)

    def pending_secrets(self) -> list[Message]:
        """Every ``secret`` notice whose request is still ``pending``."""
        messages = self._with_attachments(self._db.all(
            "SELECT * FROM messages WHERE notice='secret' AND secret IS NOT NULL ORDER BY id"))
        out: list[Message] = []
        for message in messages:
            if message.secret is None:
                continue
            try:
                if json.loads(message.secret).get("state") == "pending":
                    out.append(message)
            except ValueError:
                continue
        return out

    def admit(self, message_id: int, *, turn_id: int | None, disposition: str, steered: bool) -> Message:
        """Record what a client's send did: the turn that answers it, ``started``/``queued``/``steered``.

        The message gets a new ``seq`` (its feed item changes), in one transaction.
        """
        if disposition not in DISPOSITIONS:
            raise ValueError(f"unknown disposition {disposition!r}")
        with self._db.transaction():
            row = self._db.one("SELECT conversation_id FROM messages WHERE id=?", (message_id,))
            if row is None:
                raise KeyError(f"unknown message {message_id!r}")
            seq = self._db.next_seq("message", row["conversation_id"])
            self._db.execute(
                "UPDATE messages SET turn_id=coalesce(?, turn_id), disposition=?, steered=?, seq=? WHERE id=?",
                (turn_id, disposition, int(steered), seq, message_id))
            return self._get(message_id)

    def join_turn(self, conversation_id: str, turn_id: int, queued: list[int]) -> None:
        """Keep each queued bubble and its attachments, linking them to the turn answering the batch."""
        if not queued:
            return
        marks = ",".join("?" for _ in queued)
        with self._db.transaction():
            for row in self._db.all(
                f"SELECT id FROM messages WHERE conversation_id=? AND turn_id IN ({marks}) AND role='user' ORDER BY id",
                (conversation_id, *queued),
            ):
                seq = self._db.next_seq("message", conversation_id)
                self._db.execute("UPDATE messages SET turn_id=?, seq=? WHERE id=?", (turn_id, seq, row["id"]))

    def taken(self, message_id: int, *, accepted_only: bool = False) -> Message:
        """The running turn took in this steered message, now; it gets a new ``seq``, in one transaction. It can come
        before the send is admitted (``admit``)."""
        now = time.time()
        with self._db.transaction():
            row = self._db.one("SELECT conversation_id FROM messages WHERE id=?", (message_id,))
            if row is None:
                raise KeyError(f"unknown message {message_id!r}")
            seq = self._db.next_seq("message", row["conversation_id"], at=now)
            column = "accepted_at" if accepted_only else "taken_at"
            self._db.execute(f"UPDATE messages SET {column}=?, seq=? WHERE id=?", (now, seq, message_id))
            return self._get(message_id)

    def _claim(self, message_id: int, attachments: Iterable[str]) -> None:
        for attachment_id in attachments:
            cursor = self._db.execute(
                "UPDATE attachments SET message_id=? WHERE id=? AND message_id IS NULL", (message_id, attachment_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"unknown or already used attachment {attachment_id!r}")

    # --- Attachments ---

    def add_attachment(self, attachment_id: str, name: str, mime: str, size: int, path: str) -> Attachment:
        """Register an uploaded or reply file, unclaimed until a message claims it."""
        self._db.execute(
            "INSERT INTO attachments(id, message_id, name, mime, size, path, created_at) VALUES (?, NULL, ?, ?, ?, ?, ?)",
            (attachment_id, name, mime, size, path, time.time()),
        )
        return Attachment(attachment_id, name, mime, size, path)

    def attachment(self, attachment_id: str, *, unclaimed: bool = False) -> Attachment | None:
        sql = "SELECT * FROM attachments WHERE id=?" + (" AND message_id IS NULL" if unclaimed else "")
        row = self._db.one(sql, (attachment_id,))
        return _attachment(row) if row else None

    def attachment_conversation(self, attachment_id: str) -> str | None:
        """The conversation whose message has the attachment; None for an unclaimed or unknown one."""
        row = self._db.one("SELECT m.conversation_id FROM attachments a JOIN messages m ON m.id = a.message_id"
                           " WHERE a.id=?", (attachment_id,))
        return row["conversation_id"] if row else None

    def unclaimed_before(self, cutoff: float) -> list[Attachment]:
        return [_attachment(r) for r in self._db.all(
            "SELECT * FROM attachments WHERE message_id IS NULL AND created_at < ?", (cutoff,),
        )]

    def delete_attachments(self, attachment_ids: Sequence[str]) -> None:
        with self._db.transaction():
            for attachment_id in attachment_ids:
                self._db.execute("DELETE FROM attachments WHERE id=?", (attachment_id,))

    def attachment_ids(self) -> set[str]:
        return {r["id"] for r in self._db.all("SELECT id FROM attachments")}

    # --- Reading ---

    def _with_attachments(self, rows: list[sqlite3.Row]) -> list[Message]:
        by_message: dict[int, list[Attachment]] = {}
        if rows:
            marks = ",".join("?" * len(rows))
            for a in self._db.all(
                f"SELECT * FROM attachments WHERE message_id IN ({marks}) ORDER BY rowid", [r["id"] for r in rows],
            ):
                by_message.setdefault(a["message_id"], []).append(_attachment(a))
        p = self._db.privacy
        return [
            Message(
                id=r["id"], seq=r["seq"], conversation_id=r["conversation_id"], turn_id=r["turn_id"], role=r["role"],
                kind=r["kind"], shown=p.decrypt(r["shown"]), said=p.decrypt(r["said"]), reminder_id=r["reminder_id"],
                at=r["at"], attachments=tuple(by_message.get(r["id"], ())),
                client_id=r["client_id"], disposition=r["disposition"], steered=bool(r["steered"]),
                source=r["source"], notice=r["notice"], activity=p.decrypt(r["activity"]),
                summary=p.decrypt(r["summary"]), secret=p.decrypt(r["secret"]), subagent=p.decrypt(r["subagent"]),
                taken_at=r["taken_at"], accepted_at=r["accepted_at"],
            )
            for r in rows
        ]

    def _get(self, message_id: int) -> Message:
        return self._with_attachments(self._db.all("SELECT * FROM messages WHERE id=?", (message_id,)))[0]

    def get(self, message_id: int) -> Message | None:
        rows = self._db.all("SELECT * FROM messages WHERE id=?", (message_id,))
        return self._with_attachments(rows)[0] if rows else None

    def carrying(self, reminder_id: str) -> int | None:
        """The id of the message that carries reminder *reminder_id* (the first, if several name it)."""
        row = self._db.one("SELECT min(id) AS id FROM messages WHERE reminder_id=?", (reminder_id,))
        return row["id"] if row else None

    def list_for_client(self, conversation_id: str, after_seq: int = 0, limit: int = 200) -> list[Message]:
        """What a client shows, oldest first: the ``limit`` shown messages after ``after_seq``."""
        return self._with_attachments(self._db.all(
            "SELECT * FROM messages WHERE conversation_id=? AND shown IS NOT NULL AND seq > ? ORDER BY seq LIMIT ?",
            (conversation_id, after_seq, limit),
        ))

    def by_client_id(self, client_id: str) -> Message | None:
        """The message a client sent with *client_id*, if there is one."""
        rows = self._db.all("SELECT * FROM messages WHERE client_id=?", (client_id,))
        return self._with_attachments(rows)[0] if rows else None

    def shown_many(self, message_ids: Sequence[int]) -> dict[int, Message]:
        """The shown messages among *message_ids*, by id."""
        out: dict[int, Message] = {}
        ids = list(dict.fromkeys(message_ids))
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            rows = self._db.all(
                f"SELECT * FROM messages WHERE id IN ({','.join('?' * len(chunk))}) AND shown IS NOT NULL", chunk)
            out.update((m.id, m) for m in self._with_attachments(rows))
        return out

    def page(
        self, conversation_id: str, *, before: int | None = None, after: int | None = None,
        around: int | None = None, limit: int = 50,
    ) -> tuple[list[Message], bool, bool]:
        """A page of the conversation's shown messages, oldest first, and whether others are before and after it.

        No anchor: the newest *limit*. ``before``/``after`` page away from a
        message (left out), ``around`` centres the page on one. An anchor that
        is not a shown message of the conversation is a ``KeyError``.
        """
        if sum(x is not None for x in (before, after, around)) > 1:
            raise ValueError("give at most one of before, after, around")
        shown = "conversation_id=? AND shown IS NOT NULL"
        anchor = next((x for x in (before, after, around) if x is not None), None)
        if anchor is not None and self._db.one(f"SELECT 1 FROM messages WHERE id=? AND {shown}",
                                               (anchor, conversation_id)) is None:
            raise KeyError(f"no shown message {anchor} in {conversation_id}")
        if around is not None:
            index = self._db.one(f"SELECT count(*) FROM messages WHERE {shown} AND id < ?", (conversation_id, around))[0]
            total = self._db.one(f"SELECT count(*) FROM messages WHERE {shown}", (conversation_id,))[0]
            lo = max(0, index - (limit - 1) // 2)
            hi = min(total, lo + limit)
            lo = max(0, hi - limit)
            rows = self._db.all(f"SELECT * FROM messages WHERE {shown} ORDER BY id LIMIT ? OFFSET ?",
                                (conversation_id, hi - lo, lo))
            return self._with_attachments(rows), lo > 0, hi < total
        if after is not None:
            rows = self._db.all(f"SELECT * FROM messages WHERE {shown} AND id > ? ORDER BY id LIMIT ?",
                                (conversation_id, after, limit + 1))
            return self._with_attachments(rows[:limit]), True, len(rows) > limit
        if before is not None:
            rows = self._db.all(f"SELECT * FROM messages WHERE {shown} AND id < ? ORDER BY id DESC LIMIT ?",
                                (conversation_id, before, limit + 1))
            return self._with_attachments(rows[:limit][::-1]), len(rows) > limit, True
        rows = self._db.all(f"SELECT * FROM messages WHERE {shown} ORDER BY id DESC LIMIT ?",
                            (conversation_id, limit + 1))
        return self._with_attachments(rows[:limit][::-1]), len(rows) > limit, False

    def first_shown(self, conversation_id: str) -> Message | None:
        rows = self._db.all(
            "SELECT * FROM messages WHERE conversation_id=? AND shown IS NOT NULL ORDER BY id LIMIT 1", (conversation_id,))
        return self._with_attachments(rows)[0] if rows else None

    def last_shown(self, conversation_id: str) -> Message | None:
        rows = self._db.all(
            "SELECT * FROM messages WHERE conversation_id=? AND shown IS NOT NULL ORDER BY seq DESC LIMIT 1",
            (conversation_id,),
        )
        return self._with_attachments(rows)[0] if rows else None

    def shown_in(self, conversation_id: str) -> list[Message]:
        """Every message a client shows in the conversation, in the order it shows them."""
        return self._with_attachments(self._db.all(
            "SELECT * FROM messages WHERE conversation_id=? AND shown IS NOT NULL ORDER BY id", (conversation_id,),
        ))

    def said_in(self, conversation_id: str) -> list[Message]:
        """What was said in the conversation, in the order it was said (what memory reads)."""
        return self._with_attachments(self._db.all(
            "SELECT * FROM messages WHERE conversation_id=? AND said IS NOT NULL ORDER BY at, id", (conversation_id,),
        ))

    def search(
        self, topic_id: str | None, expression: str, *, scan: int, exclude_origins: Sequence[str] = (),
        demote_origins: Sequence[str] = (), after: float | None = None, before: float | None = None,
        topic_ids: Sequence[str] | None = None, rank: Sequence[str] = (), shown_only: bool = False,
        conversation_id: str | None = None,
    ) -> list[MessageHit]:
        """Messages whose ``said`` matches the FTS5 *expression*, in *topic_id* (or any of *topic_ids*, or all).

        Ordered by *rank* first (messages of its first topic, then its
        second, …, then every other topic), then open topics before closed
        ones, then conversations of *demote_origins* below the rest, then
        BM25. Those of *exclude_origins* are left out. At most *scan* rows.
        With *shown_only*, only messages a client was shown, in the
        conversations protocol v2 shows; *conversation_id* limits to one.
        """
        from claude_assistant.store.conversations import _SHOWN  # noqa: PLC0415 (it imports this module)

        where, params = ["messages_fts MATCH ?"], [expression]
        if shown_only:
            where.append(f"m.shown IS NOT NULL AND {_SHOWN}")
        if conversation_id is not None:
            where.append("m.conversation_id = ?")
            params.append(conversation_id)
        if topic_id is not None:
            topic_ids = [topic_id]
        if topic_ids is not None:
            where.append(f"c.topic_id IN ({','.join('?' * len(topic_ids)) or 'NULL'})")
            params.extend(topic_ids)
        if exclude_origins:
            where.append(f"c.origin NOT IN ({','.join('?' * len(exclude_origins))})")
            params.extend(exclude_origins)
        if after is not None:
            where.append("m.at >= ?")
            params.append(after)
        if before is not None:
            where.append("m.at < ?")
            params.append(before)
        demoted = ",".join("?" * len(demote_origins)) or "NULL"
        ranked = rank_order("c.topic_id", rank)
        rows = self._db.all(
            "SELECT m.*, c.topic_id AS _topic_id, t.state AS _topic_state, c.origin AS _origin,"
            " snippet(messages_fts, 0, '«', '»', ' … ', 24) AS snippet, bm25(messages_fts) AS _score "
            "FROM messages_fts JOIN messages m ON m.id = messages_fts.rowid "
            "JOIN conversations c ON c.id = m.conversation_id JOIN topics t ON t.id = c.topic_id "
            f"WHERE {' AND '.join(where)} "
            f"ORDER BY {ranked}, t.state = 'closed', c.origin IN ({demoted}), bm25(messages_fts) LIMIT ?",
            (*params, *rank, *demote_origins, scan),
        )
        p = self._db.privacy
        priv_ids = p.private_topic_ids()
        want_private = bool(priv_ids) and (topic_ids is None or any(tid in priv_ids for tid in topic_ids))
        if not want_private:
            return [MessageHit(m, r["snippet"]) for m, r in zip(self._with_attachments(rows), rows)]
        with self._db._lock:
            p.search_index.ensure_messages(self._db, p)
            priv_matches = p.search_index.search_messages(expression, max(scan * 4, 200))
        if not priv_matches:
            return [MessageHit(m, r["snippet"]) for m, r in zip(self._with_attachments(rows), rows)]
        priv_by_id = {mid: (snip, score) for mid, snip, score in priv_matches}
        priv_where, priv_params = [f"m.id IN ({','.join('?' * len(priv_by_id))})"], list(priv_by_id)
        # Skip the first clause ("messages_fts MATCH ?") and keep all remaining filters.
        priv_where.extend(where[1:])
        priv_params.extend(params[1:])
        priv_rows = self._db.all(
            "SELECT m.*, c.topic_id AS _topic_id, t.state AS _topic_state, c.origin AS _origin "
            "FROM messages m JOIN conversations c ON c.id = m.conversation_id JOIN topics t ON t.id = c.topic_id "
            f"WHERE {' AND '.join(priv_where)}",
            priv_params,
        )
        rank_pos = {tid: i for i, tid in enumerate(rank)}
        demote_set = set(demote_origins)
        combined: list[tuple[tuple[int, bool, bool, float], MessageHit]] = []
        for m, r in zip(self._with_attachments(rows), rows):
            key = (rank_pos.get(r["_topic_id"], len(rank)), r["_topic_state"] == "closed",
                   r["_origin"] in demote_set, float(r["_score"]))
            combined.append((key, MessageHit(m, r["snippet"])))
        for m, r in zip(self._with_attachments(priv_rows), priv_rows):
            snip, score = priv_by_id[m.id]
            key = (rank_pos.get(r["_topic_id"], len(rank)), r["_topic_state"] == "closed",
                   r["_origin"] in demote_set, score)
            combined.append((key, MessageHit(m, snip)))
        combined.sort(key=lambda item: item[0])
        return [hit for _, hit in combined[:scan]]


def rank_order(column: str, rank: Sequence[str]) -> str:
    """An ORDER BY term putting rows of *rank*'s topics first, in its order (its ids are parameters)."""
    if not rank:
        return "''"  # a constant (an integer would name a column)
    whens = " ".join(f"WHEN ? THEN {i}" for i in range(len(rank)))
    return f"CASE {column} {whens} ELSE {len(rank)} END"


class Turns:
    """Each turn as a log row: queued, running, then replied, failed or dropped."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def queue(self, conversation_id: str, kind: str, *, firing_id: int | None = None) -> int:
        now = time.time()
        with self._db.transaction():
            row = self._db.one("SELECT generation FROM conversations WHERE id=?", (conversation_id,))
            if row is None:
                raise KeyError(conversation_id)
            cursor = self._db.execute(
                "INSERT INTO turns(conversation_id, generation, kind, state, queued_at, firing_id)"
                " VALUES (?, ?, ?, 'queued', ?, ?)",
                (conversation_id, row["generation"], kind, now, firing_id),
            )
            return int(cursor.lastrowid)

    def start(self, turn_id: int) -> None:
        self._db.execute("UPDATE turns SET state='running', started_at=? WHERE id=?", (time.time(), turn_id))

    def interrupt_open(self, now: float) -> int:
        """At startup: turns left ``queued`` or ``running`` by a crash end as ``interrupted``."""
        return self._db.execute(
            "UPDATE turns SET state='interrupted', ended_at=? WHERE state IN ('queued', 'running')", (now,),
        ).rowcount

    def end(self, turn_id: int, state: str, error: str | None = None) -> None:
        if state not in ("replied", "failed", "dropped"):
            raise ValueError(f"not an end state: {state!r}")
        stored_error = error
        if error is not None and self._db.privacy.private_machines:
            row = self._db.one("SELECT conversation_id FROM turns WHERE id=?", (turn_id,))
            if row is not None and self._db.privacy.is_private_conversation(row["conversation_id"]):
                stored_error = self._db.privacy.encrypt(True, error)
        self._db.execute(
            "UPDATE turns SET state=?, ended_at=?, error=? WHERE id=?", (state, time.time(), stored_error, turn_id),
        )

    def _turn(self, row: sqlite3.Row) -> dict:
        data = {k: row[k] for k in row.keys()}
        data["error"] = self._db.privacy.decrypt(data["error"])
        return data

    def get(self, turn_id: int) -> dict | None:
        row = self._db.one("SELECT * FROM turns WHERE id=?", (turn_id,))
        return self._turn(row) if row is not None else None

    def replied_in_generation(self, conversation_id: str) -> bool:
        """Whether a turn of the conversation (not a command such as /compact) replied since its last /clear."""
        return self._db.one(
            "SELECT 1 FROM turns t JOIN conversations c ON c.id = t.conversation_id WHERE t.conversation_id=?"
            " AND t.generation = c.generation AND t.state = 'replied' AND t.kind != 'command' LIMIT 1",
            (conversation_id,),
        ) is not None

    def for_conversation(self, conversation_id: str) -> list[dict]:
        return [self._turn(r) for r in self._db.all("SELECT * FROM turns WHERE conversation_id=? ORDER BY id",
                                                    (conversation_id,))]
