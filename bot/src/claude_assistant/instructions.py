"""Assemble a process's appended system prompt: the instance, a skills index, the topic chain, under caps.

In this order: the base guidance; the instance ``INSTRUCTIONS.md`` (cut at
16 KB); an index of the skills the topic may use (name, description, path;
the agent reads a skill's ``SKILL.md`` when it needs it), global ones
allowed by its ``skills`` setting plus every chain topic's
``.claude-skills``, the nearest topic winning a name; then each topic from
the top-level one down to the conversation's: its folder, its ``TOPIC.md``
(cut at 4 KB) and its ``memory/index.md`` (cut at 4 KB), all the topics
sharing 16 KB. With *keep_whole* (``meta.instruction_caps`` =
``keep-whole``) the instance file and the top-level topic's ``TOPIC.md`` go
in whole, with a warning over 16 KB, outside the shared cap.

Workspace-authored files are read with confined, checked reads (one
regular file, single link, 1 MiB, UTF-8, inside its root); only the allowed
global skill directories become extra read roots.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from .workspace_files import list_directory, read_text_file

log = logging.getLogger(__name__)

KB = 1024
# The whole prompt's hard bound: over it the start fails.
MAX_INSTRUCTION_BYTES = 1024 * KB
# Over this the instance file is cut, and a file kept whole (keep-whole) is warned about.
INSTANCE_CAP = WARN_AT = 16 * KB
TOPIC_CAP = 4 * KB
INDEX_CAP = 4 * KB
CHAIN_CAP = 16 * KB
MAX_SKILLS = 100
# A topic folder's files nothing loads: its instructions are TOPIC.md.
STRAY_FILES = ("CLAUDE.md", "AGENTS.md", "INSTRUCTIONS.md")
_FRONTMATTER = re.compile(r"^---\s*\n(.*?)\n---\s*(?:\n|$)", re.DOTALL)


@dataclass(frozen=True)
class ChainTopic:
    """One topic of a conversation's chain, below the root: its title and folder (None: the workspace itself)."""

    title: str
    folder: str | None = None
    # A top-level topic (the keep-whole choice leaves its TOPIC.md uncapped).
    top_level: bool = False
    # The machine whose tree it is in: its folder is under ``machines/<name>/topics/``, beside the workspace.
    machine: str | None = None

    def dir(self, workspace: Path) -> Path:
        """The topic's folder: in the instance's *workspace*, or in its machine's folder beside it (``Layout``)."""
        if self.folder is None:
            return workspace
        if self.machine is not None:
            return workspace.parent / "machines" / self.machine / "topics" / self.folder
        return workspace / "topics" / self.folder

    def root(self, workspace: Path) -> Path:
        """What the topic's files are read confined to: the *workspace*, or its machine's ``topics/`` folder."""
        if self.folder is not None and self.machine is not None:
            return workspace.parent / "machines" / self.machine / "topics"
        return workspace


def _exists(path: Path) -> bool:
    # lstat also detects dangling links, which must fail checked reads instead
    # of being silently treated as absent instructions.
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def skill_metadata(text: str, path: Path) -> tuple[str, str]:
    """A skill's name and description from its ``SKILL.md`` *text* at *path* (the folder's name and none by default).

    The one reading of a skill's frontmatter (``config.discover_skills`` uses it too). A malformed one (not
    YAML, not a mapping, a name that is not a nonempty string) is warned about and falls back, so a broken
    skill never fails a process start.
    """
    folder = path.parent.name
    match = _FRONTMATTER.match(text)
    if not match:
        return folder, ""
    try:
        metadata = yaml.safe_load(match.group(1))
    except yaml.YAMLError as exc:
        log.warning("Invalid skill frontmatter in %s (listed as %r): %s", path, folder, exc)
        return folder, ""
    if metadata is None:
        return folder, ""
    if not isinstance(metadata, dict):
        log.warning("Skill frontmatter in %s is not a mapping (listed as %r)", path, folder)
        return folder, ""
    name = metadata.get("name", folder)
    if not isinstance(name, str) or not name.strip():
        log.warning("Skill frontmatter name in %s is not a nonempty string (listed as %r)", path, folder)
        name = folder
    description = metadata.get("description", "")
    return name, " ".join(str(description).split()) if description is not None else ""


def cap(text: str, limit: int, what: str) -> tuple[str, bool]:
    """*text* within *limit* bytes, cut at a line boundary with a marker when it is over; whether it was."""
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text, False
    head = data[:limit].decode("utf-8", "ignore")
    # At a line boundary, unless the last one is so far back that most of the room would go unused.
    newline = head.rfind("\n")
    if newline >= len(head) // 2:
        head = head[:newline]
    marker = (
        f"\n\n[{what} is cut here: it is {len(data) / KB:.1f} KB, over its {limit // KB} KB cap. "
        "Read the whole file when you need the rest, and consolidate it to fit the cap.]"
    )
    return head.rstrip() + marker, True


def _skill_entries(root: Path, directory: Path, denied: set[str]) -> list[tuple[str, str, Path]]:
    """(name, description, SKILL.md path) of each skill in *directory*, read with checked reads under *root*."""
    if not _exists(directory):
        return []
    found = []
    for entry in list_directory(root, directory):
        if not entry.endswith("/"):
            continue
        skill_dir = directory / entry.rstrip("/")
        path = skill_dir / "SKILL.md"
        if skill_dir.name in denied or not _exists(path):
            continue
        name, description = skill_metadata(read_text_file(root, path), path)
        if name not in denied:
            found.append((name, description, path))
    return found


