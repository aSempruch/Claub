"""Backend sessions: the Claude session id each conversation resumes.

A conversation has at most one current session, the one of its current
generation. ``/clear`` bumps the generation (``Conversations.bump_generation``),
so the next turn starts fresh and the old session stays on record.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

from claude_assistant.store.db import Database


@dataclass(frozen=True)
class Session:
    conversation_id: str
    generation: int
    session_id: str
    cwd: str | None
    created_at: float
    last_used_at: float
    backend: str = "claude"


class Sessions:
    def __init__(self, db: Database) -> None:
        self._db = db

    def current(self, conversation_id: str) -> Session | None:
        """The session of the conversation's current generation, if it has one yet."""
        row = self._db.one(
            "SELECT s.* FROM sessions s JOIN conversations c"
            " ON c.id = s.conversation_id AND c.generation = s.generation WHERE s.conversation_id=?",
            (conversation_id,),
        )
        if row is None:
            return None
        return Session(
            conversation_id=row["conversation_id"], generation=row["generation"], session_id=row["session_id"],
            cwd=row["cwd"], created_at=row["created_at"], last_used_at=row["last_used_at"],
            backend=row["backend"] if "backend" in row.keys() and row["backend"] else "claude",
        )

    def current_id(self, conversation_id: str) -> str | None:
        session = self.current(conversation_id)
        return session.session_id if session else None

    def set(
        self, conversation_id: str, session_id: str, cwd: str | None = None, *,
        generation: int | None = None, backend: str = "claude",
    ) -> None:
        """Record *session_id* for the conversation's *generation* (default its current one).

        A turn passes the generation it started in, so a ``/clear`` while it
        ran does not hand the cleared session to the new generation.
        """
        now = time.time()
        with self._db.transaction():
            if generation is None:
                row = self._db.one("SELECT generation FROM conversations WHERE id=?", (conversation_id,))
                if row is None:
                    raise KeyError(conversation_id)
                generation = row["generation"]
            self._db.execute(
                "INSERT INTO sessions(conversation_id, generation, session_id, cwd, created_at, last_used_at, backend)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(conversation_id, generation) DO UPDATE SET"
                " created_at=CASE WHEN session_id=excluded.session_id AND backend=excluded.backend"
                " THEN created_at ELSE excluded.created_at END,"
                " session_id=excluded.session_id, cwd=COALESCE(excluded.cwd, cwd),"
                " last_used_at=excluded.last_used_at, backend=excluded.backend",
                (conversation_id, generation, session_id, cwd, now, now, backend),
            )

    def clear(self, conversation_id: str) -> None:
        """Drop the current generation's session (a resume that failed); the next turn starts fresh."""
        self._db.execute(
            "DELETE FROM sessions WHERE conversation_id=?"
            " AND generation=(SELECT generation FROM conversations WHERE id=?)",
            (conversation_id, conversation_id),
        )
