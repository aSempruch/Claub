"""Claub's one store: ``data/claub.sqlite3`` (see ``docs/superpowers/specs/2026-11-14-topics-redesign-design.md``).

``Store`` owns the database and hands out one object per kind of record
(``store.topics``, ``store.conversations``, ``store.sessions``, …); each is a
thin class over the shared ``Database``. Later parts move the remaining
stores (messages, reminders, notes, schedules) here the same way.
"""
from __future__ import annotations

import contextlib
from collections.abc import Iterable, Iterator
from pathlib import Path

from claude_assistant.store.continuations import Continuation, Continuations
from claude_assistant.store.conversations import Conversation, Conversations, LinkConflict
from claude_assistant.store.crypto import (
    CryptoError, DecryptionError, LockedError, MissingKeyError, PrivateCipher, is_encrypted, load_cipher_from_env,
)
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
    "Attachment", "Continuation", "Continuations", "Conversation", "Conversations", "CryptoError", "Database",
    "DecryptionError", "Device", "Devices", "Feed", "FeedPage", "FeedRow", "Firing", "Firings", "LinkConflict",
    "LockedError", "Message", "Messages", "MissingKeyError", "Notes", "Page", "Pages", "PrivateCipher",
    "ResyncRequired", "Schedule", "Schedules", "SchemaTooNew", "SchemaTooOld", "Session", "Sessions", "Store",
    "Topic", "Topics", "Turns", "load_cipher_from_env", "new_id", "ulid",
]

# The database's file name under the instance's data directory.
DB_NAME = "claub.sqlite3"
_AUTO = object()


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
    def open(cls, path: Path, *, migrate: bool = True, cipher: PrivateCipher | None | object = _AUTO) -> Store:
        """Open (creating it if absent) and migrate the database at *path*.

        With ``migrate=False`` (the admin command, the debug CLI) a database
        older than this code is refused (``SchemaTooOld``): only the bot migrates.
        When *cipher* is omitted, ``CLAUB_PRIVATE_KEY`` is loaded from the
        environment if set.
        """
        resolved = load_cipher_from_env() if cipher is _AUTO else cipher
        return cls(Database(path, migrate=migrate, cipher=resolved))  # type: ignore[arg-type]

    def configure_privacy(self, private_machines: Iterable[str], cipher: PrivateCipher | None) -> None:
        """Configure which machines' topics are encrypted in this store, and the cipher used for them."""
        self.db.privacy.configure(private_machines, cipher)

    def migrate_private_data(self) -> int:
        """Encrypt any existing plaintext rows belonging to private machines' topics, then VACUUM if any changed.

        Idempotent: already-encrypted values (``enc:v1:...``) are left untouched. Returns the number of rows updated.
        """
        privacy = self.db.privacy
        priv_topics = sorted(privacy.private_topic_ids())
        if not priv_topics:
            return 0
        if privacy.cipher is None:
            raise MissingKeyError("private machine(s) configured without CLAUB_PRIVATE_KEY")
        t_marks = ",".join("?" * len(priv_topics))
        child_topics = [tid for tid in priv_topics if privacy.is_private_child_topic(tid)]
        changed = 0

        def _encrypt_rows(rows, table: str, pk: str, columns: tuple[str, ...]) -> int:
            updated = 0
            for row in rows:
                updates: dict[str, str] = {}
                for col in columns:
                    val = row[col]
                    if val is not None and not is_encrypted(val):
                        updates[col] = privacy.cipher.encrypt(val)
                if updates:
                    sets = ", ".join(f"{col}=?" for col in updates)
                    self.db.execute(f"UPDATE {table} SET {sets} WHERE {pk}=?", (*updates.values(), row[pk]))
                    updated += 1
            return updated

        with self.transaction():
            if child_topics:
                c_marks = ",".join("?" * len(child_topics))
                changed += _encrypt_rows(
                    self.db.all(f"SELECT id, title FROM topics WHERE id IN ({c_marks})", child_topics),
                    "topics", "id", ("title",),
                )
            changed += _encrypt_rows(
                self.db.all(f"SELECT id, before, after FROM topic_log WHERE topic_id IN ({t_marks})", priv_topics),
                "topic_log", "id", ("before", "after"),
            )
            conv_rows = self.db.all(
                f"SELECT id, title, background, pinned_links FROM conversations WHERE topic_id IN ({t_marks})",
                priv_topics,
            )
            changed += _encrypt_rows(conv_rows, "conversations", "id", ("title", "background", "pinned_links"))
            conv_ids = [r["id"] for r in conv_rows]
            if conv_ids:
                for i in range(0, len(conv_ids), 400):
                    chunk = conv_ids[i:i + 400]
                    marks = ",".join("?" * len(chunk))
                    changed += _encrypt_rows(
                        self.db.all(
                            "SELECT id, shown, said, summary, activity, secret, subagent FROM messages"
                            f" WHERE conversation_id IN ({marks})",
                            chunk,
                        ),
                        "messages", "id", ("shown", "said", "summary", "activity", "secret", "subagent"),
                    )
                    changed += _encrypt_rows(
                        self.db.all(f"SELECT id, error FROM turns WHERE conversation_id IN ({marks})", chunk),
                        "turns", "id", ("error",),
                    )
                    changed += _encrypt_rows(
                        self.db.all(f"SELECT id, message FROM continuations WHERE conversation_id IN ({marks})", chunk),
                        "continuations", "id", ("message",),
                    )
            changed += _encrypt_rows(
                self.db.all(f"SELECT id, heading, text FROM notes WHERE topic_id IN ({t_marks})", priv_topics),
                "notes", "id", ("heading", "text"),
            )
            changed += _encrypt_rows(
                self.db.all(f"SELECT id, prompt FROM schedules WHERE topic_id IN ({t_marks})", priv_topics),
                "schedules", "id", ("prompt",),
            )
            changed += _encrypt_rows(
                self.db.all(f"SELECT id, prompt, reason FROM firings WHERE topic_id IN ({t_marks})", priv_topics),
                "firings", "id", ("prompt", "reason"),
            )
            changed += _encrypt_rows(
                self.db.all(f"SELECT id, text FROM reminders WHERE topic_id IN ({t_marks})", priv_topics),
                "reminders", "id", ("text",),
            )
        if changed:
            # Merge FTS5 segments so deleted plaintext tombstones are physically purged before VACUUM.
            with self.transaction():
                self.db.execute("INSERT INTO messages_fts(messages_fts) VALUES('optimize')")
                self.db.execute("INSERT INTO notes_fts(notes_fts) VALUES('optimize')")
            privacy.search_index.invalidate_all()
            self.db.vacuum()
        return changed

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
