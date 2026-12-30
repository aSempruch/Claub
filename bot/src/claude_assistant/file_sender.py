"""Extract [FILE:/path] markers from agent responses.

Connector-neutral: it returns paths, and each connector attaches them its own
way (the Discord connector builds ``discord.File``s for each send attempt).

A marker attaches a file only from ``Layout.agent_file_roots``: the
workspace, the label's attachments folder and /tmp/playwright, never from a
``.git``/``.claude`` directory or a topic's ``skills``/``subagents`` folder.
Anything else the bot process can
read (credentials, config) is refused like a missing file: the marker is dropped and a warning logged.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Sequence
from pathlib import Path


log = logging.getLogger(__name__)

FILE_PATTERN = re.compile(r"\[FILE:(.*?)\]")

# The same rules the browser and file-download MCPs enforce.
PROTECTED_DIRS = frozenset({".git", ".claude"})
TOPIC_PROTECTED_DIRS = frozenset({"skills", "subagents"})


def _is_protected(parts: Sequence[str]) -> bool:
    if PROTECTED_DIRS.intersection(parts):
        return True
    if parts and parts[0] in TOPIC_PROTECTED_DIRS:
        return True
    if len(parts) >= 3 and parts[0] == "topics" and parts[2] in TOPIC_PROTECTED_DIRS:
        return True
    if len(parts) >= 5 and parts[0] == "machines" and parts[2] == "topics" and parts[4] in TOPIC_PROTECTED_DIRS:
        return True
    return False


def _confined(path: Path, roots: Sequence[Path]) -> Path | None:
    """*path*'s real path when it lies in one of *roots* outside a protected dir."""
    if not path.is_absolute():
        return None
    real = Path(os.path.realpath(path))
    for root in roots:
        try:
            inside = real.relative_to(os.path.realpath(root))
        except ValueError:
            continue
        if _is_protected(inside.parts):
            return None
        return real
    return None


def extract_files(text: str, roots: Sequence[Path]) -> tuple[str, list[Path]]:
    """Parse [FILE:/path] markers from text.

    Returns the cleaned text (markers removed) and the real paths of the
    marked files that lie in *roots* and are readable files.
    """
    matches = FILE_PATTERN.findall(text)
    if not matches:
        return text, []

    files: list[Path] = []
    for path_str in matches:
        path = Path(path_str.strip())
        real = _confined(path, roots)
        if real is None:
            log.warning("File attachment refused, outside the agent's folders: %s", path)
            continue
        if not real.is_file():
            log.warning("File attachment not found: %s", path)
            continue
        if not os.access(real, os.R_OK):
            log.warning("File attachment not readable: %s", path)
            continue
        files.append(real)

    cleaned = FILE_PATTERN.sub("", text).strip()
    return cleaned, files
