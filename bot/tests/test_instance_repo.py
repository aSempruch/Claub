"""The nightly commit of the instance repository, and the pruning of workspace/tmp (step 3b task 8)."""
from __future__ import annotations

import os
import subprocess
import time
from datetime import datetime
from pathlib import Path

import pytest

from claude_assistant.attachments import prune_tmp
from claude_assistant.instance_repo import RepoRefused, commit_notes
from claude_assistant.store import Store
from tests.fakes import make_topics

NOW = datetime(2026, 11, 15, 3, 0).astimezone()


def _w(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _files(home: Path) -> list[str]:
    return subprocess.run(["git", "-C", str(home), "ls-files"], capture_output=True, text=True,
                          check=True).stdout.split()


@pytest.fixture
def home_and_layout(tmp_path):
    home = tmp_path / "claub"
    store = Store.open(home / "data" / "claub.sqlite3")
    layout = make_topics(store, home, ("research",))
    subprocess.run(["git", "init", "-q", str(home)], check=True)
    top = home / "workspace" / "topics" / "research-000000"
    _w(home / "config" / "claub.yaml", "version: 1\n")
    _w(top / "TOPIC.md", "rules\n")
    _w(top / "memory" / "index.md", "# Index\n")
    _w(top / ".claude-skills" / "s" / "SKILL.md", "skill\n")
    _w(top / ".claude-agents" / "a.md", "agent\n")
    _w(top / "_original" / "CLAUDE.md", "old\n")
    _w(top / "work.py", "print(1)\n")
    _w(top / "resume" / "resume.tex", "tex\n")
    subprocess.run(["git", "init", "-q", str(top / "resume")], check=True)
    _w(home / "workspace" / "tmp" / "scratch", "x\n")
    _w(home / "data" / "x.txt", "data\n")
    yield home, layout
    store.close()


def test_the_commit_holds_only_notes_instructions_skills_and_config(home_and_layout):
    home, layout = home_and_layout
    head = commit_notes(home, layout, NOW)
    assert head and len(head) == 40
    top = "workspace/topics/research-000000"
    assert sorted(_files(home)) == sorted([
        "config/claub.yaml", f"{top}/TOPIC.md", f"{top}/memory/index.md",
        f"{top}/.claude-skills/s/SKILL.md", f"{top}/.claude-agents/a.md", f"{top}/_original/CLAUDE.md"])
    message = subprocess.run(["git", "-C", str(home), "log", "-1", "--format=%s %an"], capture_output=True,
                             text=True).stdout.strip()
    assert message == "Notes 2026-11-15 Claub"


def test_nothing_to_commit_is_not_a_failure(home_and_layout, tmp_path):
    home, layout = home_and_layout
    assert commit_notes(home, layout, NOW)
    assert commit_notes(home, layout, NOW) is None
    assert commit_notes(tmp_path / "not-a-repo", layout, NOW) is None


def test_a_repository_with_a_program_in_its_config_is_refused_and_reported(home_and_layout):
    import asyncio

    from claude_assistant.config import AssistantConfig
    from claude_assistant.daily_backup import DailyBackup
    from claude_assistant.health import Health

    home, layout = home_and_layout
    subprocess.run(["git", "-C", str(home), "config", "core.fsmonitor", "/bin/evil"], check=True)
    with pytest.raises(RepoRefused, match="core.fsmonitor"):
        commit_notes(home, layout, NOW)
    backup = DailyBackup(layout=layout, config=AssistantConfig(nightly_commit=True), health=Health(), backup_dir=None)
    asyncio.run(backup.commit_instance())
    assert backup.health.snapshot()["repo_commit"]["ok"] is False
    assert _files(home) == []


def test_an_instance_that_has_not_opted_in_sees_no_commit_no_refusal_and_no_notice(home_and_layout, tmp_path):
    """Review 1: the nightly commit is opt-in (claub.yaml nightly_commit: true), off by default."""
    import asyncio

    from claude_assistant.claub_config import compile_config
    from claude_assistant.config import AssistantConfig, load_config
    from claude_assistant.daily_backup import DailyBackup
    from claude_assistant.health import Health

    home, layout = home_and_layout
    assert AssistantConfig().nightly_commit is False
    subprocess.run(["git", "-C", str(home), "config", "core.fsmonitor", "/bin/evil"], check=True)
    backup = DailyBackup(layout=layout, config=AssistantConfig(), health=Health(), backup_dir=None)
    asyncio.run(backup.commit_instance())
    assert "repo_commit" not in backup.health.snapshot()
    subprocess.run(["git", "-C", str(home), "config", "--unset", "core.fsmonitor"], check=True)
    asyncio.run(backup.commit_instance())
    assert _files(home) == []
    source = tmp_path / "cfg"
    _w(source / "claub.yaml", "version: 1\nnightly_commit: true\n")
    assert load_config(compile_config(source, tmp_path / "out")).nightly_commit is True
    _w(source / "base.yaml", "nightly_commit: true\n")
    _w(source / "claub.yaml", "version: 1\nbase: base.yaml\n")
    with pytest.raises(ValueError):
        compile_config(source, tmp_path / "out2")


def test_tmp_entries_older_than_seven_days_go(tmp_path):
    tmp = tmp_path / "tmp"
    _w(tmp / "old.txt", "x")
    _w(tmp / "olddir" / "f", "x")
    _w(tmp / "busy" / "old", "x")
    _w(tmp / "busy" / "new", "x")
    _w(tmp / "new.txt", "x")
    week = time.time() - 8 * 86400
    for path in (tmp / "old.txt", tmp / "olddir" / "f", tmp / "olddir", tmp / "busy" / "old", tmp / "busy"):
        os.utime(path, (week, week))
    assert prune_tmp(tmp) == 2
    assert sorted(p.name for p in tmp.iterdir()) == ["busy", "new.txt"]


def test_private_machine_commits_to_its_own_repo_and_stays_out_of_shared_repo(home_and_layout):
    import asyncio

    from claude_assistant.config import AssistantConfig
    from claude_assistant.daily_backup import DailyBackup
    from claude_assistant.health import Health

    home, layout = home_and_layout
    pub = home / "machines" / "public" / "topics" / "public-111111"
    priv = home / "machines" / "vault" / "topics" / "vault-222222"
    _w(pub / "memory" / "note.md", "public note\n")
    _w(priv / "TOPIC.md", "private rules\n")
    _w(priv / "memory" / "secret.md", "top secret\n")
    _w(priv / "scratch.txt", "not committed\n")

    cfg = AssistantConfig(
        nightly_commit=True,
        machines={
            "public": {"host": "public", "title": "Public"},
            "vault": {"host": "vault", "title": "Vault", "private": True},
        },
    )
    backup = DailyBackup(layout=layout, config=cfg, health=Health(), backup_dir=None)
    asyncio.run(backup.commit_instance())
    assert backup.health.snapshot()["repo_commit"]["ok"] is True

    shared_files = _files(home)
    assert "machines/public/topics/public-111111/memory/note.md" in shared_files
    assert not any("vault" in f for f in shared_files)

    vault_dir = home / "machines" / "vault"
    assert (vault_dir / ".git").is_dir()
    assert sorted(_files(vault_dir)) == [
        "topics/vault-222222/TOPIC.md",
        "topics/vault-222222/memory/secret.md",
    ]
    # Updating only the private machine makes a new commit there without touching the shared repo.
    before_shared = subprocess.run(["git", "-C", str(home), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    before_vault = subprocess.run(["git", "-C", str(vault_dir), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    _w(priv / "memory" / "secret.md", "updated secret\n")
    head = commit_notes(home, layout, NOW, private_machines=("vault",))
    after_shared = subprocess.run(["git", "-C", str(home), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    after_vault = subprocess.run(["git", "-C", str(vault_dir), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    assert after_shared == before_shared
    assert after_vault != before_vault
    assert head == after_vault


def test_private_machine_repo_with_dangerous_config_or_symlink_git_is_refused(home_and_layout):
    home, layout = home_and_layout
    vault_dir = home / "machines" / "vault"
    _w(vault_dir / "topics" / "vault-222222" / "memory" / "a.md", "x\n")
    assert commit_notes(home, layout, NOW, private_machines=("vault",))
    subprocess.run(["git", "-C", str(vault_dir), "config", "core.fsmonitor", "/bin/evil"], check=True)
    with pytest.raises(RepoRefused, match="core.fsmonitor"):
        commit_notes(home, layout, NOW, private_machines=("vault",))

    bad_dir = home / "machines" / "sym"
    _w(bad_dir / "topics" / "sym-333333" / "memory" / "a.md", "x\n")
    (bad_dir / ".git").symlink_to(home / ".git")
    with pytest.raises(RepoRefused, match="not a real directory"):
        commit_notes(home, layout, NOW, private_machines=("sym",))
