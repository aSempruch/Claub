"""Where an instance's files are: every path a process, a note or a tool uses comes from here.

An instance has one workspace, ``workspace/``, the working directory of
every conversation that starts nowhere else (``ProcessBuilder.start_dir``), with one flat folder per topic,
``workspace/topics/<folder>``, and ``workspace/tmp/`` for scratch. A machine's topics (``claub.yaml``
``machines``) are outside it, in ``machines/<name>/topics/<folder>`` with ``machines/<name>/tmp/``, so the
machine can be given its own folder writable and the workspace read-only, and agents the reverse. The root
is only the container of the top-level topics: it has no folder and takes no conversations.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from claude_assistant import browser
from claude_assistant.store.topics import Topics

# meta key: how the instance caps instruction files.
CAPS_KEY = "instruction_caps"
# SPLIT caps every TOPIC.md at 4 KB and the instance file at 16 KB; KEEP_WHOLE leaves a
# top-level topic's TOPIC.md and the instance file whole, with a warning.
SPLIT, KEEP_WHOLE = "split", "keep-whole"


class StartupRefused(RuntimeError):
    """The bot must not start on this instance (a clear reason for the log)."""


@dataclass(frozen=True)
class Layout:
    """The paths of one instance (*home*, ``/claub`` in the container)."""

    home: Path
    topics: Topics
    caps: str = SPLIT

    @property
    def workspace_dir(self) -> Path:
        return self.home / "workspace"

    @property
    def data_dir(self) -> Path:
        return self.home / "data"

    @property
    def attachments_dir(self) -> Path:
        """Message attachments, ``<label>/<message or upload id>/<file>`` (``attachments``)."""
        return self.home / "attachments"

    @property
    def ssh_config(self) -> Path:
        """The ``ssh -F`` file of the machines' hosts: their aliases, keys and sockets."""
        return self.home / "remote" / "ssh_config"

    @property
    def tmp_path(self) -> Path:
        """Scratch space shared by every conversation, pruned at 7 days."""
        return self.workspace_dir / "tmp"

    @property
    def machines_dir(self) -> Path:
        """Every machine's folder, ``machines/<name>/`` (its ``topics/`` and ``tmp/``)."""
        return self.home / "machines"

    def machine_dir(self, name: str) -> Path:
        return self.machines_dir / name

    def topics_dirs(self) -> list[Path]:
        """Every folder topic folders are in: the workspace's ``topics/`` and each machine's."""
        dirs = [self.workspace_dir / "topics"]
        if self.machines_dir.is_dir():
            dirs += sorted(p / "topics" for p in self.machines_dir.iterdir() if (p / "topics").is_dir())
        return dirs

    # --- Paths by topic ---

    def folder_path(self, topic_id: str) -> Path:
        """The folder of *topic_id* itself (its ``TOPIC.md``, ``memory/``); LookupError for the root."""
        topic = self.topics.get(topic_id)
        if topic is None:
            raise LookupError(f"no topic {topic_id!r}")
        if not topic.folder:
            raise LookupError(f"topic {topic.title!r} has no folder")
        return self.folder_in(topic.folder, self.topics.machine_of(topic_id))

    def folder_in(self, folder: str, machine: str | None) -> Path:
        """Where a topic folder named *folder* is: under its machine's topics, else the workspace's."""
        base = self.machine_dir(machine) if machine is not None else self.workspace_dir
        return base / "topics" / folder

    def top_path(self, topic_id: str) -> Path:
        """The folder of *topic_id*'s top-level topic (LookupError for the root, which has none)."""
        chain = self.topics.chain(topic_id)
        if len(chain) < 2:
            raise LookupError("the root has no folder")
        return self.folder_path(chain[1].id)

    def env(self, topic_id: str | None) -> dict[str, str]:
        """The path variables a process (and each stdio server) of *topic_id* gets."""
        if topic_id is None:
            return {}
        return {
            "CLAUB_WORKSPACE": str(self.workspace_dir),
            "CLAUB_TOPIC_DIR": str(self.folder_path(topic_id)),
            "CLAUB_TOP_DIR": str(self.top_path(topic_id)),
        }

    # --- The same, by a top-level topic's label ---

    def agent_dir(self, label: str) -> Path:
        """The folder of the top-level topic *label* names; KeyError for none."""
        return self.top_path(self.topics.id_of(label))

    def read_roots(self, label: str, *, remote: bool = False) -> list[Path]:
        """What a process of *label* may read outside the workspace: its attachments and (locally) the browser's output."""
        if remote:
            # Only its attachments are mounted there; the browser's output stays here.
            return [self.attachments_dir / label]
        return [self.attachments_dir / label, browser.OUTPUT_DIR]

    def agent_file_roots(self, label: str) -> list[Path]:
        """Where a ``[FILE:]`` marker may attach from: the workspace (a machine's label: its own folder too) and the
        label's read roots."""
        try:
            machine = self.topics.machine_of(self.topics.id_of(label))
        except KeyError:
            machine = None
        own = [self.machine_dir(machine)] if machine else []
        return [self.workspace_dir, *own, *self.read_roots(label)]

    @classmethod
    def of(cls, home: Path, store) -> Layout:
        """The layout of the instance at *home* with database *store* (no changes: admin and offline tools)."""
        return cls(home, store.topics, store.meta(CAPS_KEY) or SPLIT)

    @classmethod
    def open(cls, home: Path, store) -> Layout:
        """The bot's start: the same, making the root topic and the workspace of a new instance."""
        store.topics.ensure_root()
        (home / "workspace" / "topics").mkdir(parents=True, exist_ok=True)
        (home / "workspace" / "tmp").mkdir(parents=True, exist_ok=True)
        (home / "attachments").mkdir(exist_ok=True)
        return cls.of(home, store)
