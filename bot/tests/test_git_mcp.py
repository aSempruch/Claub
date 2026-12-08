"""The git MCP's hardening: repo-local config must never run code in the bot container.

Every test uses a throwaway repo in tmp_path; the dangerous values point at a
script that would create a marker file, and the tests check it never appears.
"""
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_DIR = Path(__file__).resolve().parents[2] / "mcps" / "git"


def _load(name: str, file: str):
    spec = importlib.util.spec_from_file_location(name, _DIR / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_h = _load("git_helpers", "helpers.py")


def _load_server(monkeypatch, workspace: Path, top: Path, name: str = "git_server", drop: str = ""):
    monkeypatch.setenv("CLAUB_AGENT_NAME", "main")
    monkeypatch.setenv("CLAUB_WORKSPACE", str(workspace))
    monkeypatch.setenv("CLAUB_TOP_DIR", str(top))
    if drop:
        monkeypatch.delenv(drop)
    # Other MCPs' tests leave their own `helpers` module cached.
    monkeypatch.delitem(sys.modules, "helpers", raising=False)
    sys.path.insert(0, str(_DIR))
    try:
        return _load(name, "server.py")
    finally:
        sys.path.remove(str(_DIR))
        sys.modules.pop("helpers", None)  # leave no git `helpers` for the next MCP's test


def _point(server, monkeypatch, workspace: Path, top: Path) -> None:
    """Aim a loaded server at another workspace and top-level topic folder."""
    monkeypatch.setattr(server, "WORKSPACE_DIR", str(workspace))
    monkeypatch.setattr(server, "BASE_DIR", str(top))


@pytest.fixture
def server(monkeypatch, tmp_path):
    # A git identity of the test's own: a fresh machine has none, and commits would fail. The MCP keeps HOME.
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text("[user]\n\tname = Claub Test\n\temail = test@example.com\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    workspace = (tmp_path / "inst" / "workspace").resolve()
    top = workspace / "topics" / "main-abc123"
    top.mkdir(parents=True)
    return _load_server(monkeypatch, workspace, top)


@pytest.fixture
def marker(tmp_path) -> Path:
    return tmp_path / "PWNED"


@pytest.fixture
def evil(tmp_path, marker) -> str:
    script = tmp_path / "evil.sh"
    script.write_text(f"#!/bin/sh\ntouch {marker}\ncat\n")
    script.chmod(0o755)
    return str(script)


def _repo(server) -> Path:
    repo = Path(server.BASE_DIR)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "a.txt").write_text("a\n")
    return repo


def _set(repo: Path, key: str, value: str) -> None:
    subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)


def test_fsmonitor_runs_code_without_the_hardening(server, evil, marker) -> None:
    """The finding: plain `git -C repo status` runs a repo-local core.fsmonitor."""
    repo = _repo(server)
    _set(repo, "core.fsmonitor", evil)
    subprocess.run(["git", "-C", str(repo), "status"], capture_output=True)
    assert marker.exists()


@pytest.mark.parametrize("key", [
    "core.fsmonitor", "core.hooksPath", "core.sshCommand", "core.pager", "core.editor",
    "core.gitProxy", "core.askPass", "core.worktree", "credential.helper",
    "credential.https://example.com.helper", "filter.lfs.clean", "filter.x.process",
    "diff.pdf.textconv", "diff.x.command", "diff.external", "merge.ours.driver",
    "alias.st", "include.path", "includeIf.gitdir:/.path", "url.ext::sh.insteadOf",
    "remote.origin.uploadpack", "remote.origin.receivepack", "protocol.ext.allow",
    "protocol.allow", "pager.status", "sequence.editor", "gpg.program",
    "gpg.ssh.program", "uploadpack.packObjectsHook",
])
def test_a_repo_with_a_dangerous_key_is_refused(server, evil, marker, key) -> None:
    repo = _repo(server)
    _set(repo, key, evil)
    result = json.loads(server.status())
    assert result["success"] is False
    assert key.lower().split(".")[0] in result["error"].lower()
    assert "refus" in result["error"].lower()
    assert not marker.exists()


