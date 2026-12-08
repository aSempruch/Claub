"""The devices Claub can push to: a phone (FCM) or a browser (Web Push).

One row per device. A registration keeps what the client said about itself
(``capabilities``, ``client``) and who registered it (``actor``).

``fcm_token`` holds the FCM token, or ``''`` for a Web Push device, whose
subscription (``{"endpoint", "keys": {"p256dh", "auth"}, "origin"}``) is
JSON in ``subscription``. ``target`` is whichever of the two the device's
sender takes.

One phone or browser is one row: registering a token or an endpoint that
another id holds removes the other row, so a reinstall (a new id) is never
pushed twice.
"""
from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass

from claude_assistant.store.db import Database

KINDS = ("fcm", "webpush")
# What a device may say it can do (unknown values are kept and ignored).
CALLS, BUBBLES, SILENT_PUSH = "calls", "bubbles", "silent_push"
# It installs Android releases from this server: it gets ``UpdatePush`` (2.9).
APP_UPDATE = "app_update"
# A device with this many errors in a row from its push service shows as ``failing``.
FAILING_AFTER = 3


@dataclass(frozen=True)
class Device:
    device_id: str
    fcm_token: str
    name: str
    updated_at: float
    kind: str = "fcm"
    subscription: str | None = None  # JSON, for kind webpush
    capabilities: tuple[str, ...] = ()
    client: str | None = None  # X-Claub-Client of the registering request
    actor: str | None = None  # who registered it
    last_seen_at: float | None = None
    push_errors: int = 0

    @property
    def target(self) -> str:
        """What the device's sender is given: the FCM token, or the subscription JSON."""
        return self.subscription or "" if self.kind == "webpush" else self.fcm_token

    def can(self, capability: str) -> bool:
        return capability in self.capabilities


def _device(row: sqlite3.Row) -> Device:
    try:
        capabilities = json.loads(row["capabilities"]) if row["capabilities"] else []
    except ValueError:
        capabilities = []
    return Device(
        device_id=row["device_id"], fcm_token=row["fcm_token"], name=row["name"], updated_at=row["updated_at"],
        kind=row["kind"], subscription=row["subscription"],
        capabilities=tuple(c for c in capabilities if isinstance(c, str)) if isinstance(capabilities, list) else (),
        client=row["client"], actor=row["actor"], last_seen_at=row["last_seen_at"],
        push_errors=row["push_errors"],
    )


def endpoint_of(subscription: str | None) -> str | None:
    """The push endpoint of a stored subscription, which names the browser."""
    try:
        endpoint = json.loads(subscription or "").get("endpoint")
    except (ValueError, AttributeError):
        return None
    return endpoint if isinstance(endpoint, str) else None


class Devices:
    def __init__(self, db: Database) -> None:
        self._db = db

    def all(self) -> list[Device]:
        return [_device(r) for r in self._db.all("SELECT * FROM devices ORDER BY updated_at, device_id")]

    def get(self, device_id: str) -> Device | None:
        row = self._db.one("SELECT * FROM devices WHERE device_id = ?", (device_id,))
        return _device(row) if row else None

    def register(
        self, device_id: str, *, kind: str, target: str, name: str, capabilities: list[str] | tuple[str, ...] = (),
        client: str | None = None, actor: str | None = None, now: float | None = None,
    ) -> Device:
        """Add a device, or replace everything known about *device_id*; its error count starts over.

        *target* is the FCM token, or the subscription JSON for ``webpush``.
        Another id holding the same token or endpoint is removed.
        """
        if kind not in KINDS:
            raise ValueError(f"unknown device kind {kind!r}")
        now = time.time() if now is None else now
        token, subscription = (target, None) if kind == "fcm" else ("", target)
        with self._db.transaction():
            if kind == "fcm":
                self._db.execute(
                    "DELETE FROM devices WHERE kind = 'fcm' AND fcm_token = ? AND device_id != ?", (token, device_id))
            else:
                endpoint = endpoint_of(subscription)
                for other in self.all():
                    if other.device_id != device_id and other.kind == "webpush" \
                            and endpoint_of(other.subscription) == endpoint:
                        self.remove(other.device_id)
            self._db.execute(
                "INSERT INTO devices (device_id, fcm_token, name, updated_at, kind, subscription, capabilities,"
                " client, actor, last_seen_at, push_errors) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)"
                " ON CONFLICT(device_id) DO UPDATE SET fcm_token = excluded.fcm_token, name = excluded.name,"
                " updated_at = excluded.updated_at, kind = excluded.kind, subscription = excluded.subscription,"
                " capabilities = excluded.capabilities, client = excluded.client,"
                " actor = excluded.actor, last_seen_at = excluded.last_seen_at, push_errors = 0",
                (device_id, token, name, now, kind, subscription, json.dumps(list(capabilities)), client, actor, now),
            )
        return self.get(device_id)

    def remove(self, device_id: str) -> None:
        self._db.execute("DELETE FROM devices WHERE device_id = ?", (device_id,))

    def seen(self, device_id: str, now: float) -> None:
        """The device was heard from (a presence frame)."""
        self._db.execute("UPDATE devices SET last_seen_at = ? WHERE device_id = ?", (now, device_id))

    def pushed(self, device_id: str, ok: bool) -> None:
        """Count a push to the device: a success clears its errors in a row, an error adds one."""
        if ok:
            self._db.execute("UPDATE devices SET push_errors = 0 WHERE device_id = ? AND push_errors != 0", (device_id,))
        else:
            self._db.execute("UPDATE devices SET push_errors = push_errors + 1 WHERE device_id = ?", (device_id,))
