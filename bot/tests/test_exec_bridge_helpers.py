"""Unit tests for the exec-bridge pure helpers (no Docker required)."""
import importlib.util
import os

import pytest

# Load helpers.py under a unique module name (several bridges/MCPs ship a
# helpers.py; a bare import would collide) — same pattern as
# test_file_download_mcp.py.
_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "exec-bridge")
_spec = importlib.util.spec_from_file_location(
    "exec_bridge_helpers", os.path.join(_DIR, "helpers.py")
)
_h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_h)


TOP = "topics/coach-abc123"
TOP_DIR = f"/claub/workspace/{TOP}"


def _cfg(**over):
    cfg = {
        "docker_bin": "docker",
        "image": "claub-exec",
        "workspace_root": "/host/ws",
        "attachments_root": "/host/att",
        "extra_mounts": [],
    }
    cfg.update(over)
    return cfg


def _argv(command, cfg=None, network="none", name="n", *args, top=TOP, protected=(), **kw):
    return _h.build_docker_argv(command, cfg or _cfg(), network, name, *args, top=top,
                                protected=list(protected), **kw)


# --- validate_label (the caller's agent label, by pattern) ---

def test_validate_label_accepts_a_safe_name():
    _h.validate_label("tutor")  # no raise


def test_validate_label_rejects_traversal():
    with pytest.raises(ValueError):
        _h.validate_label("../main")


def test_validate_label_rejects_slash():
    with pytest.raises(ValueError):
        _h.validate_label("a/b")


# --- validate_packages (BRIDGE-side — this is the control, not the MCP's copy) ---

def test_validate_packages_accepts_plain_and_pinned():
    assert _h.validate_packages(["rich", "numpy==2.0.0"]) == ["rich", "numpy==2.0.0"]


def test_validate_packages_rejects_flag_injection():
    with pytest.raises(ValueError):
        _h.validate_packages(["--index-url=http://evil"])


@pytest.mark.parametrize("bad", ["-e", "--pre", "--no-deps", ".", "-", "foo.", ".foo", "-foo"])
def test_validate_packages_rejects_option_flags_and_local_build(bad):
    # Regression for the /install flag-injection hole: the old regex accepted a
    # leading `-` and a bare `.`, so `install(['-e', '.'])` built the agent's
    # own setup.py WITH network. Names must be alphanumeric-bookended.
    with pytest.raises(ValueError):
        _h.validate_packages([bad])


def test_validate_packages_rejects_space_smuggling():
    with pytest.raises(ValueError):
        _h.validate_packages(["rich; curl http://evil"])
    with pytest.raises(ValueError):
        _h.validate_packages(["rich --upgrade"])


def test_validate_packages_rejects_empty_list():
    with pytest.raises(ValueError):
        _h.validate_packages([])


# --- build_install_command ---

def test_build_install_command_bootstraps_venv_then_installs():
    cmd = _h.build_install_command(["rich", "numpy==2.0.0"], top_dir=TOP_DIR)
    site = f"{TOP_DIR}/.venv/lib/python3.12/site-packages"
    assert f"uv venv --system-site-packages {TOP_DIR}/.venv" in cmd
    # Installs with the TRUSTED system interpreter into the venv's site-packages
    # via --target — NOT by executing the agent-writable venv python.
    assert cmd.endswith(
        f"uv pip install --python {_h.SYSTEM_PYTHON} --target {site} -- rich numpy==2.0.0"
    )


def test_build_install_command_never_executes_venv_python():
    # The venv python and its site-packages are agent-writable; executing them
    # on the networked path is the second /install RCE (a poisoned .pth or a
    # hijacked interpreter runs with network). The install must run the
    # read-only system interpreter instead.
    cmd = _h.build_install_command(["rich"], top_dir=TOP_DIR)
    assert "/.venv/bin/python" not in cmd.split("uv pip install", 1)[1]
    assert _h.SYSTEM_PYTHON in cmd


def test_build_install_command_uses_dash_dash_separator():
    cmd = _h.build_install_command(["rich"], top_dir=TOP_DIR)
    assert " -- rich" in cmd


def test_build_install_command_validates_names():
    # The bridge validates even when called directly — no path takes an unvalidated name.
    with pytest.raises(ValueError):
        _h.build_install_command(["--index-url=http://evil"], top_dir=TOP_DIR)


