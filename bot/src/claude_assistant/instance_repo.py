"""The nightly commit of the instance repository (``/claub/.git``): notes, instructions, skills, config.

An instance directory is a git repository by hand (its owner made it one);
Claub commits to it once a night, after the daily backup, so the agents'
notes have a history. Only what an agent reads as memory or instructions is
added, by pathspec: ``config/``, and in each topic folder ``TOPIC.md``,
``memory/``, ``.claude-skills/``, ``.claude-agents/`` and
``_original/``. Nested repositories and work files stay out, as they
are today.

Private machines (``claub.yaml`` ``machines.<name>.private: true``) are
excluded from the shared ``/claub/.git`` history so their notes never land
outside their own folder; instead each private machine gets its own isolated
repository at ``machines/<name>/.git`` committed on the same schedule.

Git runs the way the git MCP runs it (``mcps/git/helpers.py``:
``-c`` overrides, no pager, a clean environment), and a repository whose own
config names a program is refused. Nothing is pushed.
"""
from __future__ import annotations

import importlib.util
import logging
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from types import ModuleType

log = logging.getLogger(__name__)

# What is committed from each topic folder.
TOPIC_PATHS = ("TOPIC.md", "memory", ".claude-skills", ".claude-agents", "_original")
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


def _topic_specs(base: Path, topics_dirs: Iterable[Path]) -> list[str]:
    found: list[str] = []
    for topics in topics_dirs:
        if topics.is_symlink() or not topics.is_dir():
            continue
        for folder in sorted(topics.glob("*/")):
            if folder.is_symlink():
                continue
            for name in TOPIC_PATHS:
                path = folder / name
                if path.exists() and not path.is_symlink():
                    found.append(path.relative_to(base).as_posix())
    return found


def pathspecs(home: Path, layout, *, skip_machines: Iterable[str] = ()) -> list[str]:
    """The paths under *home* the shared commit adds, skipping *skip_machines*'s topic trees."""
    skip = {layout.machine_dir(name) / "topics" for name in skip_machines}
    found = ["config"] if (home / "config").is_dir() else []
    dirs = [d for d in layout.topics_dirs() if d not in skip]
    return found + _topic_specs(home, dirs)


def machine_pathspecs(machine_dir: Path) -> list[str]:
    """The paths under *machine_dir* its own isolated commit adds, relative to *machine_dir*."""
    return _topic_specs(machine_dir, (machine_dir / "topics",))


def _commit_repo(
    repo: Path, workspace: Path, specs: list[str], now: datetime, *, allowed_git_dir: str | None = None,
) -> str | None:
    if not specs:
        return None
    helpers = git_helpers()
    refusal = helpers.check_repo(str(repo), str(workspace), allowed_git_dir=allowed_git_dir)
    if refusal:
        raise RepoRefused(refusal)

    def git(*args: str):
        result = helpers.run_git(str(repo), str(workspace), list(args))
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
    log.info("Committed notes in %s as %s", repo, head[:12])
    return head


def commit_machine_notes(machine_dir: Path, workspace: Path, now: datetime) -> str | None:
    """Commit a private machine's notes into its own ``<machine_dir>/.git`` (initialising it if absent)."""
    if machine_dir.is_symlink() or not machine_dir.is_dir():
        return None
    git_dir = machine_dir / ".git"
    if git_dir.is_symlink() or (git_dir.exists() and not git_dir.is_dir()):
        raise RepoRefused(f"Refused: {git_dir} is not a real directory")
    specs = machine_pathspecs(machine_dir)
    if not specs:
        return None
    if not git_dir.exists():
        result = git_helpers().run_git(str(machine_dir), str(workspace), ["init", "-q"])
        if result.returncode != 0:
            raise RepoRefused(f"git init failed in {machine_dir}: {(result.stderr or result.stdout).strip()[:500]}")
    return _commit_repo(machine_dir, workspace, specs, now, allowed_git_dir=str(git_dir))


def commit_notes(
    home: Path, layout, now: datetime, *, private_machines: Iterable[str] = (),
) -> str | None:
    """Commit the notes and instructions of the instance at *home* (skipping *private_machines*, each of which
    commits into its own ``machines/<name>/.git``). Returns the instance commit's id, or a private commit's if only
    those changed, or None.

    None: *home* is not a repository (no real ``.git`` directory), or nothing changed.
    ``RepoRefused`` when a repository's config names a program or git fails.
    """
    git_dir = home / ".git"
    if git_dir.is_symlink() or not git_dir.is_dir():
        return None
    private = tuple(sorted(set(private_machines)))
    head = _commit_repo(home, layout.workspace_dir, pathspecs(home, layout, skip_machines=private), now)
    for name in private:
        priv_head = commit_machine_notes(layout.machine_dir(name), layout.workspace_dir, now)
        if head is None and priv_head is not None:
            head = priv_head
    return head
