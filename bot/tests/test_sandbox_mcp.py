"""Unit tests for the sandbox MCP pure helpers (no bridge/Docker required)."""
import importlib.util
import os

import pytest

_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "mcps", "sandbox")
_spec = importlib.util.spec_from_file_location(
    "sandbox_helpers", os.path.join(_DIR, "helpers.py")
)
_h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_h)


# --- validate_packages ---

def test_validate_packages_accepts_plain_and_pinned():
    assert _h.validate_packages(["rich", "numpy==2.0.0"]) == ["rich", "numpy==2.0.0"]


def test_validate_packages_rejects_flag_injection():
    with pytest.raises(ValueError):
        _h.validate_packages(["--index-url=http://evil"])


@pytest.mark.parametrize("bad", ["-e", "--pre", ".", "-", "foo."])
def test_validate_packages_rejects_option_flags_and_local_build(bad):
    with pytest.raises(ValueError):
        _h.validate_packages([bad])


def test_validate_packages_rejects_space_smuggling():
    with pytest.raises(ValueError):
        _h.validate_packages(["rich --upgrade"])


def test_validate_packages_rejects_empty_list():
    with pytest.raises(ValueError):
        _h.validate_packages([])


def test_mcp_does_not_build_install_commands():
    # The MCP forwards NAMES to /install; the bridge builds the argv. If this
    # ever gains a build_install_command, the trust boundary has drifted.
    assert not hasattr(_h, "build_install_command")


# --- truncate_middle / format_result ---

def test_truncate_middle_under_limit_unchanged():
    assert _h.truncate_middle("hello", 4000) == "hello"


def test_truncate_middle_keeps_start_and_end():
    text = "START" + "x" * 50000 + "END"
    out = _h.truncate_middle(text, 1000)
    assert out.startswith("START") and out.endswith("END")
    assert len(out) <= 1000 + 80
    assert "truncated" in out


def test_format_result_success_is_plain_output():
    assert _h.format_result({"exit_code": 0, "stdout": "hi\n", "stderr": ""}) == "hi"


def test_format_result_combines_streams_and_reports_failure():
    out = _h.format_result({"exit_code": 2, "stdout": "partial\n", "stderr": "boom\n"})
    assert out == "partial\nboom\nExit code 2"


def test_format_result_empty_success():
    assert _h.format_result({"exit_code": 0, "stdout": "", "stderr": ""}) == "(no output)"


def test_format_result_timeout_and_cap():
    out = _h.format_result({"exit_code": 137, "stdout": "x", "stderr": "",
                            "stdout_truncated": True, "timed_out": True,
                            "duration_s": 5.0})
    assert "cut off" in out and "Timed out after 5.0s" in out
    assert "Exit code" not in out


def test_format_result_appends_notes():
    out = _h.format_result({"exit_code": 0, "stdout": "", "stderr": ""}, ["note"])
    assert out == "(no output)\nnote"


# --- paths ---

WS = "/claub/workspace"


@pytest.mark.parametrize("cwd,expected", [
    ("proj", "proj"), ("./proj/../proj/src", "proj/src"), (".", ""),
    (WS, ""), (WS + "/proj", "proj"),
])
def test_resolve_cwd_inside_workspace(cwd, expected):
    assert _h.resolve_cwd(cwd, WS) == expected


@pytest.mark.parametrize("cwd", ["..", "../other", "/tmp", "/claub/workspacex"])
def test_resolve_cwd_rejects_outside(cwd):
    with pytest.raises(ValueError):
        _h.resolve_cwd(cwd, WS)


def test_relative_dir_outside_is_none():
    assert _h.relative_dir("/tmp", WS) is None
    assert _h.relative_dir(WS + "/a/b", WS) == "a/b"


# --- env / path_prepend ---

def test_validate_env_accepts_plain_vars():
    assert _h.validate_env({"PYTHONPATH": "src"}) == {"PYTHONPATH": "src"}


@pytest.mark.parametrize("env", [{"PATH": "/x"}, {"HOME": "/x"}, {"1BAD": "x"},
                                 {"A-B": "x"}, {"A": "x\0y"}])