# --- clamp_timeout ---

def test_clamp_timeout_default_when_none():
    assert _h.clamp_timeout(None, 180, 600) == 180


def test_clamp_timeout_caps_at_max():
    assert _h.clamp_timeout(9999, 180, 600) == 600


def test_clamp_timeout_floors_nonpositive():
    assert _h.clamp_timeout(0, 180, 600) == 180
    assert _h.clamp_timeout(-5, 180, 600) == 180


# --- build_docker_argv ---

def test_build_docker_argv_run_has_network_none_and_readonly_claude():
    argv = _argv("echo hi", name="claub-exec-x", protected=["coach-abc123/.claude", "coach-abc123/.git"])
    assert argv[0] == "docker" and argv[1] == "run"
    assert "--network" in argv and argv[argv.index("--network") + 1] == "none"
    assert "--read-only" in argv
    assert "--cap-drop" in argv and "--security-opt" in argv
    # workspace mount at its bot-container path
    assert "-v" in argv
    joined = " ".join(argv)
    assert "/host/ws:/claub/workspace" in joined
    # nested read-only .claude mount — the load-bearing escalation block
    assert f"/host/ws/{TOP}/.claude:{TOP_DIR}/.claude:ro" in joined
    # and .git: a job must not write .git/config, whose keys run programs in
    # the bot container's git (the git MCP refuses them too).
    assert f"/host/ws/{TOP}/.git:{TOP_DIR}/.git:ro" in joined
    # bash -c, not bash -lc; directory then command as arguments
    assert argv[-6:-4] == ["/bin/bash", "-c"]
    assert argv[-3:] == ["sandbox", TOP_DIR, "echo hi"]
    assert "-lc" not in argv


def test_build_docker_argv_labels_the_job_for_orphan_reaping():
    argv = _argv("true")
    i = argv.index("--label")
    assert argv[i + 1] == "claub.sandbox=job"
    assert i < argv.index("claub-exec")  # a docker run flag, before the image


def test_build_network_argv_labels_the_firewall_for_orphan_reaping():
    argv = _h.build_network_argv("claub-exec-net-abc", _cfg())
    assert argv[argv.index("--label") + 1] == "claub.sandbox=network"


def test_build_docker_argv_install_uses_bridge_network():
    # network is chosen by the ENDPOINT and passed in; build_docker_argv never
    # inspects the command to decide.
    argv = _argv("uv pip install rich", network="bridge")
    assert argv[argv.index("--network") + 1] == "bridge"


def test_build_docker_argv_never_infers_network_from_command():
    # A command that merely MENTIONS the install shape still gets what the
    # caller passed. Regression guard for command-substring routing.
    argv = _argv("echo 'uv pip install '; curl http://host.docker.internal:9500")
    assert argv[argv.index("--network") + 1] == "none"


def test_build_docker_argv_mounts_the_attachments_read_only_at_bot_path():
    # Same path as in the bot container, so a footer path works in Read and
    # in the sandbox alike; the instance's own attachments, never writable.
    argv = _argv("true")
    mounts = [argv[i + 1] for i, a in enumerate(argv) if a == "-v"]
    assert "/host/att:/claub/attachments:ro" in mounts


def test_build_docker_argv_includes_extra_mounts():
    cfg = _cfg(extra_mounts=[f"/Users/you/repos/shared/data:{TOP_DIR}/shared-data"])
    argv = _argv("true", cfg)
    assert f"/Users/you/repos/shared/data:{TOP_DIR}/shared-data" in argv


def test_build_docker_argv_respects_docker_bin():
    argv = _argv("true", _cfg(docker_bin="/fake/docker"))
    assert argv[0] == "/fake/docker"


# --- cap_stream ---

def test_cap_stream_under_limit_not_truncated():
    data, truncated = _h.cap_stream([b"abc", b"def"], 1024)
    assert data == b"abcdef" and truncated is False


def test_cap_stream_over_limit_truncates():
    data, truncated = _h.cap_stream([b"x" * 10, b"y" * 10], 15)
    assert len(data) == 15 and truncated is True


