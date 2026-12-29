"""Hardened git invocation for the git MCP (no MCP imports, so tests load it directly).

The MCP runs git as root in the bot container, which holds every secret, on
repositories an agent can write to (its Write tool, sandbox jobs). A
repository's own ``.git/config`` overrides /etc/gitconfig, and many of its
keys name a program git runs (core.fsmonitor, filters, textconv, aliases,
includes, ...). So every git command here:

1. runs with ``HARDENED_ARGS``: ``-c`` settings that beat any config file for
   the keys a single value can neutralise, ``--no-pager``, and a clean
   environment (``GIT_TERMINAL_PROMPT=0``, ``GIT_OPTIONAL_LOCKS=0``,
   ``GIT_CEILING_DIRECTORIES`` at the instance root's parent so discovery
   never goes above the instance root; inherited ``GIT_*`` variables are
   dropped, and the system config still applies);
2. is refused, before it runs, when the repository's local or worktree
   config holds any key in a family that names a program or redirects git
   (``dangerous_key``), since ``-c`` cannot blank arbitrary
   ``filter.<name>.*``, ``diff.<name>.textconv``, aliases or includes;
3. is refused when the repository's git dir lies outside the workspace (a
   ``.git`` file pointing elsewhere, another agent's repository), with one
   exception: the instance repository, whose git dir is exactly
   ``<instance root>/.git`` (the instance root is the workspace's parent,
   ``/claub``) and a real directory there, not a ``.git`` file or a
   symlink. An agent without a repository of its own commits its files to it
   (the analyst agent does), discovered by walking up from its workspace.
   It is acceptable because its ``.git`` is outside every agent's workspace,
   so neither the agent's file tools nor sandbox jobs can write its config;
   its local config is still checked like any other. Through it an agent can
   read other agents' committed files with ``git show``; that is how this
   layout has always behaved.

Hooks never run: core.hooksPath is forced to /dev/null, so ``.git/hooks`` is
not consulted. A ``.gitattributes`` in the worktree can name a filter or diff
driver, but with no such driver in config git runs nothing for it.
"""

from __future__ import annotations

import os
import subprocess

GIT_TIMEOUT = 30

HARDENED_CONFIG = (
    "core.fsmonitor=false",
    "core.hooksPath=/dev/null",
    "core.sshCommand=false",
    "core.pager=cat",
    "core.editor=true",
    "core.askPass=",
    "sequence.editor=true",
    "credential.helper=",
    "protocol.allow=never",
    "protocol.ext.allow=never",
    "diff.external=",
    "gpg.program=false",
    "commit.gpgSign=false",
    "tag.gpgSign=false",
)
HARDENED_ARGS: tuple[str, ...] = ("--no-pager",) + tuple(
    arg for setting in HARDENED_CONFIG for arg in ("-c", setting)
)

# Keys refused anywhere in a repository's own config. Keys arrive lowercased
# in section and name (git config --list), subsection as written.
_CORE = {"fsmonitor", "hookspath", "sshcommand", "pager", "editor", "gitproxy", "askpass", "worktree"}
_WHOLE_SECTIONS = {"credential", "filter", "alias", "include", "includeif", "pager", "protocol"}


def dangerous_key(key: str) -> bool:
    """True when *key* (``section[.subsection].name``) may make git run a program."""
    section, _, rest = key.partition(".")
    section = section.lower()
    subsection, _, name = rest.rpartition(".")
    name = name.lower()
    if section in _WHOLE_SECTIONS:
        return True
    if section == "core":
        return not subsection and name in _CORE
    if section == "diff":
        return (not subsection and name == "external") or (bool(subsection) and name in {"textconv", "command"})
    if section == "merge":
        return bool(subsection) and name == "driver"
    if section == "url":
        return subsection.lower().startswith("ext::")
    if section == "remote":
        return bool(subsection) and name in {"uploadpack", "receivepack"}
    if section == "sequence":
        return name == "editor"
    if section == "gpg":
        return name == "program"
    if section == "uploadpack":
        return name == "packobjectshook"
    return False


def instance_root(workspace: str) -> str:
    """The instance root: the parent of the instance's one ``<root>/workspace``."""
    return os.path.dirname(workspace.rstrip("/"))


def git_env(workspace: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_TERMINAL_PROMPT="0",
        GIT_OPTIONAL_LOCKS="0",
        GIT_CEILING_DIRECTORIES=os.path.dirname(instance_root(workspace)),
    )
    return env


def run_git(repo: str, workspace: str, args: list[str]) -> subprocess.CompletedProcess:
    """Run one hardened ``git -C repo <args>``; raises subprocess.TimeoutExpired."""
    return subprocess.run(
        ["git", *HARDENED_ARGS, "-C", repo, *args],
        capture_output=True, text=True, timeout=GIT_TIMEOUT, env=git_env(workspace),
        stdin=subprocess.DEVNULL,  # the MCP's stdin is the protocol stream
    )


def _inside(path: str, root: str) -> bool:
    path, root = os.path.realpath(path), os.path.realpath(root)
    return path == root or path.startswith(root.rstrip("/") + "/")


def _is_expected_dir(git_dir: str, expected: str) -> bool:
    if os.path.islink(expected) or not os.path.isdir(expected):
        return False
    return os.path.realpath(git_dir) == os.path.realpath(expected)


def _is_instance_repo(git_dir: str, workspace: str) -> bool:
    """True when *git_dir* is the instance repository's own ``.git`` directory."""
    return _is_expected_dir(git_dir, os.path.join(instance_root(workspace), ".git"))


def check_repo(repo: str, workspace: str, *, allowed_git_dir: str | None = None) -> str | None:
    """Why git must not run in *repo*, or None when it may.

    Outside a repository (``init``) there is nothing to check. When
    *allowed_git_dir* is given (used only by ``instance_repo`` for a private
    machine's own ``.git``), *git_dir* must be that real directory.
    """
    # Without includes: an include.path is itself refused, and nothing it
    # names is read.
    listed = run_git(repo, workspace, ["config", "--list", "--no-includes", "--show-scope", "-z"])
    if listed.returncode != 0:
        return f"Refused: could not read the repository's config: {listed.stderr.strip()}"
    tokens = listed.stdout.split("\0")
    for scope, entry in zip(tokens[::2], tokens[1::2]):
        if scope not in ("local", "worktree"):
            continue
        key = entry.split("\n", 1)[0]
        if dangerous_key(key):
            return (
                f"Refused: the repository's config sets {key}, which can make git run a "
                f"program (ask the operator to remove it from the repository's .git/config)"
            )
    found = run_git(repo, workspace, ["rev-parse", "--absolute-git-dir"])
    if found.returncode != 0:
        if "not a git repository" in found.stderr:
            return None
        return f"Refused: could not inspect the repository: {found.stderr.strip()}"
    git_dir = found.stdout.strip()
    if allowed_git_dir is not None:
        if not _is_expected_dir(git_dir, allowed_git_dir):
            return f"Refused: the repository's git dir {git_dir} does not match {allowed_git_dir}"
        return None
    if not _inside(git_dir, workspace) and not _is_instance_repo(git_dir, workspace):
        return f"Refused: the repository's git dir {git_dir} is outside the workspace"
    return None
