from __future__ import annotations

import logging
from pathlib import Path

import pytest

from claude_assistant.file_sender import extract_files


@pytest.fixture
def roots(tmp_path: Path) -> list[Path]:
    """Stand-ins for main's workspace, its attachments folder and /tmp/playwright."""
    made = [tmp_path / "workspace", tmp_path / "attachments" / "main", tmp_path / "playwright"]
    for root in made:
        root.mkdir(parents=True)
    return made


def _file(path: Path, data: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_no_markers(roots):
    text, files = extract_files("Hello world", roots)
    assert text == "Hello world"
    assert files == []


def test_single_file_marker(roots):
    f = _file(roots[0] / "test.txt")
    text, files = extract_files(f"Here is the file [FILE:{f}] enjoy!", roots)
    assert f"[FILE:{f}]" not in text
    assert "Here is the file" in text
    assert "enjoy!" in text
    assert files == [f]


def test_multiple_file_markers(roots):
    f1 = _file(roots[0] / "a.txt")
    f2 = _file(roots[0] / "sub" / "b.png", b"\x89PNG")
    text, files = extract_files(f"Files: [FILE:{f1}] and [FILE:{f2}]", roots)
    assert files == [f1, f2]


def test_files_only_no_text(roots):
    f = _file(roots[0] / "img.png", b"\x89PNG")
    text, files = extract_files(f"[FILE:{f}]", roots)
    assert text == ""
    assert len(files) == 1


def test_each_root_is_allowed(roots):
    paths = [_file(root / "out.txt") for root in roots]
    _, files = extract_files(" ".join(f"[FILE:{p}]" for p in paths), roots)
    assert files == paths


def test_missing_file(roots, caplog):
    with caplog.at_level(logging.WARNING):
        text, files = extract_files(f"Here [FILE:{roots[0]}/nope.txt]", roots)
    assert files == []
    assert text == "Here"
    assert "nope.txt" in caplog.text


@pytest.mark.parametrize("path", [
    "/etc/hostname",
    "/root/.claude/.credentials.json",
    "/claub/config/claub.yaml",
])
def test_paths_outside_the_roots_are_refused(roots, path, caplog):
    """Refused like a missing file: the marker goes, nothing is attached."""
    with caplog.at_level(logging.WARNING):
        text, files = extract_files(f"Here [FILE:{path}] it is", roots)
    assert files == []
    assert text == "Here  it is"
    assert path in caplog.text


def test_dot_dot_escape_is_refused(roots, tmp_path, caplog):
    secret = _file(tmp_path / "secret.txt")
    escape = f"{roots[0]}/../secret.txt"
    assert Path(escape).resolve() == secret
    with caplog.at_level(logging.WARNING):
        text, files = extract_files(f"[FILE:{escape}]", roots)
    assert files == [] and text == ""
    assert escape in caplog.text


def test_symlink_out_of_the_workspace_is_refused(roots, tmp_path):
    outside = _file(tmp_path / "outside.txt")
    (roots[0] / "link.txt").symlink_to(outside)
    (roots[0] / "dirlink").symlink_to(tmp_path, target_is_directory=True)
    _, files = extract_files(f"[FILE:{roots[0]}/link.txt] [FILE:{roots[0]}/dirlink/outside.txt]", roots)
    assert files == []


def test_symlink_to_a_system_file_is_refused(roots):
    (roots[0] / "hostname").symlink_to("/etc/hosts")
    _, files = extract_files(f"[FILE:{roots[0]}/hostname]", roots)
    assert files == []


def test_symlink_within_the_workspace_is_allowed(roots):
    """The resolved file is attached, so swapping the link after the check
    cannot redirect the send."""
    real = _file(roots[0] / "reports" / "r.pdf")
    (roots[0] / "latest.pdf").symlink_to(real)
    _, files = extract_files(f"[FILE:{roots[0]}/latest.pdf]", roots)
    assert files == [real]


def test_another_agents_workspace_is_refused(roots):
    theirs = _file(roots[0].parent / "coach" / "notes.md")
    _, files = extract_files(f"[FILE:{theirs}]", roots)
    assert files == []


def test_a_root_name_prefix_is_not_the_root(roots):
    """/claub/workspace-old is not inside /claub/workspace."""
    sibling = _file(roots[0].parent / "workspace-old" / "a.txt")
    _, files = extract_files(f"[FILE:{sibling}]", roots)
    assert files == []


@pytest.mark.parametrize("protected", [".git", ".claude", "skills", "subagents", "topics/a/skills", "topics/a/subagents"])
def test_protected_directories_are_refused(roots, protected):
    inside = _file(roots[0] / protected / "deep" / "settings.json")
    _, files = extract_files(f"[FILE:{inside}]", roots)
    assert files == []


def test_nested_skills_directory_in_a_project_is_allowed(roots):
    nested = _file(roots[0] / "topics" / "dev" / "project" / "skills" / "chart.png")
    _, files = extract_files(f"[FILE:{nested}]", roots)
    assert files == [nested.resolve()]


def test_symlink_into_a_protected_directory_is_refused(roots):
    config = _file(roots[0] / ".git" / "config")
    (roots[0] / "gitconfig").symlink_to(config)
    _, files = extract_files(f"[FILE:{roots[0]}/gitconfig]", roots)
    assert files == []


def test_relative_paths_are_refused(roots, monkeypatch):
    """A relative path would resolve against the bot's cwd, not the agent's."""
    _file(roots[0] / "a.txt")
    monkeypatch.chdir(roots[0].parent)
    _, files = extract_files("[FILE:main/a.txt]", roots)
    assert files == []
