"""A topic's instructions, ``TOPIC.md`` in its folder, read and written for a client (topics layout only).

``TOPIC_CAP`` (4 KB, the prompt's cap per topic) is not cut to: a write
that takes a file over it is refused, and so is one that makes a file
already over it (a top-level file the move kept whole) larger. Any other
edit of such a file goes. A write is atomic (a temporary file renamed over the old one)
and logged (``topic_log`` action ``instructions``, the sizes before and
after). The ``etag`` is the text's SHA-1, so a client's ``If-Match`` catches
an edit made meanwhile by the agent or another client.
"""
from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path

from claude_assistant.instructions import TOPIC_CAP

NAME = "TOPIC.md"


class TooLarge(ValueError):
    """The text would take the file over ``TOPIC_CAP`` bytes, or make a file already over it larger."""


def over_cap(text: str) -> bool:
    return len(text.encode()) > TOPIC_CAP


def etag(text: str) -> str:
    return '"' + hashlib.sha1(text.encode()).hexdigest() + '"'


def _path(layout, topic_id: str) -> Path:
    return layout.folder_path(topic_id) / NAME


def read_instructions(layout, topic_id: str) -> str:
    """The topic's ``TOPIC.md`` ("" when it has none)."""
    try:
        return _path(layout, topic_id).read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def write_instructions(layout, topics, topic_id: str, text: str, *, actor: str) -> str:
    """Replace the topic's ``TOPIC.md`` with *text*; returns its new etag. ``TooLarge`` over the cap."""
    size = len(text.encode())
    before = read_instructions(layout, topic_id)
    had = len(before.encode())
    if size > TOPIC_CAP and size > had:
        raise TooLarge(f"TOPIC.md may be at most {TOPIC_CAP} bytes; this is {size}" if had <= TOPIC_CAP else
                       f"TOPIC.md is over its {TOPIC_CAP}-byte cap ({had} bytes) and may not grow; this is {size}")
    path = _path(layout, topic_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".TOPIC.md.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    topics._log(topic_id, actor, "instructions", None, {"bytes": len(before.encode())}, {"bytes": size})
    return etag(text)
