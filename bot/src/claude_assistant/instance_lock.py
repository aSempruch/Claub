"""The instance lock: ``data/.bot.lock``, held exclusively by the bot for its lifetime.

A second bot on the same instance refuses to start. ``flock`` works across
containers that share the bind mount, which a port check cannot see. The
lock goes when its holder's process ends, however it ends.
"""
from __future__ import annotations

import fcntl
import os
from pathlib import Path

LOCK_NAME = ".bot.lock"


class Locked(RuntimeError):
    """Another process holds the instance lock."""


class Held:
    """The lock, held until ``close`` (or the process's end)."""

    def __init__(self, fd: int, path: Path) -> None:
        self._fd: int | None = fd
        self.path = path

    def close(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def __enter__(self) -> Held:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def hold(data_dir: Path) -> Held:
    """Take the instance lock of *data_dir* without waiting; ``Locked`` when another process has it."""
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / LOCK_NAME
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise Locked(f"{path} is held by another process (the bot, or the move tool)") from None
    except BaseException:
        os.close(fd)
        raise
    return Held(fd, path)