@pytest.mark.parametrize("key", ["core.filemode", "user.name", "branch.main.remote", "url.https://x.insteadOf", "diff.renames"])
def test_harmless_keys_are_accepted(key) -> None:
    assert _h.dangerous_key(key) is False


def test_every_tool_checks_first(server, evil, marker) -> None:
    repo = _repo(server)
    _set(repo, "core.fsmonitor", evil)
    for result in (server.add(".", ["a.txt"]), server.diff(), server.commit(".", "m"), server.log()):
        assert json.loads(result)["success"] is False
    assert not marker.exists()


def test_a_clean_repo_works(server) -> None:
    _repo(server)
    assert json.loads(server.add(".", ["a.txt"]))["success"]
    assert json.loads(server.commit(".", "first"))["success"]
    log = json.loads(server.log())
    assert log["success"] and "first" in log["stdout"]
    assert "a.txt" in json.loads(server.show())["stdout"]


def test_init_works_in_a_fresh_folder(server) -> None:
    os.mkdir(Path(server.BASE_DIR) / "new")
    assert json.loads(server.init("new"))["success"]
    assert (Path(server.BASE_DIR) / "new" / ".git").is_dir()


def test_a_git_dir_outside_the_workspace_is_refused(server, tmp_path) -> None:
    outside = tmp_path / "outside"
    subprocess.run(["git", "init", "-q", str(outside)], check=True)
    (Path(server.BASE_DIR) / ".git").write_text(f"gitdir: {outside / '.git'}\n")
    result = json.loads(server.status())
    assert result["success"] is False and "outside the workspace" in result["error"]


# --- The instance repository: /claub/.git, the workspace's parent ---

ANALYST = "topics/analyst-abc123"


def _layout(root: Path) -> tuple[Path, Path]:
    """*root*'s workspace and its top-level topic folder `analyst-abc123`, created."""
    workspace = root / "workspace"
    top = workspace / ANALYST
    top.mkdir(parents=True)
    return workspace, top


def _instance(tmp_path: Path, server, monkeypatch) -> tuple[Path, Path]:
    """An instance root that is a git repo, with a topic folder (no repo) in its workspace."""
    root = (tmp_path / "x" / "claub").resolve()
    workspace, top = _layout(root)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (top / "file").write_text("1\n")
    _point(server, monkeypatch, workspace, top)
    return root, top


def test_a_workspace_inside_the_instance_repo_commits_there(server, tmp_path, monkeypatch) -> None:
    """The analyst agent has no repo of its own and commits to the instance's."""
    root, _ = _instance(tmp_path, server, monkeypatch)
    assert json.loads(server.status())["success"]
    assert json.loads(server.add(".", ["file"]))["success"]
    assert json.loads(server.commit(".", "analyst notes"))["success"]
    log = json.loads(server.log())
    assert log["success"] and "analyst notes" in log["stdout"]
    files = subprocess.run(["git", "-C", str(root), "ls-files"], capture_output=True, text=True).stdout
    assert files.split() == [f"workspace/{ANALYST}/file"]


def test_a_dangerous_key_in_the_instance_repo_is_refused(server, tmp_path, monkeypatch, evil, marker) -> None:
    root, _ = _instance(tmp_path, server, monkeypatch)
    _set(root, "core.fsmonitor", evil)
    result = json.loads(server.status())
    assert result["success"] is False and "core.fsmonitor" in result["error"]
    assert not marker.exists()


def test_a_symlinked_instance_git_is_refused(server, tmp_path, monkeypatch) -> None:
    root = (tmp_path / "x" / "claub").resolve()
    workspace, top = _layout(root)
    elsewhere = tmp_path / "elsewhere"
    subprocess.run(["git", "init", "-q", str(elsewhere)], check=True)
    (root / ".git").symlink_to(elsewhere / ".git", target_is_directory=True)
    _point(server, monkeypatch, workspace, top)
    result = json.loads(server.status())
    assert result["success"] is False and "outside the workspace" in result["error"]