def test_validate_env_rejects(env):
    with pytest.raises(ValueError):
        _h.validate_env(env)


def test_validate_env_points_path_to_path_prepend():
    with pytest.raises(ValueError, match="path_prepend"):
        _h.validate_env({"PATH": "/x"})


@pytest.mark.parametrize("entry", ["", "a:b", "a\nb"])
def test_validate_path_prepend_rejects(entry):
    with pytest.raises(ValueError):
        _h.validate_path_prepend([entry])


# --- server-level tests (bridge mocked; no Docker, no live bridge) ---

import json
import sys
from unittest.mock import MagicMock


TOP = "topics/main-abc123"


def _set_topic_env(monkeypatch, tmp_path, conversation="c_1"):
    """The workspace, its top-level topic folder and the conversation, as Claub sets them."""
    ws = tmp_path / "workspace"
    top = ws / TOP
    (top / "tools").mkdir(parents=True)
    (ws / "topics" / "other-def456").mkdir()
    monkeypatch.setenv("CLAUB_WORKSPACE", str(ws))
    monkeypatch.setenv("CLAUB_TOP_DIR", str(top))
    monkeypatch.setenv("CLAUB_CONVERSATION_ID", conversation)
    return ws, top


def _load_server(monkeypatch, agent="tutor"):
    """Import mcps/sandbox/server.py fresh with env set (the CLAUB_* layout set by the caller)."""
    monkeypatch.setenv("CLAUB_AGENT_NAME", agent)
    monkeypatch.setenv("EXEC_BRIDGE_SECRET", "s3cret")
    monkeypatch.setenv("EXEC_BRIDGE_URL", "http://bridge:9501")
    spec = importlib.util.spec_from_file_location(
        "sandbox_server", os.path.join(_DIR, "server.py")
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["sandbox_server"] = mod
    spec.loader.exec_module(mod)
    return mod


def _result(**over):
    data = {"exit_code": 0, "stdout": "", "stdout_truncated": False, "stderr": "",
            "stderr_truncated": False, "timed_out": False, "duration_s": 0.1}
    data.update(over)
    return data


@pytest.fixture
def srv(monkeypatch, tmp_path):
    """Server with its workspace under tmp_path and a scriptable fake bridge.

    Queue bridge responses in srv.responses (a dict, or a callable taking the
    payload); each request is appended to srv.calls."""
    _set_topic_env(monkeypatch, tmp_path)
    mod = _load_server(monkeypatch)
    mod.STATE_FILE.parent.mkdir()
    mod.calls, mod.responses = [], []

    def fake_post(url, json, headers, timeout):
        mod.calls.append({"url": url, "payload": json, "secret": headers.get("X-Exec-Secret")})
        nxt = mod.responses.pop(0) if mod.responses else _result()
        resp = MagicMock()
        resp.json.return_value = nxt(json) if callable(nxt) else nxt
        resp.raise_for_status.return_value = None
        return resp

    monkeypatch.setattr(mod.httpx, "post", fake_post)
    return mod


def test_a_symlinked_topic_git_is_refused_before_any_job(srv, tmp_path):
    """Every job mounts each topic folder's .git read-only, and Docker follows a
    symlinked bind source on the host, so one must never reach the bridge."""
    os.symlink(str(tmp_path), os.path.join(srv.TOP_DIR, ".git"))
    assert srv.run("true").startswith("Error:") and ".git" in srv.run("true")
    assert srv.install(["rich"]).startswith("Error:")
    assert srv.calls == []


def test_run_posts_command_and_returns_plain_text(srv):
    srv.responses.append(_result(stdout="hi\n", pwd=srv.TOP_DIR))
    assert srv.run("echo hi") == "hi"
    call = srv.calls[0]
    assert call["url"].endswith("/exec/tutor")   # agent from env, not param
    assert call["payload"] == {"command": "echo hi", "timeout": 180, "cwd": TOP,
                               "env": {}, "path_prepend": [], "top": TOP}
    assert call["secret"] == "s3cret"


def test_run_reports_nonzero_exit(srv):
    srv.responses.append(_result(exit_code=1, stderr="nope\n"))
    assert srv.run("false") == "nope\nExit code 1"


def test_cd_persists_to_next_run(srv):
    os.makedirs(os.path.join(srv.TOP_DIR, "proj"))
    srv.responses.append(_result(pwd=srv.TOP_DIR + "/proj"))
    out = srv.run("cd proj")
    assert out.endswith(f"Working directory is now {srv.TOP_DIR}/proj")
    srv.run("ls")
    assert srv.calls[1]["payload"]["cwd"] == f"{TOP}/proj"


def test_unchanged_directory_is_not_announced(srv):
    srv.responses.append(_result(stdout="x", pwd=srv.TOP_DIR))
    assert "Working directory" not in srv.run("ls")


def test_cwd_argument_starts_there_and_persists(srv):
    os.makedirs(os.path.join(srv.WORKSPACE_DIR, "a", "b"))
    srv.responses.append(lambda p: _result(pwd=f"{srv.WORKSPACE_DIR}/{p['cwd']}"))
    out = srv.run("pwd", cwd="a/b")
    assert srv.calls[0]["payload"]["cwd"] == "a/b"
    assert "Working directory is now" in out
    srv.run("ls")
    assert srv.calls[1]["payload"]["cwd"] == "a/b"


def test_cwd_argument_accepts_absolute_workspace_path(srv):
    os.makedirs(os.path.join(srv.WORKSPACE_DIR, "a"))
    srv.run("ls", cwd=srv.WORKSPACE_DIR + "/a")
    assert srv.calls[0]["payload"]["cwd"] == "a"


def test_cwd_argument_outside_workspace_is_rejected_without_bridge(srv):
    out = srv.run("ls", cwd="/etc")
    assert out.startswith("Error:") and "outside your workspace" in out
    assert srv.calls == []


def test_missing_cwd_argument_is_an_error(srv):
    out = srv.run("rm -rf build", cwd="nope")
    assert out.startswith("Error:") and "does not exist" in out
    assert srv.calls == []


def test_vanished_sticky_directory_falls_back_to_the_top_folder(srv):
    srv.STATE_FILE.write_text(json.dumps({"cwd": "gone"}))
    out = srv.run("ls")
    assert srv.calls[0]["payload"]["cwd"] == TOP
    assert "no longer exists" in out


def test_leaving_the_workspace_resets_to_the_top_folder(srv):
    os.makedirs(os.path.join(srv.WORKSPACE_DIR, "proj"))
    srv.STATE_FILE.write_text(json.dumps({"cwd": "proj"}))
    srv.responses.append(_result(pwd="/tmp"))
    out = srv.run("cd /tmp")
    assert "/tmp is outside your workspace" in out
    assert "Working directory is now" not in out
    srv.run("ls")
    assert srv.calls[1]["payload"]["cwd"] == TOP


def test_unknown_final_directory_keeps_the_start(srv):
    os.makedirs(os.path.join(srv.WORKSPACE_DIR, "proj"))
    srv.STATE_FILE.write_text(json.dumps({"cwd": "proj"}))
    srv.responses.append(_result(timed_out=True, exit_code=137))  # no pwd
    srv.run("sleep 999")
    srv.run("ls")
    assert srv.calls[1]["payload"]["cwd"] == "proj"


def test_tampered_state_file_is_ignored(srv):
    srv.STATE_FILE.write_text(json.dumps({"cwd": "../main", "env": {"PATH": "/x"},
                                          "path_prepend": "notalist"}))
    srv.run("ls")
    assert srv.calls[0]["payload"] == {"command": "ls", "timeout": 180, "cwd": TOP,
                                       "env": {}, "path_prepend": [], "top": TOP}


def test_corrupt_state_file_is_ignored(srv):
    srv.STATE_FILE.write_text("{not json")
    srv.run("ls")
    assert srv.calls[0]["payload"]["cwd"] == TOP


def test_configure_env_and_path_apply_to_every_run(srv):
    out = srv.configure(env={"PYTHONPATH": "src"}, path_prepend=["tools/bin"])
    assert "PYTHONPATH=src" in out and "tools/bin" in out
    srv.run("a")
    srv.run("b")
    for call in srv.calls:
        assert call["payload"]["env"] == {"PYTHONPATH": "src"}
        assert call["payload"]["path_prepend"] == ["tools/bin"]


def test_configure_replaces_only_given_arguments(srv):
    srv.configure(env={"A": "1"}, path_prepend=["bin"])
    srv.configure(env={"B": "2"})
    state = json.loads(srv.STATE_FILE.read_text())
    assert state["env"] == {"B": "2"} and state["path_prepend"] == ["bin"]
    srv.configure(env={}, path_prepend=[])
    state = json.loads(srv.STATE_FILE.read_text())
    assert state["env"] == {} and state["path_prepend"] == []


def test_configure_without_arguments_reports_state(srv):
    out = srv.configure()
    assert f"Working directory: {srv.TOP_DIR}" in out
    assert "Environment: (none)" in out
    assert not srv.STATE_FILE.exists()


def test_configure_rejects_reserved_env_without_saving(srv):
    out = srv.configure(env={"PATH": "/evil"})
    assert out.startswith("Error:") and "path_prepend" in out
    assert not srv.STATE_FILE.exists()


def test_configure_keeps_working_directory(srv):
    os.makedirs(os.path.join(srv.WORKSPACE_DIR, "proj"))
    srv.responses.append(_result(pwd=srv.WORKSPACE_DIR + "/proj"))
    srv.run("cd proj")
    srv.configure(env={"A": "1"})
    assert json.loads(srv.STATE_FILE.read_text())["cwd"] == "proj"


def test_run_keeps_long_output_start_and_end(srv):
    srv.responses.append(_result(stdout="HEAD" + "z" * 90000 + "TAIL"))
    out = srv.run("flood")
    assert out.startswith("HEAD") and out.endswith("TAIL")
    assert len(out) < 31000 and "truncated" in out


def test_run_bridge_down_gives_actionable_error(srv, monkeypatch):
    def fake_post(*a, **k):
        raise srv.httpx.ConnectError("refused")

    monkeypatch.setattr(srv.httpx, "post", fake_post)
    out = srv.run("echo hi")
    assert out.startswith("Error:")
    assert "bridge" in out.lower() and "not running" in out.lower()


def test_install_rejects_flag_without_calling_bridge(srv):
    out = srv.install(["--index-url=http://evil"])
    assert out.startswith("Error:") and "invalid" in out.lower()
    assert srv.calls == []


def test_install_posts_names_only_to_install_endpoint(srv):
    srv.configure(env={"A": "1"})
    srv.install(["rich"])
    assert srv.calls[0]["url"].endswith("/install/tutor")
    # NAMES ONLY — the MCP must never send a command (or env) on this path.
    assert srv.calls[0]["payload"] == {"packages": ["rich"], "top": TOP}


def test_missing_agent_name_raises(monkeypatch):
    monkeypatch.delenv("CLAUB_AGENT_NAME", raising=False)
    monkeypatch.setenv("EXEC_BRIDGE_SECRET", "s")
    spec = importlib.util.spec_from_file_location(
        "sandbox_server_noenv", os.path.join(_DIR, "server.py"))
    mod = importlib.util.module_from_spec(spec)
    with pytest.raises(RuntimeError, match="CLAUB_AGENT_NAME"):
        spec.loader.exec_module(mod)


@pytest.mark.parametrize("value", [None, "", "  "])
def test_missing_bridge_url_raises(monkeypatch, value):
    """No default address: the bridge is named by the deployment."""
    monkeypatch.setenv("CLAUB_AGENT_NAME", "main")
    monkeypatch.setenv("EXEC_BRIDGE_SECRET", "s")
    if value is None:
        monkeypatch.delenv("EXEC_BRIDGE_URL", raising=False)
    else:
        monkeypatch.setenv("EXEC_BRIDGE_URL", value)
    spec = importlib.util.spec_from_file_location(
        "sandbox_server_nourl", os.path.join(_DIR, "server.py"))
    mod = importlib.util.module_from_spec(spec)
    with pytest.raises(RuntimeError, match="EXEC_BRIDGE_URL"):
        spec.loader.exec_module(mod)


def test_bridge_url_comes_from_the_environment(monkeypatch, tmp_path):
    _set_topic_env(monkeypatch, tmp_path)
    mod = _load_server(monkeypatch)
    assert mod.BRIDGE_URL == "http://bridge:9501"


# --- Per-conversation state in the top-level topic's folder ---


def _load_topic_server(monkeypatch, tmp_path, conversation="c_1"):
    ws, top = _set_topic_env(monkeypatch, tmp_path, conversation)
    mod = _load_server(monkeypatch, agent="main")
    mod.calls, mod.responses = [], []

    def fake_post(url, json, headers, timeout):
        mod.calls.append({"url": url, "payload": json})
        resp = MagicMock()
        resp.json.return_value = mod.responses.pop(0) if mod.responses else _result()
        resp.raise_for_status.return_value = None
        return resp

    monkeypatch.setattr(mod.httpx, "post", fake_post)
    return mod, ws, top


def test_state_is_per_conversation_and_starts_from_the_topics_file(monkeypatch, tmp_path):
    top = tmp_path / "workspace" / TOP
    top.mkdir(parents=True)
    (top / ".claub-sandbox.json").write_text(json.dumps({"cwd": "tools", "env": {"A": "1"}, "path_prepend": ["bin"]}))
    mod, ws, top = _load_topic_server(monkeypatch, tmp_path)
    mod.run("ls")
    payload = mod.calls[0]["payload"]
    assert payload["cwd"] == "topics/main-abc123/tools" and payload["env"] == {"A": "1"}
    assert payload["top"] == "topics/main-abc123" and payload["path_prepend"] == ["bin"]
    (ws / "topics" / "other-def456" / "x").mkdir()
    mod.responses.append(_result(pwd=str(ws / "topics" / "other-def456" / "x")))
    mod.run("cd ../../other-def456/x")
    state = json.loads((top / ".claub-sandbox" / "c_1.json").read_text())
    assert state["cwd"] == "topics/other-def456/x"  # another topic's folder is inside the one workspace
    assert json.loads((top / ".claub-sandbox.json").read_text())["cwd"] == "tools"  # the topic's file is unchanged

    other, _, _ = _load_topic_server(monkeypatch, tmp_path / "again", conversation="c_2")
    other.run("ls")
    assert other.calls[0]["payload"]["cwd"] == "topics/main-abc123"  # no topic file: the top folder


def test_state_files_unused_for_30_days_are_removed(monkeypatch, tmp_path):
    mod, ws, top = _load_topic_server(monkeypatch, tmp_path)
    (top / ".claub-sandbox").mkdir()
    old, fresh = top / ".claub-sandbox" / "c_old.json", top / ".claub-sandbox" / "c_new.json"
    old.write_text("{}"); fresh.write_text("{}")
    os.utime(old, (0, 0))
    mod.run("ls")
    assert not old.exists() and fresh.exists()


@pytest.mark.parametrize("missing", ["CLAUB_WORKSPACE", "CLAUB_TOP_DIR", "CLAUB_CONVERSATION_ID"])
def test_a_server_without_its_workspace_top_folder_or_conversation_refuses_to_start(monkeypatch, tmp_path, missing):
    _set_topic_env(monkeypatch, tmp_path)
    monkeypatch.delenv(missing)
    with pytest.raises(RuntimeError, match=missing):
        _load_server(monkeypatch)


def test_a_top_folder_outside_the_workspace_refuses_to_start(monkeypatch, tmp_path):
    _set_topic_env(monkeypatch, tmp_path)
    monkeypatch.setenv("CLAUB_TOP_DIR", str(tmp_path))
    with pytest.raises(RuntimeError, match="not a folder inside"):
        _load_server(monkeypatch)


def test_a_symlinked_git_in_any_topic_folder_is_refused(monkeypatch, tmp_path):
    mod, ws, top = _load_topic_server(monkeypatch, tmp_path)
    os.symlink(str(tmp_path), str(ws / "topics" / "other-def456" / ".git"))
    assert mod.run("true").startswith("Error:") and mod.calls == []
