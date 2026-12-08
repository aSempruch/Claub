"""Ids the core assigns: a short prefix and a ULID.

A ULID is 48 bits of milliseconds since the epoch and 80 random bits, in
Crockford's base32 (26 characters), so ids sort by creation time.
"""
from __future__ import annotations

import os
import time

_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def ulid(now: float | None = None) -> str:
    """A new ULID for the time *now* (seconds since the epoch, default the current time)."""
    ms = int((time.time() if now is None else now) * 1000)
    if not 0 <= ms < 1 << 48:
        raise ValueError(f"time out of the ULID range: {now!r}")
    value = (ms << 80) | int.from_bytes(os.urandom(10), "big")
    return "".join(_ALPHABET[(value >> shift) & 31] for shift in range(125, -1, -5))


def new_id(prefix: str, now: float | None = None) -> str:
    """``<prefix>_<ULID>``, e.g. ``c_01JD…`` for a conversation."""
    return f"{prefix}_{ulid(now)}"