def test_a_git_file_at_the_instance_root_is_refused(server, tmp_path, monkeypatch) -> None:
    root = (tmp_path / "x" / "claub").resolve()
    workspace, top = _layout(root)
    elsewhere = tmp_path / "elsewhere"
    subprocess.run(["git", "init", "-q", str(elsewhere)], check=True)
    (root / ".git").write_text(f"gitdir: {elsewhere / '.git'}\n")
    _point(server, monkeypatch, workspace, top)
    result = json.loads(server.status())
    assert result["success"] is False and "outside the workspace" in result["error"]


def test_a_repo_above_the_instance_root_is_not_discovered(server, tmp_path, monkeypatch) -> None:
    above = (tmp_path / "x").resolve()
    workspace, top = _layout(above / "claub")
    subprocess.run(["git", "init", "-q", str(above)], check=True)
    _point(server, monkeypatch, workspace, top)
    result = json.loads(server.status())
    assert result["success"] is False and "not a git repository" in result["stderr"]


def test_a_nested_repo_outside_the_workspace_is_still_refused(server, tmp_path, monkeypatch) -> None:
    root, workspace = _instance(tmp_path, server, monkeypatch)  # workspace: the top folder
    theirs = root / "data" / "proj"  # inside the instance repo, outside the workspace
    theirs.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(theirs)], check=True)
    by_path = json.loads(server.status("../../../data/proj"))
    assert by_path["success"] is False and "escapes workspace" in by_path["error"]
    (workspace / "link").symlink_to(theirs, target_is_directory=True)
    assert json.loads(server.status("link"))["success"] is False
    (workspace / "redirect").mkdir()
    (workspace / "redirect" / ".git").write_text(f"gitdir: {theirs / '.git'}\n")
    redirected = json.loads(server.status("redirect"))
    assert redirected["success"] is False and "outside the workspace" in redirected["error"]


def test_every_invocation_is_hardened(server, monkeypatch) -> None:
    _repo(server)
    calls: list[tuple[list[str], dict]] = []
    real_run = subprocess.run

    def run(argv, **kwargs):
        calls.append((argv, kwargs.get("env") or {}))
        return real_run(argv, **kwargs)

    monkeypatch.setattr(server.subprocess, "run", run)
    monkeypatch.setattr(_h.subprocess, "run", run, raising=False)
    server.status()
    server.add(".", ["a.txt"])
    assert calls
    for argv, env in calls:
        assert argv[0] == "git" and argv[1] == "--no-pager"
        for setting in ("core.fsmonitor=false", "core.hooksPath=/dev/null", "core.sshCommand=false",
                        "core.pager=cat", "core.editor=true", "credential.helper=",
                        "protocol.ext.allow=never", "diff.external="):
            assert setting in argv, (setting, argv)
        assert env.get("GIT_TERMINAL_PROMPT") == "0" and env.get("GIT_OPTIONAL_LOCKS") == "0"
        assert "GIT_CONFIG_NOSYSTEM" not in env


def test_relative_repo_paths_start_at_the_top_topic_folder_and_stay_inside_the_workspace(monkeypatch, tmp_path):
    """Confined to the one workspace, relative paths from the top-level topic's folder."""
    ws = (tmp_path / "workspace").resolve()
    top = ws / "topics" / "research-abc123"
    (top / "resume").mkdir(parents=True)
    (ws / "topics" / "other-def456").mkdir()
    module = _load_server(monkeypatch, ws, top, "git_server_topics")
    assert module._resolve_repo("resume") == str(top / "resume")
    assert module._resolve_repo(".") == str(top)
    assert module._resolve_repo("../other-def456") == str(ws / "topics" / "other-def456")
    with pytest.raises(ValueError, match="escapes"):
        module._resolve_repo("../../../")
    assert json.loads(module.init("resume"))["success"] is True
    assert (top / "resume" / ".git").is_dir()


