"""Server-side AES-256-GCM encryption and in-memory FTS5 search for private machines' database records.

Topics under a ``private: true`` machine (``claub.yaml`` ``machines.<name>.private``) share ``data/claub.sqlite3``
with the rest of the instance so the app's unified feed, sync and UI work unchanged. To keep private text out of
plaintext SQLite tables, backups and on-disk FTS5 indexes, their text columns are encrypted with one 32-byte key
loaded from ``CLAUB_PRIVATE_KEY`` (a mode-0600 file kept outside ``data/`` and outside the instance git repository).

Ciphertext values use the prefix ``enc:v1:`` followed by URL-safe base64 of ``nonce (12 B) || ciphertext || tag (16 B)``.
On-disk FTS5 triggers skip ``enc:v1:%`` rows; private messages and notes are indexed only in an in-memory SQLite FTS5
database inside the running process so ``memory:search`` and ``GET /search`` keep full stemming, phrase matching and
BM25 ranking without ever writing plaintext search tokens to disk.
"""
from __future__ import annotations

import base64
import binascii
import os
import sqlite3
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

if TYPE_CHECKING:
    from claude_assistant.store.db import Database

ENC_PREFIX = "enc:v1:"
KEY_ENV = "CLAUB_PRIVATE_KEY"
_KEY_BYTES = 32
_NONCE_BYTES = 12


class CryptoError(RuntimeError):
    """Base error for private database encryption."""


class MissingKeyError(CryptoError):
    """Private data cannot be written or configured because ``CLAUB_PRIVATE_KEY`` is missing."""


class LockedError(CryptoError):
    """Encrypted private data cannot be read because ``CLAUB_PRIVATE_KEY`` is not loaded."""


class DecryptionError(CryptoError):
    """Encrypted private data could not be decrypted (wrong key or tampered ciphertext)."""


def is_encrypted(value: str | None) -> bool:
    """Whether *value* carries the ``enc:v1:`` ciphertext marker."""
    return isinstance(value, str) and value.startswith(ENC_PREFIX)


def generate_key() -> bytes:
    """A fresh 32-byte AES-256 key."""
    return os.urandom(_KEY_BYTES)


def encode_key(key: bytes) -> str:
    """URL-safe base64 representation of a 32-byte key (suitable for a key file)."""
    if len(key) != _KEY_BYTES:
        raise ValueError(f"private key must be {_KEY_BYTES} bytes, got {len(key)}")
    return base64.urlsafe_b64encode(key).decode("ascii")


def parse_key(text: str) -> bytes:
    """Parse a 32-byte key encoded as URL-safe/standard base64 or 64 hex chars."""
    raw_text = text.strip()
    if not raw_text:
        raise ValueError("private key file is empty")
    if len(raw_text) == _KEY_BYTES * 2:
        try:
            key = bytes.fromhex(raw_text)
            if len(key) == _KEY_BYTES:
                return key
        except ValueError:
            pass
    padded = raw_text + "=" * (-len(raw_text) % 4)
    for decoder in (base64.urlsafe_b64decode, base64.b64decode):
        try:
            key = decoder(padded)
        except (binascii.Error, ValueError):
            continue
        if len(key) == _KEY_BYTES:
            return key
    raise ValueError(f"private key must decode to {_KEY_BYTES} bytes (base64 or 64-char hex)")


def load_key(path: Path) -> bytes:
    """Read and validate a 32-byte key from *path*."""
    return parse_key(path.read_text(encoding="utf-8"))


def load_cipher_from_env() -> PrivateCipher | None:
    """Load ``PrivateCipher`` from ``CLAUB_PRIVATE_KEY`` (a file path), or None when unset/empty."""
    raw = os.environ.get(KEY_ENV, "").strip()
    if not raw:
        return None
    return PrivateCipher(load_key(Path(raw)))