def test_cap_stream_drains_everything_past_the_limit():
    """The producer must never block on a full pipe: every chunk is read, the excess dropped."""
    read = []

    def chunks():
        for n in range(100):
            read.append(n)
            yield b"z" * 10

    data, truncated = _h.cap_stream(chunks(), 15)
    assert data == b"z" * 15 and truncated is True
    assert len(read) == 100


def test_cap_stream_exactly_at_the_limit_is_not_truncated():
    assert _h.cap_stream([b"x" * 10, b"y" * 5], 15) == (b"x" * 10 + b"y" * 5, False)



def test_namespace_guard_prevents_command_execution_after_network_restart(tmp_path):
    import subprocess
    command = "touch " + str(tmp_path / "must-not-exist")
    argv = _argv(command, None, "container:" + "a" * 64, "n", network_namespace="net:[0]")
    assert argv[-1] == command
    result = subprocess.run(argv[-6:], capture_output=True, text=True)
    assert result.returncode == 125
    assert not (tmp_path / "must-not-exist").exists()


# --- shell state: cwd / env / path_prepend / pwd frame ---

MARK = "__CLAUB_PWD_0123456789abcdef__"


def _run_wrapper(start, command, marker=MARK):
    """Run the job script locally with bash, starting in *start*."""
    import subprocess
    argv = _argv(command, marker=marker)
    tail = argv[argv.index("/bin/bash"):]
    tail[-2] = str(start)
    return subprocess.run(tail, capture_output=True, text=True)


def test_wrapper_reports_final_directory_after_cd(tmp_path):
    (tmp_path / "proj").mkdir()
    result = _run_wrapper(tmp_path, "cd proj && echo hi")
    assert result.stdout == "hi\n"
    stderr, pwd = _h.extract_pwd(result.stderr, MARK)
    assert stderr == "" and pwd.endswith("/proj")


def test_wrapper_preserves_exit_status_and_stderr(tmp_path):
    result = _run_wrapper(tmp_path, "echo oops >&2; exit 7")
    assert result.returncode == 7
    stderr, pwd = _h.extract_pwd(result.stderr, MARK)
    assert stderr == "oops\n" and pwd is not None


def test_wrapper_preserves_failing_last_command_status(tmp_path):
    result = _run_wrapper(tmp_path, "false")
    assert result.returncode == 1


def test_wrapper_hides_its_own_arguments_from_the_command(tmp_path):
    result = _run_wrapper(tmp_path, 'echo "[$#][$1]"')
    assert result.stdout == "[0][]\n"


def test_wrapper_runs_multiline_commands(tmp_path):
    result = _run_wrapper(tmp_path, "x=1\nif [ $x = 1 ]; then\n  echo yes\nfi")
    assert result.stdout == "yes\n"


def test_wrapper_missing_start_directory_fails_before_command(tmp_path):
    result = _run_wrapper(tmp_path / "nope", f"touch {tmp_path}/ran")
    assert result.returncode == 1
    assert not (tmp_path / "ran").exists()
    assert _h.extract_pwd(result.stderr, MARK)[1] is None


def test_build_docker_argv_starts_in_relative_cwd():
    argv = _argv("ls", cwd="a/b")
    assert argv[-2] == "/claub/workspace/a/b"


def test_build_docker_argv_env_and_path_prepend():
    argv = _argv("ls", env={"PYTHONPATH": "src"}, path_prepend=["tools/bin", "/opt/x/bin"])
    assert "PYTHONPATH=src" in argv
    path = [a for a in argv if a.startswith("PATH=")]
    assert path == [f"PATH={TOP_DIR}/tools/bin:/opt/x/bin:"
                    f"{TOP_DIR}/.venv/bin:/usr/local/bin:/usr/bin:/bin"]


def test_build_docker_argv_rejects_bad_marker():
    with pytest.raises(ValueError, match="marker"):
        _argv("ls", marker="x' EXIT; touch /pwn; #")


@pytest.mark.parametrize("cwd,expected", [(None, ""), ("", ""), (".", ""),
                                          ("a/./b/", "a/b"), ("a/../b", "b")])
def test_validate_cwd_normalizes(cwd, expected):
    assert _h.validate_cwd(cwd) == expected


@pytest.mark.parametrize("cwd", ["/etc", "..", "../main", "a/../../b", "a\nb", 5])
def test_validate_cwd_rejects(cwd):
    with pytest.raises(ValueError):
        _h.validate_cwd(cwd)


