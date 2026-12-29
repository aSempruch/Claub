"""Machines (``claub.yaml`` ``machines``): computers whose topic trees run their ``claude`` over SSH.

A machine is config, never made from the app: ``name: {host, title}``. Its top-level topic carries the name
(``topics.machine``); every topic below it runs on ``host`` and keeps its folder in ``machines/<name>/topics/``,
outside the agents' workspace (``Layout``), so each side can be given the other read-only. Design:
docs/superpowers/specs/2026-11-28-machines-design.md.
"""
from __future__ import annotations

import logging
import shutil
from pathlib import Path

from claude_assistant.layout import Layout
from claude_assistant.store import Store

log = logging.getLogger(__name__)


# The backends a private machine's conversations may run on: the instance's local models (``local_models``), which
# it runs with OpenCode on itself. Every other backend is a cloud model.
PRIVATE_BACKENDS = frozenset({"local"})


def is_private(machines: dict[str, dict], machine: str | None) -> bool:
    """Whether *machine* is a private one (``claub.yaml`` ``machines.<name>.private``): its conversations, notes and
    titles stay off every cloud model and third party, and other topics' agents never see them. False for an agent's
    topic and for a machine no longer configured."""
    return bool(machine and (machines.get(machine) or {}).get("private"))


def is_isolated(machines: dict[str, dict], machine: str | None) -> bool:
    """Whether *machine* is self-contained (``claub.yaml`` ``machines.<name>.isolated``): its conversations see only
    their own machine's subtree in memory search, not other machines or regular agents."""
    return bool(machine and (machines.get(machine) or {}).get("isolated"))


def private_refusal(machines: dict[str, dict], machine: str | None, backend: str, model: str | None) -> str | None:
    """Why a conversation of *machine* cannot run *model* on *backend* (None: it can)."""
    if not is_private(machines, machine) or backend in PRIVATE_BACKENDS:
        return None
    return (f"This topic is on the private machine {machine!r}, whose conversations run only on its own local "
            f"models ({', '.join(sorted(PRIVATE_BACKENDS))}), never on {backend} ({model or 'its default model'}). "
            "Pick a local model.")


def host_of(machines: dict[str, dict], machine: str | None) -> str | None:
    """The SSH host of *machine*; None for an agent's topic. ``MissingMachine`` for one no longer configured."""
    if machine is None:
        return None
    spec = machines.get(machine)
    if spec is None:
        raise MissingMachine(machine)
    return spec["host"]


def run_dir(config_dir: Path, machine: str) -> Path:
    """Where a process of *machine* keeps its private files (its prompt, its MCP configs) and Claub's skills:
    ``machines/<machine>`` beside the config snapshot (under ``CLAUB_TMPDIR``), a path that stays the same from
    run to run. The machine mounts only this folder of Claub's temporary files, at the same path, so it never
    sees the snapshot, whose private files hold every other process's secrets."""
    return config_dir.parent / "machines" / machine


def reset_run_dir(config_dir: Path, machine: str) -> Path:
    """Empty *machine*'s run folder (what an earlier run left, secrets included) and copy the snapshot's skills
    into it; return it. The folder itself stays: the machine's mount holds on to it. Call it only while no
    process of *machine* runs."""
    path = run_dir(config_dir, machine)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    for entry in path.iterdir():
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    if (config_dir / "skills").is_dir():
        shutil.copytree(config_dir / "skills", path / "skills")
    return path


class MissingMachine(RuntimeError):
    """A topic of a machine that ``claub.yaml`` no longer names: its turns fail saying so."""

    def __init__(self, machine: str) -> None:
        super().__init__(f"this topic is on the machine {machine!r}, which claub.yaml's machines no longer names")
        self.machine = machine


def ensure_machines(store: Store, layout: Layout, machines: dict[str, dict[str, str]]) -> None:
    """Give each configured machine its top-level topic and folders, and move its topics' folders out of the
    workspace (a topic that became a machine's at the schema 14 migration). Idempotent."""
    for name, spec in machines.items():
        top = store.topics.ensure_machine(name, spec["title"])
        for sub in ("topics", "tmp"):
            (layout.machine_dir(name) / sub).mkdir(parents=True, exist_ok=True)
        for topic_id in store.topics.subtree(top.id):
            topic = store.topics.get(topic_id)
            if topic is None or not topic.folder:
                continue
            old = layout.workspace_dir / "topics" / topic.folder
            new = layout.folder_path(topic_id)
            if old.is_dir() and not new.exists():
                try:
                    old.rename(new)
                except OSError:
                    # A mount inside the folder, another filesystem: the next start tries again; never a crash loop.
                    log.exception("Could not move %s to %s (machine %s); it stays until the next start", old, new, name)
                    continue
                log.info("Moved %s to %s (machine %s)", old, new, name)
            if new.is_dir():
                # Every start, so a crash between the move and this still repoints what named the old folder.
                moved = _repoint(store, topic_id, old, new)
                if moved:
                    log.info("%d session(s) under %s start fresh", moved, old)
            elif not old.exists():
                new.mkdir(parents=True, exist_ok=True)


def _repoint(store: Store, topic_id: str, old: Path, new: Path) -> int:
    """After *old* moved to *new*: sessions that ran under it forget where (Claude Code keys a session by its
    directory, so their next resume fails once and the conversation continues fresh with a recap, as after a move
    between machines), and conversations (and the topic's ``start_dir`` setting) that start under it start at the
    same place in *new*. Idempotent: nothing names *old* after the first run."""
    db = store.db
    under = (str(old), str(old) + "/%")
    with db.transaction():
        count = db.one("SELECT count(*) AS n FROM sessions WHERE cwd = ? OR cwd LIKE ?", under)["n"]
        db.execute("UPDATE sessions SET cwd = NULL WHERE cwd = ? OR cwd LIKE ?", under)
        db.execute(
            "UPDATE conversations SET start_dir = ? || substr(start_dir, ?) WHERE start_dir = ? OR start_dir LIKE ?",
            (str(new), len(str(old)) + 1, *under))
        start = store.topics.settings(topic_id).get("start_dir")
        if isinstance(start, str) and (start == str(old) or start.startswith(str(old) + "/")):
            store.topics.set_setting(topic_id, "start_dir", str(new) + start[len(str(old)):], actor="machines")
    return count