class PrivateCipher:
    """Authenticated AES-256-GCM cipher for private text columns."""

    def __init__(self, key: bytes) -> None:
        if len(key) != _KEY_BYTES:
            raise ValueError(f"private key must be {_KEY_BYTES} bytes, got {len(key)}")
        self._aesgcm = AESGCM(key)

    def encrypt(self, plaintext: str) -> str:
        nonce = os.urandom(_NONCE_BYTES)
        ct = self._aesgcm.encrypt(nonce, plaintext.encode("utf-8"), None)
        return ENC_PREFIX + base64.urlsafe_b64encode(nonce + ct).decode("ascii")

    def decrypt(self, value: str) -> str:
        if not value.startswith(ENC_PREFIX):
            return value
        payload = value[len(ENC_PREFIX):]
        try:
            raw = base64.urlsafe_b64decode(payload)
        except (binascii.Error, ValueError) as exc:
            raise DecryptionError("corrupt ciphertext encoding") from exc
        if len(raw) < _NONCE_BYTES + 16:
            raise DecryptionError("ciphertext is truncated")
        nonce, ct = raw[:_NONCE_BYTES], raw[_NONCE_BYTES:]
        try:
            return self._aesgcm.decrypt(nonce, ct, None).decode("utf-8")
        except (InvalidTag, UnicodeDecodeError) as exc:
            raise DecryptionError("failed to decrypt private record (wrong key or corrupt data)") from exc

    def encrypt_opt(self, value: str | None) -> str | None:
        return None if value is None else self.encrypt(value)

    def decrypt_opt(self, value: str | None) -> str | None:
        return None if value is None else self.decrypt(value)


class PrivateSearchIndex:
    """In-memory SQLite FTS5 index for private messages and notes (never persisted to disk)."""

    def __init__(self) -> None:
        self._conn = sqlite3.connect(":memory:", check_same_thread=False)
        self._conn.execute("CREATE VIRTUAL TABLE p_messages USING fts5(said, tokenize='porter unicode61')")
        self._conn.execute("CREATE VIRTUAL TABLE p_notes USING fts5(heading, text, tokenize='porter unicode61')")
        self._messages_ready = False
        self._notes_ready = False

    def close(self) -> None:
        self._conn.close()

    def invalidate_messages(self) -> None:
        self._messages_ready = False
        self._conn.execute("DELETE FROM p_messages")

    def invalidate_notes(self) -> None:
        self._notes_ready = False
        self._conn.execute("DELETE FROM p_notes")

    def invalidate_all(self) -> None:
        self.invalidate_messages()
        self.invalidate_notes()

    def add_message(self, message_id: int, said: str | None) -> None:
        if not self._messages_ready or said is None:
            return
        self._conn.execute("DELETE FROM p_messages WHERE rowid=?", (message_id,))
        self._conn.execute("INSERT INTO p_messages(rowid, said) VALUES (?, ?)", (message_id, said))

    def remove_messages(self, message_ids: Iterable[int]) -> None:
        if not self._messages_ready:
            return
        for mid in message_ids:
            self._conn.execute("DELETE FROM p_messages WHERE rowid=?", (mid,))

    def ensure_messages(self, db: Database, privacy: PrivacyGuard) -> None:
        if self._messages_ready:
            return
        self._conn.execute("DELETE FROM p_messages")
        priv_topics = privacy.private_topic_ids()
        if priv_topics:
            marks = ",".join("?" * len(priv_topics))
            rows = db.all(
                "SELECT m.id, m.said FROM messages m JOIN conversations c ON c.id = m.conversation_id"
                f" WHERE c.topic_id IN ({marks}) AND m.said IS NOT NULL",
                tuple(priv_topics),
            )
            batch = [(r["id"], privacy.decrypt(r["said"])) for r in rows]
            self._conn.executemany("INSERT INTO p_messages(rowid, said) VALUES (?, ?)", batch)
        self._messages_ready = True

    def ensure_notes(self, db: Database, privacy: PrivacyGuard) -> None:
        if self._notes_ready:
            return
        self._conn.execute("DELETE FROM p_notes")
        priv_topics = privacy.private_topic_ids()
        if priv_topics:
            marks = ",".join("?" * len(priv_topics))
            rows = db.all(
                f"SELECT id, heading, text FROM notes WHERE topic_id IN ({marks})",
                tuple(priv_topics),
            )
            batch = [(r["id"], privacy.decrypt(r["heading"]) or "", privacy.decrypt(r["text"]) or "") for r in rows]
            self._conn.executemany("INSERT INTO p_notes(rowid, heading, text) VALUES (?, ?, ?)", batch)
        self._notes_ready = True

    def search_messages(self, expression: str, limit: int) -> list[tuple[int, str, float]]:
        rows = self._conn.execute(
            "SELECT rowid, snippet(p_messages, 0, '«', '»', ' … ', 24) AS snippet, bm25(p_messages) AS score "
            "FROM p_messages WHERE p_messages MATCH ? ORDER BY score LIMIT ?",
            (expression, limit),
        ).fetchall()
        return [(int(r[0]), str(r[1]), float(r[2])) for r in rows]

    def search_notes(self, expression: str, limit: int) -> list[tuple[int, str, float]]:
        rows = self._conn.execute(
            "SELECT rowid, snippet(p_notes, 1, '«', '»', ' … ', 24) AS snippet, bm25(p_notes, 2.0, 1.0) AS score "
            "FROM p_notes WHERE p_notes MATCH ? ORDER BY score LIMIT ?",
            (expression, limit),
        ).fetchall()
        return [(int(r[0]), str(r[1]), float(r[2])) for r in rows]