def test_validate_env_accepts_and_rejects():
    assert _h.validate_env({"A_B": "x y"}) == {"A_B": "x y"}
    assert _h.validate_env(None) == {}
    for bad in [{"PATH": "x"}, {"HOME": "x"}, {"-e": "x"}, {"A=B": "x"},
                {"A": 1}, {"A": "a\0b"}, ["A"], {f"V{i}": "x" for i in range(65)}]:
        with pytest.raises(ValueError):
            _h.validate_env(bad)


def test_validate_path_prepend_accepts_and_rejects():
    assert _h.validate_path_prepend(["bin/", "/opt/x"]) == ["bin", "/opt/x"]
    for bad in ["bin", [""], ["a:b"], [3], ["x"] * 17]:
        with pytest.raises(ValueError):
            _h.validate_path_prepend(bad)


def test_extract_pwd_without_frame_returns_none():
    assert _h.extract_pwd("plain\n", MARK) == ("plain\n", None)


def test_extract_pwd_keeps_text_without_trailing_newline():
    assert _h.extract_pwd("err" + "\n" + MARK + "/w\n", MARK) == ("err", "/w")


def test_extract_pwd_ignores_truncated_frame():
    assert _h.extract_pwd("x\n" + MARK + "/w", MARK)[1] is None


def test_namespace_guard_rejects_shell_injection():
    with pytest.raises(ValueError, match="namespace"):
        _argv("true", None, "container:x", "n", network_namespace='"; true; #')


# --- instances (one bridge serves several Claub instances) ---

def _inst(secret="a" * 32, root="/host/a", attachments="/host/a-att", **extra):
    return {"secret": secret, "workspace_root": root, "attachments_root": attachments, **extra}


def test_load_instances_requires_instances_map():
    with pytest.raises(ValueError, match="instances"):
        _h.load_instances(_cfg(secret="s" * 32))


def test_load_instances_reads_instances_map():
    cfg = {"instances": {"alan": _inst(), "riley": _inst("b" * 32, "/host/b",
                                                           extra_mounts=["/d:/claub/workspace/topics/a-1/d"])}}
    inst = _h.load_instances(cfg)
    assert set(inst) == {"alan", "riley"}
    assert inst["alan"] == {"secret": "a" * 32, "workspace_root": "/host/a",
                            "attachments_root": "/host/a-att", "extra_mounts": []}
    assert inst["riley"]["workspace_root"] == "/host/b"
    assert inst["riley"]["attachments_root"] == "/host/a-att"
    assert inst["riley"]["extra_mounts"] == ["/d:/claub/workspace/topics/a-1/d"]


@pytest.mark.parametrize("bad", [
    {"instances": {}},                                              # none
    {"instances": {"a": _inst(), "b": _inst()}},                    # duplicate secret
    {"instances": {"a": _inst(secret="")}},                         # empty secret
    {"instances": {"a": _inst(secret="short")}},                    # weak secret
    {"instances": {"a/b": _inst()}},                                # bad name
    {"instances": {"a": _inst(root="relative/ws")}},                # relative root
    {"instances": {"a": _inst(attachments="rel/att")}},             # relative attachments
    {"instances": {"a": _inst(attachments=None)}},                  # missing attachments
    {"instances": {"a": _inst(extra_mounts="/d:/d")}},              # extra_mounts not a list
    {"instances": {"a": _inst(extra_mounts=[""])}},                 # empty mount spec
    {"instances": {"a": _inst()}, "secret": "x" * 32},              # mixed styles
    {"instances": {"a": {**_inst(), "extra": 1}}},                  # unknown key
    {"instances": {"a": {"secret": "a" * 32, "workspaces_root": "/w",  # the per-agent kind
                         "attachments_root": "/a", "agents": {"main": {}}}}},
])
def test_load_instances_rejects_unsafe_configs(bad):
    with pytest.raises(ValueError):
        _h.load_instances(bad)


def test_instance_for_secret_picks_matching_instance_only():
    inst = _h.load_instances({"instances": {"alan": _inst(), "riley": _inst("b" * 32, "/b")}})
    assert _h.instance_for_secret(inst, "a" * 32) == "alan"
    assert _h.instance_for_secret(inst, "b" * 32) == "riley"
    assert _h.instance_for_secret(inst, "") is None
    assert _h.instance_for_secret(inst, "a" * 31) is None


