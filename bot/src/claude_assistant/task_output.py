"""The end of a background command's output, from the file the CLI writes it to, here or on a machine's host."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from pathlib import Path

from .remote import Remote, remote_command, ssh_env

log = logging.getLogger(__name__)

TAIL_BYTES = 16_000
# A file is read at most this often, however many clients watch it: on a machine each read is an ssh.
FRESH_S = 1.5
REMOTE_TIMEOUT_S = 10
_ESCAPES = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")


def readable(raw: bytes) -> str:
    """The end of a terminal's output as text: no colours, a line drawn over (a progress bar) as it last was, and no
    first line cut in the middle."""
    text = _ESCAPES.sub("", raw.decode(errors="replace")).replace("\r\n", "\n")
    if len(raw) >= TAIL_BYTES and "\n" in text:
        text = text.split("\n", 1)[1]
    return "\n".join(line.rstrip("\r").rsplit("\r", 1)[-1] for line in text.split("\n")).rstrip()


class TaskOutput:
    """The output file *path* of one task, which the result of tool call *call* named."""

    def __init__(self, path: str, call: str) -> None:
        self.path, self.call = path, call
        self._text: str | None = None
        self._read_at = float("-inf")
        self._lock = asyncio.Lock()

    async def tail(self, remote: Remote | None) -> str | None:
        """The end of it, as ``readable``; the last one read when it cannot be read now, None before one."""
        async with self._lock:
            if time.monotonic() - self._read_at < FRESH_S:
                return self._text
            try:
                raw = await (asyncio.to_thread(self._here) if remote is None else self._there(remote))
                self._text = readable(raw)
            except (OSError, TimeoutError) as exc:
                log.info("Could not read a background task's output: %s", type(exc).__name__)
            self._read_at = time.monotonic()
            return self._text

    def _here(self) -> bytes:
        with Path(self.path).open("rb") as file:
            file.seek(max(0, file.seek(0, os.SEEK_END) - TAIL_BYTES))
            return file.read(TAIL_BYTES)

    async def _there(self, remote: Remote) -> bytes:
        argv = remote_command(remote, Path("/"), {}, ["tail", "-c", str(TAIL_BYTES), "--", self.path], forward=False)
        process = await asyncio.create_subprocess_exec(
            *argv, env=ssh_env(os.environ), stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
        try:
            raw, _ = await asyncio.wait_for(process.communicate(), REMOTE_TIMEOUT_S)
        finally:
            if process.returncode is None:
                process.kill()
        if process.returncode:
            raise OSError(f"tail exited {process.returncode}")
        return raw