class PrivacyGuard:
    """Per-Database privacy policy, cipher and in-memory private FTS5 index."""

    def __init__(self, db: Database, *, private_machines: Iterable[str] = (), cipher: PrivateCipher | None = None) -> None:
        self._db = db
        self.private_machines: frozenset[str] = frozenset(private_machines)
        self.cipher: PrivateCipher | None = cipher
        self.search_index = PrivateSearchIndex()
        self._topic_cache: dict[str, tuple[bool, bool]] = {}  # topic_id -> (is_private, is_child)
        self._private_topics_cache: frozenset[str] | None = None

    def configure(self, private_machines: Iterable[str], cipher: PrivateCipher | None) -> None:
        machines = frozenset(private_machines)
        if machines and cipher is None:
            raise MissingKeyError("private machine(s) configured without CLAUB_PRIVATE_KEY")
        self.private_machines = machines
        self.cipher = cipher
        self.invalidate_topics()
        self.search_index.invalidate_all()

    def close(self) -> None:
        self.search_index.close()

    def invalidate_topics(self) -> None:
        self._topic_cache.clear()
        self._private_topics_cache = None

    def _classify_topic(self, topic_id: str | None) -> tuple[bool, bool]:
        """Return ``(in_private_tree, is_private_child)`` for *topic_id*."""
        if not self.private_machines or not topic_id:
            return False, False
        cached = self._topic_cache.get(topic_id)
        if cached is not None:
            return cached
        rows = self._db.all(
            "WITH RECURSIVE up(id, parent_id, machine, depth) AS ("
            " SELECT id, parent_id, machine, 0 FROM topics WHERE id=?"
            " UNION ALL SELECT t.id, t.parent_id, t.machine, up.depth + 1"
            " FROM topics t JOIN up ON t.id = up.parent_id)"
            " SELECT id, machine, depth FROM up ORDER BY depth",
            (topic_id,),
        )
        if not rows:
            return False, False
        own_machine = rows[0]["machine"]
        ancestor_private = any(r["machine"] in self.private_machines for r in rows)
        result = (ancestor_private, ancestor_private and own_machine is None)
        self._topic_cache[topic_id] = result
        return result

    def is_private_topic(self, topic_id: str | None) -> bool:
        return self._classify_topic(topic_id)[0]

    def is_private_child_topic(self, topic_id: str | None) -> bool:
        return self._classify_topic(topic_id)[1]

    def is_private_conversation(self, conversation_id: str | None) -> bool:
        if not self.private_machines or not conversation_id:
            return False
        row = self._db.one("SELECT topic_id FROM conversations WHERE id=?", (conversation_id,))
        return self.is_private_topic(row["topic_id"]) if row is not None else False

    def private_topic_ids(self) -> frozenset[str]:
        if not self.private_machines:
            return frozenset()
        if self._private_topics_cache is not None:
            return self._private_topics_cache
        marks = ",".join("?" * len(self.private_machines))
        rows = self._db.all(
            "WITH RECURSIVE down(id) AS ("
            f" SELECT id FROM topics WHERE machine IN ({marks})"
            " UNION ALL SELECT t.id FROM topics t JOIN down ON t.parent_id = down.id)"
            " SELECT id FROM down",
            tuple(self.private_machines),
        )
        self._private_topics_cache = frozenset(r["id"] for r in rows)
        return self._private_topics_cache

    def encrypt(self, private: bool, value: str | None) -> str | None:
        if value is None or not private:
            return value
        if self.cipher is None:
            raise MissingKeyError("private machine configured without CLAUB_PRIVATE_KEY")
        return self.cipher.encrypt(value)

    def decrypt(self, value: str | None) -> str | None:
        if value is None or not is_encrypted(value):
            return value
        if self.cipher is None:
            raise LockedError("encrypted private data cannot be read without CLAUB_PRIVATE_KEY")
        return self.cipher.decrypt(value)