def load_instructions(
    workspace: Path,
    chain: list[ChainTopic],
    config_dir: Path | None,
    disallowed_skills: list[str] | None,
    *,
    base_instructions: str,
    keep_whole: bool = False,
    label: str = "",
) -> tuple[str, list[Path]]:
    """The prompt of a process (the module docstring's order), and the read-only roots of its global skills.

    *workspace* is the instance's one workspace; *chain* the conversation's
    topics from its top-level topic down. The roots are for a process on
    generated config to read (file rules), and for one on the user's own
    config to work in (``--add-dir``). A
    present file that fails its checked read fails the start; a text over
    its cap never does.
    """
    workspace = workspace.resolve(strict=True)
    config_dir = config_dir.resolve(strict=True) if config_dir is not None else None
    denied = set(disallowed_skills or [])
    parts: list[str] = [base_instructions]
    read_roots: list[Path] = []
    sizes: list[str] = []
    who = label or workspace.name

    def add(text: str, limit: int | None, what: str) -> int:
        cut = False
        if limit is not None:
            text, cut = cap(text, limit, what)
        parts.append(text)
        size = len(text.encode("utf-8"))
        sizes.append(f"{what} {size / KB:.1f} KB" + (" (cut)" if cut else ""))
        if cut:
            log.warning("%s: %s is over its %d KB cap and was cut", who, what, limit // KB)
        elif limit is None and size > WARN_AT:
            log.warning("%s: %s is %.1f KB, over %d KB: it goes in whole (keep-whole)", who, what, size / KB,
                        WARN_AT // KB)
        return size

    if config_dir is not None and _exists(config_dir / "CLAUDE.md"):
        add(read_text_file(config_dir, config_dir / "CLAUDE.md"), None if keep_whole else INSTANCE_CAP,
            "The instance's INSTRUCTIONS.md")

    # Skills: the nearest topic's first; a name already listed is shadowed.
    entries: list[str] = []
    seen: set[str] = set()
    for topic in reversed(chain):
        folder = topic.dir(workspace)
        for name, description, path in _skill_entries(topic.root(workspace), folder / ".claude-skills", denied):
            if name not in seen:
                seen.add(name)
                entries.append(f"- {name}: {description or '(no description)'} ({path})")
    if config_dir is not None:
        for name, description, path in _skill_entries(config_dir, config_dir / "skills", denied):
            if name not in seen:
                seen.add(name)
                entries.append(f"- {name}: {description or '(no description)'} ({path})")
                read_roots.append(path.parent.resolve(strict=True))
    if entries:
        listed = entries[:MAX_SKILLS]
        if len(entries) > MAX_SKILLS:
            listed.append(f"- … and {len(entries) - MAX_SKILLS} more in the topics' .claude-skills folders")
        parts.append(
            "## Skills\nRead a skill's SKILL.md, and the files it points to, before you use it:\n" + "\n".join(listed)
        )
        sizes.append(f"skills index ({len(entries)})")

    budget = CHAIN_CAP
    for depth, topic in enumerate(chain):
        folder = topic.dir(workspace)
        whole = keep_whole and depth == 0 and topic.top_level
        head = (f"## Topic: {topic.title}\n\nFolder: {folder}. Paths in this topic's files that do not start "
                "with / are relative to this folder.")
        strays = [name for name in STRAY_FILES if _exists(folder / name)]
        if strays:
            head += (f"\n[{', '.join(strays)} in this folder: not loaded. This topic's instructions are "
                     f"TOPIC.md.]")
        if _exists(folder / "TOPIC.md"):
            text = head + "\n\n" + read_text_file(topic.root(workspace), folder / "TOPIC.md")
        else:
            text = head
        if whole:
            add(text, None, f"TOPIC.md of {topic.title}")
        elif budget > 0:
            budget -= add(text, min(TOPIC_CAP + len(head.encode()) + 2, budget), f"TOPIC.md of {topic.title}")
        index = folder / "memory" / "index.md"
        if budget > 0 and _exists(index):
            text = f"## Notes index of {topic.title} ({index})\n\n" + read_text_file(topic.root(workspace), index)
            budget -= add(text, min(INDEX_CAP, budget), f"notes index of {topic.title}")
        if budget <= 0 and depth < len(chain) - 1:
            parts.append(f"[The topic chain is over its {CHAIN_CAP // KB} KB cap: the files of the topics below "
                         f"{topic.title} are left out. Read them in their folders, and consolidate.]")
            sizes.append("chain cut")
            break
    log.info("Prompt of %s: %s", who, "; ".join(sizes) or "base only")
    text = "\n\n".join(parts)
    if len(text.encode("utf-8")) > MAX_INSTRUCTION_BYTES:
        raise ValueError(f"Instructions exceed the {MAX_INSTRUCTION_BYTES}-byte limit")
    return text, read_roots


def chain_subagent_dirs(workspace: Path, chain: list[ChainTopic]) -> list[Path]:
    """Each chain topic's ``.claude-agents`` folder, the nearest first (its subagent wins a name)."""
    return [topic.dir(workspace) / ".claude-agents" for topic in reversed(chain)]


def chain_skill_dirs(workspace: Path, chain: list[ChainTopic]) -> list[Path]:
    """Each chain topic's ``.claude-skills`` folder, the nearest first."""
    return [topic.dir(workspace) / ".claude-skills" for topic in reversed(chain)]