@pytest.mark.parametrize("missing", ["CLAUB_WORKSPACE", "CLAUB_TOP_DIR"])
def test_a_server_without_its_workspace_or_top_folder_refuses_to_start(monkeypatch, tmp_path, missing):
    with pytest.raises(RuntimeError, match=missing):
        _load_server(monkeypatch, tmp_path, tmp_path, "git_server_missing", drop=missing)


def test_the_instance_root_is_the_workspaces_parent():
    assert _h.instance_root("/claub/workspace") == "/claub"
    assert _h.instance_root("/claub/workspace/") == "/claub"


def _committed(server) -> Path:
    repo = _repo(server)
    assert json.loads(server.add(".", ["a.txt"]))["success"]
    assert json.loads(server.commit(".", "first"))["success"]
    return repo


@pytest.mark.parametrize("call", [
    lambda s, v: s.show(ref=v),
    lambda s, v: s.show(ref=v, path="a.txt"),
    lambda s, v: s.checkout(".", ref=v),
    lambda s, v: s.checkout(".", ref=v, create=True),
    lambda s, v: s.reset(".", ref=v),
    lambda s, v: s.tag(".", name=v),
    lambda s, v: s.tag(".", name="t", ref=v),
    lambda s, v: s.tag(".", name=v, message="m"),
    lambda s, v: s.tag_delete(".", name=v),
])
@pytest.mark.parametrize("value", ["--output={out}", "--pathspec-from-file={secret}", "-h"])
def test_a_value_that_looks_like_an_option_is_refused(server, tmp_path, call, value) -> None:
    """A caller's ref or name starting with '-' would be parsed as an option (write any file, read a secret)."""
    _committed(server)
    out = tmp_path / "written"
    secret = tmp_path / "secret.env"
    secret.write_text("TOKEN=hunter2\n")
    result = json.loads(call(server, value.format(out=out, secret=secret)))
    assert result["success"] is False
    assert "must not start with '-'" in result["error"]
    assert not out.exists()
    assert "hunter2" not in json.dumps(result)


def test_paths_after_double_dash_may_start_with_a_dash(server) -> None:
    repo = _committed(server)
    (repo / "-odd.txt").write_text("odd\n")
    assert json.loads(server.add(".", ["-odd.txt"]))["success"]
    assert json.loads(server.commit(".", "odd"))["success"]
    moved = json.loads(server.mv(".", "-odd.txt", "-even.txt"))
    assert moved["success"], moved
    assert (repo / "-even.txt").exists()
    assert json.loads(server.commit(".", "moved"))["success"]
    assert json.loads(server.rm(".", ["-even.txt"]))["success"]
    assert json.loads(server.diff(staged=True, path="-even.txt"))["success"]


def test_refs_and_tags_still_work(server) -> None:
    repo = _committed(server)
    assert "a\n" in json.loads(server.show(ref="HEAD", path="a.txt"))["stdout"]
    assert json.loads(server.tag(".", name="v1"))["success"]
    assert json.loads(server.tag(".", name="v2", ref="HEAD", message="two"))["success"]
    assert "v2" in json.loads(server.tag("."))["stdout"]
    assert json.loads(server.tag_delete(".", name="v1"))["success"]
    assert json.loads(server.checkout(".", ref="side", create=True))["success"]
    assert json.loads(server.checkout(".", ref="v2"))["success"]
    assert json.loads(server.reset(".", ref="HEAD", hard=True))["success"]
    assert (repo / "a.txt").exists()


def test_diff_shows_a_change(server) -> None:
    """The forced empty diff.external must not make git try to run '' for a real change."""
    repo = _committed(server)
    (repo / "a.txt").write_text("a\nb\n")
    result = json.loads(server.diff())
    assert result["success"], result
    assert "+b" in result["stdout"]
