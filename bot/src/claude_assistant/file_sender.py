"""Extract [FILE:/path] markers from agent responses.

Connector-neutral: it returns paths, and each connector attaches them its own
way (the Discord connector builds ``discord.File``s for each send attempt).

A marker attaches a file only from ``Layout.agent_file_roots``: the
workspace, the label's attachments folder and /tmp/playwright, never from a
``.git``/``.claude*`` directory in them. Anything else the bot process can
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

# The same set the browser and file-download MCPs refuse to write into.
PROTECTED_DIRS = frozenset({".git", ".claude", ".claude-skills", ".claude-agents"})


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
        if PROTECTED_DIRS.intersection(inside.parts):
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
