"""Continuations (schema 9): one more turn an agent asked for in its own conversation.

A row is ``pending`` until it fires: at its ``due_at`` (``deadline``), or, one that waits for a restart
(``after_restart``, schema 26), at Claub's next start (``restart``) if that comes first. It is then
``done`` with ``fired_at`` and ``fired_by``; ``claim`` makes that change
before the turn runs, so a crash mid-turn never fires it twice. A
conversation has at most one pending row: a new one replaces it (the old
row is ``cancelled``), as ``cancel`` does. Deleting the conversation deletes
its rows. Not in the change feed themselves, but setting, cancelling or firing one
stamps its conversation (schema 20), whose wire form carries the pending one
(``Conversation.continuation``, protocol 2.29): the apps say what the
conversation waits for.
"""
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass

from claude_assistant.store.db import Database

STATES = ("pending", "done", "cancelled")
FIRED_BY = ("restart", "deadline")


@dataclass(frozen=True)
class Continuation:
    id: int
    conversation_id: str
    message: str
    created_at: float
    due_at: float
    state: str
    fired_at: float | None
    fired_by: str | None
    after_restart: bool


def _continuation(row: sqlite3.Row, privacy=None) -> Continuation:
    data = {key: row[key] for key in row.keys()}
    if privacy is not None:
        data["message"] = privacy.decrypt(data["message"])
    data["after_restart"] = bool(row["after_restart"])
    return Continuation(**data)


class Continuations:
    def __init__(self, db: Database) -> None:
        self._db = db

    def get(self, continuation_id: int) -> Continuation | None:
        row = self._db.one("SELECT * FROM continuations WHERE id=?", (continuation_id,))
        return _continuation(row, self._db.privacy) if row else None

    def pending(self, conversation_id: str) -> Continuation | None:
        row = self._db.one("SELECT * FROM continuations WHERE conversation_id=? AND state='pending'",
                           (conversation_id,))
        return _continuation(row, self._db.privacy) if row else None

    def pending_many(self, conversation_ids: list[str] | tuple[str, ...]) -> dict[str, Continuation]:
        """The pending continuation of each of *conversation_ids* that has one, by conversation."""
        out: dict[str, Continuation] = {}
        ids = list(dict.fromkeys(conversation_ids))
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            marks = ",".join("?" * len(chunk))
            for row in self._db.all(f"SELECT * FROM continuations WHERE state='pending' AND conversation_id IN ({marks})",
                                    tuple(chunk)):
                out[row["conversation_id"]] = _continuation(row, self._db.privacy)
        return out

    def set(self, conversation_id: str, message: str, *, due_at: float, after_restart: bool = False,
            now: float | None = None) -> tuple[Continuation, Continuation | None]:
        """Record the conversation's pending continuation; returns it and the one it replaced (cancelled), if any."""
        now = time.time() if now is None else now
        with self._db.transaction():
            replaced = self.cancel(conversation_id)
            priv = self._db.privacy.is_private_conversation(conversation_id)
            stored_msg = self._db.privacy.encrypt(priv, message)
            cursor = self._db.execute(
                "INSERT INTO continuations(conversation_id, message, created_at, due_at, after_restart)"
                " VALUES (?, ?, ?, ?, ?)", (conversation_id, stored_msg, now, due_at, int(after_restart)))
            created = self.get(int(cursor.lastrowid))
        assert created is not None
        return created, replaced

    def cancel(self, conversation_id: str) -> Continuation | None:
        """Cancel the conversation's pending continuation; returns it, or None when there was none."""
        with self._db.transaction():
            current = self.pending(conversation_id)
            if current is not None:
                self._db.execute("UPDATE continuations SET state='cancelled' WHERE id=?", (current.id,))
        return current

    def claim(self, continuation_id: int, by: str, *, at: float) -> bool:
        """Mark a pending continuation ``done``, fired *by* ``restart`` or ``deadline``; whether this call did."""
        if by not in FIRED_BY:
            raise ValueError(f"unknown firing {by!r}")
        return self._db.execute(
            "UPDATE continuations SET state='done', fired_at=?, fired_by=? WHERE id=? AND state='pending'",
            (at, by, continuation_id)).rowcount == 1

    def awaiting_restart(self, started_at: float) -> list[Continuation]:
        """Pending continuations that wait for a restart and were set before *started_at* (this process's start), oldest first."""
        return [_continuation(r, self._db.privacy) for r in self._db.all(
            "SELECT * FROM continuations WHERE state='pending' AND after_restart AND created_at < ?"
            " ORDER BY created_at, id",
            (started_at,))]

    def due(self, now: float) -> list[Continuation]:
        """Pending continuations whose ``due_at`` has come, soonest first."""
        return [_continuation(r, self._db.privacy) for r in self._db.all(
            "SELECT * FROM continuations WHERE state='pending' AND due_at <= ? ORDER BY due_at, id", (now,))]

    def next_due(self) -> float | None:
        return self._db.one("SELECT min(due_at) FROM continuations WHERE state='pending'")[0]

    def count_pending(self) -> int:
        return int(self._db.one("SELECT count(*) FROM continuations WHERE state='pending'")[0])
