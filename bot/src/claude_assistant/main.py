"""The ``claude-assistant`` console script: process-level setup, then the instance (``instance.main``)."""
from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path

from dotenv import load_dotenv

from claude_assistant import instance
from claude_assistant.instance import SNAPSHOT_PREFIX

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
log = logging.getLogger("claude_assistant")
logging.getLogger("claude_assistant.claude_process").setLevel(logging.DEBUG)


def use_claub_tmpdir() -> None:
    """Make ``CLAUB_TMPDIR``, when set, this process's temporary directory.

    Claub's own temporary files (the config snapshot with its private MCP files, which hold secrets, and the
    one-shot calls' working directory) then stay there (for example a mode-700 folder of their own),
    out of a ``/tmp`` other users can list and systemd-tmpfiles ages out under a long-running service. Only
    this Python process: ``TMPDIR`` is left alone, so every ``claude`` Claub starts keeps the user's.
    """
    tmp = os.environ.get("CLAUB_TMPDIR", "").strip()
    if tmp:
        tempfile.tempdir = tmp


def remove_stale_snapshots(tmp: Path | None = None) -> int:
    """Remove config snapshots (with their private MCP files, which hold secrets) left by earlier runs.

    Only the bot calls this, at its start, before making its own; returns how many it removed.
    """
    import shutil  # noqa: PLC0415

    removed = 0
    for path in Path(tmp or tempfile.gettempdir()).glob(SNAPSHOT_PREFIX + "*"):
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
            removed += 1
    if removed:
        log.info("Removed %d config snapshot(s) left by an earlier run", removed)
    return removed


def main() -> None:
    # Load .envrc from bot/ directory
    bot_dir = Path(__file__).resolve().parents[2]
    load_dotenv(bot_dir / ".envrc")
    use_claub_tmpdir()
    # Before this run makes its own snapshot, which shares the prefix.
    remove_stale_snapshots()
    instance.main()


if __name__ == "__main__":
    main()
