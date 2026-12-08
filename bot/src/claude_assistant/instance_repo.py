"""The nightly commit of the instance repository (``/claub/.git``): notes, instructions, skills, config.

An instance directory is a git repository by hand (its owner made it one);
Claub commits to it once a night, after the daily backup, so the agents'
notes have a history. Only what an agent reads as memory or instructions is
added, by pathspec: ``config/``, and in each topic folder ``TOPIC.md``,
``HEARTBEAT.md``, ``memory/``, ``.claude-skills/``, ``.claude-agents/`` and
``_original/``. Nested repositories and work files stay out, as they
are today. Git runs the way the git MCP runs it (``mcps/git/helpers.py``:
``-c`` overrides, no pager, a clean environment), and a repository whose own
config names a program is refused. Nothing is pushed.
"""
from __future__ import annotations

import importlib.util
import logging
from datetime import datetime
from pathlib import Path
from types import ModuleType

log = logging.getLogger(__name__)

# What is committed from each topic folder.
TOPIC_PATHS = ("TOPIC.md", "HEARTBEAT.md", "memory", ".claude-skills", ".claude-agents", "_original")
AUTHOR = ("-c", "user.name=Claub", "-c", "user.email=claub@localhost")

_helpers: ModuleType | None = None


class RepoRefused(RuntimeError):
    """The instance repository must not be touched (its config names a program, or git failed)."""


def git_helpers() -> ModuleType:
    """The git MCP's hardening helpers (``mcps/git/helpers.py``, beside ``bot/`` in the repo and the image)."""
    global _helpers
    if _helpers is None:
        path = Path(__file__).resolve().parents[3] / "mcps" / "git" / "helpers.py"
        spec = importlib.util.spec_from_file_location("claub_git_helpers", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _helpers = module
    return _helpers


def pathspecs(home: Path, layout) -> list[str]:
    """The paths under *home* the commit adds, those that exist, relative to *home*."""
    found = ["config"] if (home / "config").is_dir() else []
    for folder in sorted(f for topics in layout.topics_dirs() for f in topics.glob("*/")):
        if folder.is_symlink():
            continue
        for name in TOPIC_PATHS:
            path = folder / name
            if path.exists() and not path.is_symlink():
                found.append(path.relative_to(home).as_posix())
    return found


def commit_notes(home: Path, layout, now: datetime) -> str | None:
    """Commit the notes and instructions of the instance at *home*; the new commit's id, or None.

    None: *home* is not a repository (no real ``.git`` directory), or nothing
    changed. ``RepoRefused`` when its config names a program or git fails.
    """
    git_dir = home / ".git"
    if git_dir.is_symlink() or not git_dir.is_dir():
        return None
    helpers = git_helpers()
    # The helpers find the instance root from a workspace path (``instance_root``).
    workspace = str(layout.workspace_dir)
    repo = str(home)
    refusal = helpers.check_repo(repo, workspace)
    if refusal:
        raise RepoRefused(refusal)
    specs = pathspecs(home, layout)
    if not specs:
        return None

    def git(*args: str):
        result = helpers.run_git(repo, workspace, list(args))
        if result.returncode not in (0, 1):
            raise RepoRefused(f"git {args[0]} failed: {(result.stderr or result.stdout).strip()[:500]}")
        return result

    added = git("add", "--all", "--", *specs)
    if added.returncode != 0:
        raise RepoRefused(f"git add failed: {(added.stderr or added.stdout).strip()[:500]}")
    if git("diff", "--cached", "--quiet", "--", *specs).returncode == 0:
        return None
    # Only these paths: anything else staged by hand stays staged, uncommitted.
    committed = git(*AUTHOR, "commit", "--quiet", "--no-verify", "-m", f"Notes {now:%Y-%m-%d}", "--", *specs)
    if committed.returncode != 0:
        raise RepoRefused(f"git commit failed: {(committed.stderr or committed.stdout).strip()[:500]}")
    head = git("rev-parse", "HEAD").stdout.strip()
    log.info("Committed the instance's notes as %s", head[:12])
    return head
