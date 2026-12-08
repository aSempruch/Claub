"""The change feed: every resource whose stamp is after a cursor, in stamp order (app protocol v2, section 5).

The stamps are the schema-3 triggers' (``store/schema.py``); this only reads
them. A row is in the feed once, at its latest stamp, so a resource changed
five times since the cursor appears once, as it is now (the caller
serialises it). Only what v2 shows is in it: conversations with an ``app``
link that are not hidden, their shown messages and reminders, and every topic,
schedule, the pins, the settings and the deletion records.

Consistency without a read transaction: ``newest`` is read first and the
page is bounded by it. Every number up to it belongs to a transaction that
has committed (SQLite has one writer, and a write draws its numbers inside
its transaction), so a later reader can only find rows that moved above
it, never one appearing below it; a row restamped meanwhile is in a later
page instead.
"""
from __future__ import annotations

from dataclasses import dataclass

from claude_assistant.store.db import Database

DEFAULT_LIMIT = 500
MAX_LIMIT = 2000
# The settings rows that are feed resources, by key, and the item type each is.
SETTINGS_ITEMS = {"reach": "settings", "pins": "pins"}

_VISIBLE = ("c.hidden = 0 AND EXISTS (SELECT 1 FROM connector_links l"
            " WHERE l.conversation_id = c.id AND l.connector = 'app')")
_SOURCES = (
    "SELECT seq, 'topic' AS kind, id FROM topics WHERE seq > :after AND seq <= :top",
    f"SELECT c.seq, 'conversation', c.id FROM conversations c WHERE c.seq > :after AND c.seq <= :top AND {_VISIBLE}",
    "SELECT m.seq, 'message', CAST(m.id AS TEXT) FROM messages m JOIN conversations c ON c.id = m.conversation_id"
    f" WHERE m.seq > :after AND m.seq <= :top AND m.shown IS NOT NULL AND {_VISIBLE}",
    "SELECT r.seq, 'reminder', r.id FROM reminders r JOIN conversations c ON c.id = r.conversation_id"
    f" WHERE r.seq > :after AND r.seq <= :top AND {_VISIBLE}",
    "SELECT seq, 'schedule', id FROM schedules WHERE seq > :after AND seq <= :top",
    "SELECT seq, CASE key WHEN 'pins' THEN 'pins' ELSE 'settings' END, key FROM settings"
    " WHERE seq > :after AND seq <= :top AND key IN ('reach', 'pins')",
    "SELECT seq, 'deleted.' || kind, id FROM deleted WHERE seq > :after AND seq <= :top",
)
# The newest stamp of each source, scanning each one's seq index from the top.
_NEWEST = (
    "SELECT max(seq) FROM topics",
    f"SELECT c.seq FROM conversations c WHERE {_VISIBLE} ORDER BY c.seq DESC LIMIT 1",
    "SELECT m.seq FROM messages m JOIN conversations c ON c.id = m.conversation_id"
    f" WHERE m.shown IS NOT NULL AND {_VISIBLE} ORDER BY m.seq DESC LIMIT 1",
    f"SELECT r.seq FROM reminders r JOIN conversations c ON c.id = r.conversation_id WHERE {_VISIBLE}"
    " ORDER BY r.seq DESC LIMIT 1",
    "SELECT max(seq) FROM schedules",
    "SELECT max(seq) FROM settings WHERE key IN ('reach', 'pins')",
    "SELECT max(seq) FROM deleted",
)


class ResyncRequired(Exception):
    """The cursor cannot be served: from another database (above every number), or older than the floor."""


@dataclass(frozen=True)
class FeedRow:
    seq: int
    kind: str  # topic | conversation | message | reminder | schedule | pins | settings | deleted.<kind>
    id: str  # a message's is its ``messages.id``; a settings row's its key


@dataclass(frozen=True)
class FeedPage:
    rows: list[FeedRow]
    seq: int  # the cursor to keep: the last row's when ``more``, else the newest
    more: bool


class Feed:
    def __init__(self, db: Database) -> None:
        self._db = db

    def floor(self) -> int:
        """Cursors below this are too old: the deletion records after them were pruned (``meta.feed_floor``)."""
        row = self._db.one("SELECT value FROM meta WHERE key='feed_floor'")
        return int(row["value"]) if row else 0

    def newest(self) -> int:
        """The newest stamp of anything in the feed (0 when there is none): the cursor a bootstrap hands out."""
        best = 0
        for sql in _NEWEST:
            row = self._db.one(sql)
            if row is not None and row[0] is not None:
                best = max(best, int(row[0]))
        return best

    def check(self, after: int) -> None:
        """Raise ``ResyncRequired`` when *after* cannot be served."""
        if after > self._db.last_seq() or after < self.floor():
            raise ResyncRequired(f"cursor {after} cannot be served")

    def items(self, after: int, limit: int = DEFAULT_LIMIT) -> FeedPage:
        """The rows stamped after *after*, oldest first, at most *limit* (1 to ``MAX_LIMIT``)."""
        self.check(after)
        limit = max(1, min(MAX_LIMIT, limit))
        top = self.newest()
        sql = " UNION ALL ".join(_SOURCES) + " ORDER BY 1 LIMIT :limit"
        found = self._db.all(sql, {"after": after, "top": top, "limit": limit + 1})
        rows = [FeedRow(int(r[0]), r[1], r[2]) for r in found[:limit]]
        more = len(found) > limit
        return FeedPage(rows, rows[-1].seq if more else max(after, top), more)