# --- per-job network container ---

def test_build_network_argv_matches_firewall_container_hardening():
    argv = _h.build_network_argv("claub-exec-net-abc", _cfg())
    s = " ".join(argv)
    assert argv[:4] == ["docker", "run", "-d", "--rm"]
    assert "--name claub-exec-net-abc" in s
    assert "--cap-drop ALL --cap-add NET_ADMIN" in s
    assert "--security-opt no-new-privileges:true" in s
    assert "--read-only" in s and "--tmpfs /run:size=1m" in s
    assert "--sysctl net.ipv6.conf.all.disable_ipv6=1" in s
    assert "--sysctl net.ipv6.conf.default.disable_ipv6=1" in s
    assert "--dns 1.1.1.1 --dns 9.9.9.9" in s
    assert "--network bridge" in s
    assert "-p" not in argv and "--publish" not in s
    assert argv[-1] == "claub-sandbox-network"


def test_build_network_argv_uses_configured_image_and_docker():
    argv = _h.build_network_argv("n", _cfg(docker_bin="/fake/docker", network_image="img:1"))
    assert argv[0] == "/fake/docker" and argv[-1] == "img:1"


def test_build_network_argv_rejects_unsafe_name():
    with pytest.raises(ValueError):
        _h.build_network_argv("bad name; rm", _cfg())


# --- a job in the topics layout ---

def test_a_job_mounts_the_workspace_and_every_topics_git_and_claude_read_only():
    cfg = _cfg(extra_mounts=["/host/data:/claub/workspace/topics/a-1/data:ro"])
    argv = _argv("ls", cfg, "none", "claub-job", top="topics/research-abc123",
                 protected=["root/.git", "root/.claude", "research-abc123/.claude", "research-abc123/.git"],
                 cwd="topics/root/x", path_prepend=["bin"])
    mounts = [argv[i + 1] for i, a in enumerate(argv) if a == "-v"]
    assert mounts == [
        "/host/ws:/claub/workspace",
        "/host/ws/topics/research-abc123/.claude:/claub/workspace/topics/research-abc123/.claude:ro",
        "/host/ws/topics/research-abc123/.git:/claub/workspace/topics/research-abc123/.git:ro",
        "/host/ws/topics/root/.claude:/claub/workspace/topics/root/.claude:ro",
        "/host/ws/topics/root/.git:/claub/workspace/topics/root/.git:ro",
        "/host/att:/claub/attachments:ro",
        "/host/data:/claub/workspace/topics/a-1/data:ro",
    ]
    assert argv[argv.index("-w") + 1] == "/claub/workspace/topics/research-abc123"
    env = [argv[i + 1] for i, a in enumerate(argv) if a == "-e"]
    assert "UV_CACHE_DIR=/claub/workspace/topics/research-abc123/.uv-cache" in env
    assert ("PATH=/claub/workspace/topics/research-abc123/bin:/claub/workspace/topics/research-abc123/.venv/bin:"
            "/usr/local/bin:/usr/bin:/bin") in env
    assert argv[-2:] == ["/claub/workspace/topics/root/x", "ls"]
    assert _argv("ls", top="topics/research-abc123")[-2] == "/claub/workspace/topics/research-abc123"
    with pytest.raises(ValueError, match="top"):
        _argv("ls", top=None)


def test_install_goes_to_the_top_folders_venv():
    command = _h.build_install_command(["rich"], top_dir="/claub/workspace/topics/research-abc123")
    assert "uv venv --system-site-packages /claub/workspace/topics/research-abc123/.venv" in command
    assert "--target /claub/workspace/topics/research-abc123/.venv/lib/python3.12/site-packages -- rich" in command


def test_load_instances_refuses_a_per_agent_entry():
    with pytest.raises(ValueError, match="expected only"):
        _h.load_instances({"instances": {"x": {"secret": "c" * 32, "workspace_root": "/ws",
                                               "attachments_root": "/a", "agents": {}}}})
    with pytest.raises(ValueError, match="expected only"):
        _h.load_instances({"instances": {"scratch": {"secret": "c" * 32, "workspaces_root": "/w",
                                                     "attachments_root": "/a", "agents": {"main": {}}}}})
