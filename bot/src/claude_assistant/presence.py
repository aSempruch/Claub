"""What each device shows now, as its ``presence`` frames say (protocol v2, section 12).

Used only to decide who is pushed. A device *shows* a conversation when its
last frame named it with ``visible`` and arrived within ``TTL_S``. Alan is
*active* there when that frame also had ``active`` (he touched the device)
and arrived within ``ACTIVE_S``: a client says so again on every touch, so
"active" that is not renewed lapses in half a minute, and a reply that was
held back for it is then pushed (``notifications``).

Frames are kept per connection (*key*: one socket and device), so two tabs
of one browser do not overwrite each other and one closing does not clear
the other's; what is asked for is device ids.

In memory: a restart forgets it, and the clients say it again when their
sockets reconnect. ``on_change`` is called after every update and clear.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

TTL_S = 120.0
ACTIVE_S = 30.0


@dataclass(frozen=True)
class _Shown:
    device_id: str | None
    conversation_id: str | None
    visible: bool
    active: bool
    at: float


class Presence:
    def __init__(self) -> None:
        self._by_key: dict[str, _Shown] = {}
        self.on_change: Callable[[], None] | None = None

    def _changed(self) -> None:
        if self.on_change is not None:
            self.on_change()

    def update(self, key: str, conversation_id: str | None, *, visible: bool, active: bool, at: float,
               device_id: str | None = None) -> None:
        """Record what the connection *key* (of device *device_id*) shows as of *at*."""
        self._by_key[key] = _Shown(device_id, conversation_id, visible, active, at)
        self._changed()

    def clear(self, key: str) -> None:
        if self._by_key.pop(key, None) is not None:
            self._changed()

    def _current(self, conversation_id: str, now: float) -> list[_Shown]:
        return [s for s in self._by_key.values()
                if s.conversation_id == conversation_id and s.visible and now - s.at <= TTL_S]

    def showing(self, conversation_id: str, now: float) -> set[str]:
        """The ids of the devices that have the conversation on screen."""
        return {s.device_id for s in self._current(conversation_id, now) if s.device_id is not None}

    def active_until(self, conversation_id: str, now: float) -> float | None:
        """When Alan stops counting as active on the conversation unless a client says so again; None when he is
        not active on it now."""
        ends = [s.at + ACTIVE_S for s in self._current(conversation_id, now) if s.active and now - s.at <= ACTIVE_S]
        return max(ends) if ends else None

    def active_on(self, conversation_id: str, now: float) -> bool:
        """Whether Alan is using some device that shows the conversation."""
        return self.active_until(conversation_id, now) is not None

    def prune(self, now: float) -> None:
        """Forget frames that lapsed."""
        for key in [k for k, s in self._by_key.items() if now - s.at > TTL_S]:
            del self._by_key[key]
