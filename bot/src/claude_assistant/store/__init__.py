"""Claub's one store: ``data/claub.sqlite3`` (see ``docs/superpowers/specs/2026-11-14-topics-redesign-design.md``).

``Store`` owns the database and hands out one object per kind of record
(``store.topics``, ``store.conversations``, ``store.sessions``, …); each is a
thin class over the shared ``Database``. Later parts move the remaining
stores (messages, reminders, notes, schedules) here the same way.
"""
from __future__ import annotations

import contextlib
from collections.abc import Iterator
from pathlib import Path

from claude_assistant.store.continuations import Continuation, Continuations
from claude_assistant.store.conversations import Conversation, Conversations, LinkConflict
from claude_assistant.store.db import Database, SchemaTooNew, SchemaTooOld
from claude_assistant.store.devices import Device, Devices
from claude_assistant.store.feed import Feed, FeedPage, FeedRow, ResyncRequired
from claude_assistant.store.ids import new_id, ulid
from claude_assistant.store.messages import Attachment, Message, Messages, Turns
from claude_assistant.store.idempotency import Idempotency
from claude_assistant.store.notes import Notes
from claude_assistant.store.pages import Page, Pages
from claude_assistant.store.pins import Pins
from claude_assistant.store.schedules import Firing, Firings, Schedule, Schedules
from claude_assistant.store.sessions import Session, Sessions
from claude_assistant.store.topics import Topic, Topics

__all__ = [
    "Attachment", "Continuation", "Continuations", "Conversation", "Conversations", "Database", "Device", "Devices", "Feed", "FeedPage", "FeedRow", "Firing", "Firings", "LinkConflict", "Message",
    "Messages", "Notes", "Page", "Pages", "ResyncRequired", "Schedule", "Schedules", "SchemaTooNew", "SchemaTooOld", "Session", "Sessions", "Store", "Topic", "Topics",
    "Turns", "new_id", "ulid",
]

# The database's file name under the instance's data directory.
DB_NAME = "claub.sqlite3"


class Store:
    """The instance's records, over one ``Database``."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.topics = Topics(db)
        self.conversations = Conversations(db)
        self.sessions = Sessions(db)
        self.messages = Messages(db)
        self.turns = Turns(db)
        self.notes = Notes(db)
        self.schedules = Schedules(db)
        self.firings = Firings(db)
        self.feed = Feed(db)
        self.pins = Pins(db)
        self.idempotency = Idempotency(db)
        self.devices = Devices(db)
        self.pages = Pages(db)
        self.continuations = Continuations(db)

    @classmethod
    def open(cls, path: Path, *, migrate: bool = True) -> Store:
        """Open (creating it if absent) and migrate the database at *path*.

        With ``migrate=False`` (the admin command, the debug CLI) a database
        older than this code is refused (``SchemaTooOld``): only the bot migrates.
        """
        return cls(Database(path, migrate=migrate))

    @property
    def path(self) -> Path:
        return self.db.path

    @contextlib.contextmanager
    def transaction(self) -> Iterator[Store]:
        """One transaction across every sub-store; nested calls join it."""
        with self.db.transaction():
            yield self

    def setting(self, key: str) -> tuple[str, int] | None:
        """A ``settings`` row: its value (JSON text) and its latest stamp (schema 3); None when absent."""
        row = self.db.one("SELECT value, seq FROM settings WHERE key=?", (key,))
        return (row["value"], int(row["seq"])) if row else None

    def meta(self, key: str) -> str | None:
        """One ``meta`` value (``layout``, ``move``, a seed's mark), or None."""
        row = self.db.one("SELECT value FROM meta WHERE key=?", (key,))
        return row["value"] if row else None

    def set_meta(self, key: str, value: str | None) -> None:
        """Set a ``meta`` value, or remove it with None."""
        with self.db.transaction():
            if value is None:
                self.db.execute("DELETE FROM meta WHERE key=?", (key,))
            else:
                self.db.execute("INSERT INTO meta(key, value) VALUES (?, ?)"
                                " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    def next_seq(self, kind: str, ref: str | None = None) -> int:
        return self.db.next_seq(kind, ref)

    def last_seq(self) -> int:
        return self.db.last_seq()

    def close(self) -> None:
        self.db.close()
