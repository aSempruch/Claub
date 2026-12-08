"""The instance's one ordered pin list (protocol v2): topics and conversations, in ``settings['pins']``.

A change restamps the pins row (its trigger) and every topic and
conversation whose ``pinned`` flipped, in one transaction, so a client
following the feed never shows a stale pin.
"""
from __future__ import annotations

import json
from typing import Any

from claude_assistant.store.db import Database

KEY = "pins"
KINDS = ("topic", "conversation")


class Pins:
    def __init__(self, db: Database) -> None:
        self._db = db

    def get(self) -> list[dict[str, str]]:
        row = self._db.one("SELECT value FROM settings WHERE key=?", (KEY,))
        if row is None:
            return []
        try:
            items = json.loads(row["value"]).get("items", [])
        except (ValueError, AttributeError):
            return []
        return [{"kind": i["kind"], "id": i["id"]} for i in items
                if isinstance(i, dict) and i.get("kind") in KINDS and isinstance(i.get("id"), str)]

    def check(self, kind: Any, item_id: Any) -> dict[str, str]:
        """A pin naming a topic or a conversation that exists; ``ValueError`` otherwise."""
        if kind not in KINDS or not isinstance(item_id, str):
            raise ValueError("a pin is {kind: topic or conversation, id}")
        table = "topics" if kind == "topic" else "conversations"
        if self._db.one(f"SELECT 1 FROM {table} WHERE id=?", (item_id,)) is None:
            raise ValueError(f"there is no {kind} {item_id}")
        return {"kind": kind, "id": item_id}

    def put(self, items: list[dict[str, str]]) -> list[dict[str, str]]:
        """Replace the list (duplicates dropped); returns the pins whose ``pinned`` flipped."""
        unique: list[dict[str, str]] = []
        for item in items:
            if item not in unique:
                unique.append(item)
        with self._db.transaction():
            old = self.get()
            if unique == old:
                return []
            self._db.execute(
                "INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (KEY, json.dumps({"items": unique})))
            flipped = [p for p in old if p not in unique] + [p for p in unique if p not in old]
            for p in flipped:
                table = "topics" if p["kind"] == "topic" else "conversations"
                self._db.execute(f"UPDATE {table} SET touched = touched + 1 WHERE id=?", (p["id"],))
            return flipped

    def add(self, kind: str, item_id: str) -> list[dict[str, str]]:
        pin = {"kind": kind, "id": item_id}
        current = self.get()
        return [] if pin in current else self.put(current + [pin])

    def remove(self, kind: str, item_id: str) -> list[dict[str, str]]:
        pin = {"kind": kind, "id": item_id}
        return self.put([p for p in self.get() if p != pin])
