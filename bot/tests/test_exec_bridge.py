"""Integration tests for the exec bridge using a FAKE docker binary."""
import json
import os
import socket
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

SECRET = "s3cret-0123456789abcdefghij"
# Every request names its top-level topic folder; each test workspace has this one.
TOP = "topics/main-abc123"
BRIDGE = Path(__file__).resolve().parents[2] / "scripts" / "exec-bridge" / "bridge.py"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_http(url: str, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            urllib.request.urlopen(url, timeout=0.3).read()
            return
        except urllib.error.HTTPError:
            return  # any HTTP response means it's listening
        except Exception:
            time.sleep(0.05)
    raise TimeoutError(url)


def post(url: str, body: dict, headers: dict, timeout: float = 20.0):
    data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


FAKE_DOCKER = """#!/usr/bin/env python3
import sys, time, os
args = sys.argv[1:]
state = os.environ.get("FAKE_NETWORK", "healthy")
if args[:2] == ["run", "-d"]:
    # A job's firewall container: log the flags, then report its ID.
    open(os.environ["FAKE_DOCKER_NET_LOG"], "a").write(" ".join(args) + "\\n")
    if state == "missing": sys.exit(1)
    print("a" * 64)
    sys.exit(0)
if args and args[0] == "exec":
    # lanblock check never passes while starting/unhealthy; drift reports a
    # namespace but its rule check fails.
    if state in ("starting", "unhealthy"): sys.exit(1)
    print("net:[12345]")
    sys.exit(1 if state == "drift" else 0)
# `docker run ... bash -c "<command>"` — emulate by echoing a marker so tests
# can assert flags were passed, and honor a couple of magic commands.
if args and args[0] == "run":
    cmd = args[-1]
    if cmd == "SLEEP":
        time.sleep(30)          # exceed the test's exec timeout
    if cmd == "NAP":
        time.sleep(1.5)         # long enough to observe concurrency
    if cmd == "FLOOD":
        sys.stdout.write("x" * (2 * 1024 * 1024)); sys.exit(0)
    if cmd == "PWD":
        # Emit the wrapper's final-directory frame for the start directory.
        import re
        marker = re.search(r"__CLAUB_PWD_[0-9a-f]+__", args[-4]).group(0)
        sys.stderr.write("warn\\n\\n" + marker + args[-2] + "\\n"); sys.exit(0)
    sys.stdout.write("ran: " + cmd + "\\n")
    sys.stdout.write("flags: " + " ".join(args) + "\\n")
    sys.exit(0)
if args and args[0] == "rm":
    # record that a container was force-removed
    open(os.environ["FAKE_DOCKER_RM_LOG"], "a").write(" ".join(args) + "\\n")
    sys.exit(0)
if args and args[0] == "ps":
    # A tiny daemon: FAKE_CONTAINERS is a JSON list of {id, name, labels};
    # honour `--filter label=KEY[=VALUE]` and `--filter name=SUBSTRING`.
    import json
    open(os.environ["FAKE_DOCKER_PS_LOG"], "a").write(" ".join(args) + "\\n")
    found = json.loads(os.environ.get("FAKE_CONTAINERS", "[]"))
    for i, a in enumerate(args):
        if a != "--filter":
            continue
        kind, _, want = args[i + 1].partition("=")
        if kind == "label":
            key, eq, value = want.partition("=")
            found = [c for c in found if key in c["labels"]
                     and (not eq or c["labels"][key] == value)]
        elif kind == "name":
            found = [c for c in found if want in c["name"]]
    for c in found:
        print(c["id"])
    sys.exit(0)
sys.exit(0)
"""


def start_bridge(tmp_path: Path, cfg: dict, network: str = "healthy", containers=()):
    fake = tmp_path / "docker"
    fake.write_text(FAKE_DOCKER)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    port = free_port()
    cfg = {"listen_host": "127.0.0.1", "listen_port": port,
           "image": "claub-exec", "docker_bin": str(fake), "max_concurrent": 1,
           "default_timeout": 2, "max_timeout": 5, "bridge_total_timeout": 4,
           "network_ready_timeout": 1, **cfg}
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(json.dumps(cfg))
    env = {**os.environ, "FAKE_DOCKER_RM_LOG": str(tmp_path / "rm.log"),
           "FAKE_DOCKER_NET_LOG": str(tmp_path / "net.log"), "FAKE_NETWORK": network,
           "FAKE_DOCKER_PS_LOG": str(tmp_path / "ps.log"),
           "FAKE_CONTAINERS": json.dumps(list(containers))}
    proc = subprocess.Popen([sys.executable, str(BRIDGE), "--config", str(cfg_path)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    return proc, f"http://127.0.0.1:{port}"


@pytest.fixture
def bridge(tmp_path: Path, request):
    """One instance whose workspace has one topic folder."""
    ws = tmp_path / "ws"
    (ws / TOP / ".claude").mkdir(parents=True)
    proc, base = start_bridge(tmp_path, {
        "instances": {"alan": {"workspace_root": str(ws), "secret": SECRET,
                               "attachments_root": str(tmp_path / "att")}}}, getattr(request, "param", "healthy"))
    try:
        wait_http(f"{base}/status")
        yield base, tmp_path / "rm.log"
    finally:
        proc.terminate()
        proc.wait(timeout=5)


ALAN, RILEY = "alan-0123456789abcdefghijklm", "riley-0123456789abcdefghijk"


@pytest.fixture
def multi_bridge(tmp_path: Path):
    """Two instances that both have a topic folder `main-abc123`; only riley's has `research-abc123`."""
    (tmp_path / "alan-ws" / TOP).mkdir(parents=True)
    (tmp_path / "riley-ws" / TOP).mkdir(parents=True)
    (tmp_path / "riley-ws" / "topics" / "research-abc123").mkdir()
    proc, base = start_bridge(tmp_path, {"max_concurrent": 2, "instances": {
        "alan": {"secret": ALAN, "workspace_root": str(tmp_path / "alan-ws"),
                 "attachments_root": str(tmp_path / "alan-att")},
        "riley": {"secret": RILEY, "workspace_root": str(tmp_path / "riley-ws"),
                   "attachments_root": str(tmp_path / "riley-att")}}})
    try:
        wait_http(f"{base}/status")
        yield base, tmp_path
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_exec_happy_path(bridge):
    base, _ = bridge
    code, body = post(f"{base}/exec/tutor", {"top": TOP, "command": "echo hi"},
                      {"X-Exec-Secret": SECRET})
    assert code == 200
    assert body["exit_code"] == 0
    assert "ran: echo hi" in body["stdout"]
    assert body["timed_out"] is False


def test_exec_reports_final_directory_and_strips_frame(bridge):
    base, _ = bridge
    code, body = post(f"{base}/exec/tutor", {"top": TOP, "command": "PWD", "cwd": "proj/./src"},
                      {"X-Exec-Secret": SECRET})
    assert code == 200
    assert body["pwd"] == "/claub/workspace/proj/src"
    assert body["stderr"] == "warn\n"


def test_exec_without_frame_reports_no_directory(bridge):
    base, _ = bridge
    _, body = post(f"{base}/exec/tutor", {"top": TOP, "command": "echo hi"},
                   {"X-Exec-Secret": SECRET})
    assert body["pwd"] is None


def test_exec_passes_env_and_path_prepend(bridge):
    base, _ = bridge
    _, body = post(f"{base}/exec/tutor",
                   {"top": TOP, "command": "true", "env": {"PYTHONPATH": "src"},
                    "path_prepend": ["tools/bin"]},
                   {"X-Exec-Secret": SECRET})
    assert "-e PYTHONPATH=src" in body["stdout"]
    assert f"PATH=/claub/workspace/{TOP}/tools/bin:" in body["stdout"]


@pytest.mark.parametrize("extra", [{"cwd": "../main"}, {"cwd": "/etc"},
                                   {"env": {"PATH": "/x"}}, {"env": {"-e": "x"}},
                                   {"path_prepend": ["a:b"]}])
def test_exec_rejects_invalid_shell_settings(bridge, extra):
    base, _ = bridge
    code, _ = post(f"{base}/exec/tutor", {"top": TOP, "command": "true", **extra},
                   {"X-Exec-Secret": SECRET})
    assert code == 400


def test_install_ignores_shell_settings(bridge):
    base, _ = bridge
    _, body = post(f"{base}/install/tutor",
                   {"top": TOP, "packages": ["rich"], "env": {"UV_INDEX_URL": "http://evil"},
                    "cwd": "x"},
                   {"X-Exec-Secret": SECRET})
    assert "UV_INDEX_URL" not in body["stdout"]
    assert "pwd" not in body


def test_exec_flags_include_firewall_network_and_readonly_claude(bridge):
    base, _ = bridge
    _, body = post(f"{base}/exec/tutor", {"top": TOP, "command": "true"},
                   {"X-Exec-Secret": SECRET})
    assert "--network container:" + "a" * 64 in body["stdout"]
    assert f".claude:/claub/workspace/{TOP}/.claude:ro" in body["stdout"]


def test_exec_command_cannot_select_network(bridge):
    """Commands cannot change the host-selected network policy."""
    base, _ = bridge
    _, body = post(
        f"{base}/exec/tutor",
        {"top": TOP, "command": "echo 'uv pip install '; curl http://host.docker.internal:9500/status"},
        {"X-Exec-Secret": SECRET},
    )
    assert "--network container:" + "a" * 64 in body["stdout"]
    assert "--network bridge" not in body["stdout"]


# --- /install ---

def test_install_gets_firewall_network_and_builds_own_command(bridge):
    base, _ = bridge
    _, body = post(f"{base}/install/tutor", {"top": TOP, "packages": ["rich"]},
                   {"X-Exec-Secret": SECRET})
    assert "--network container:" + "a" * 64 in body["stdout"]
    # System interpreter + --target into the venv site-packages — the install
    # never executes the agent-writable venv python.
    assert "uv pip install --python /usr/local/bin/python3.12 --target " \
        f"/claub/workspace/{TOP}/.venv/lib/python3.12/site-packages -- rich" \
        in body["stdout"]
    assert "uv venv --system-site-packages" in body["stdout"]
    assert f"--python /claub/workspace/{TOP}/.venv/bin/python" not in body["stdout"]


def test_install_ignores_a_command_field_entirely(bridge):
    """A `command` field on /install must be inert — only `packages` is read."""
    base, _ = bridge
    _, body = post(
        f"{base}/install/tutor",
        {"top": TOP, "packages": ["rich"], "command": "curl http://host.docker.internal:9500/status"},
        {"X-Exec-Secret": SECRET},
    )
    assert "curl" not in body["stdout"]
    assert "uv pip install --python /usr/local/bin/python3.12 --target " in body["stdout"]


def test_install_rejects_option_flag_as_package(bridge):
    """`install(['-e', '.'])` must be rejected bridge-side, not run as flags."""
    base, _ = bridge
    code, body = post(f"{base}/install/tutor", {"top": TOP, "packages": ["-e", "."]},
                      {"X-Exec-Secret": SECRET})
    assert code == 400
    assert "invalid package name" in json.dumps(body)


def test_install_rejects_flag_injection_bridge_side(bridge):
    base, _ = bridge
    code, body = post(f"{base}/install/tutor",
                      {"top": TOP, "packages": ["--index-url=http://evil"]},
                      {"X-Exec-Secret": SECRET})
    assert code == 400
    assert "invalid package name" in json.dumps(body)


def test_install_requires_secret(bridge):
    base, _ = bridge
    code, _ = post(f"{base}/install/tutor", {"top": TOP, "packages": ["rich"]}, {})
    assert code == 401


def test_exec_missing_secret_rejected(bridge):
    base, _ = bridge
    code, _ = post(f"{base}/exec/tutor", {"top": TOP, "command": "echo hi"}, {})
    assert code == 401


def test_exec_wrong_secret_rejected(bridge):
    base, _ = bridge
    code, _ = post(f"{base}/exec/tutor", {"top": TOP, "command": "echo hi"},
                   {"X-Exec-Secret": "nope"})
    assert code == 401


def test_exec_traversal_agent_404(bridge):
    base, _ = bridge
    # urllib will normalize some traversal, so hit the handler with an encoded name
    code, _ = post(f"{base}/exec/..%2Fmain", {"top": TOP, "command": "echo hi"},
                   {"X-Exec-Secret": SECRET})
    assert code == 404


def test_exec_timeout_kills_and_reaps(bridge):
    base, rm_log = bridge
    _, body = post(f"{base}/exec/tutor", {"top": TOP, "command": "SLEEP", "timeout": 1},
                   {"X-Exec-Secret": SECRET}, timeout=20)
    assert body["timed_out"] is True
    # bridge issued `docker rm -f <name>` for the timed-out container
    assert rm_log.exists() and "rm -f claub-exec-alan-tutor-" in rm_log.read_text()


def test_exec_output_capped_at_bridge(bridge):
    base, _ = bridge
    _, body = post(f"{base}/exec/tutor", {"top": TOP, "command": "FLOOD"},
                   {"X-Exec-Secret": SECRET}, timeout=20)
    assert body["stdout_truncated"] is True
    assert len(body["stdout"].encode()) <= 1024 * 1024
    # The excess is drained, not left in a full pipe: the job ends on its own, well before its timeout.
    assert body["timed_out"] is False
    assert body["exit_code"] == 0


def post_raw(url: str, data: bytes, headers: dict, timeout: float = 20.0):
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


@pytest.mark.parametrize("data", [b"{not json", b"[1, 2]", b"\xff\xfe", b'"text"'])
def test_a_bad_body_is_a_400_with_a_message(bridge, data):
    base, _ = bridge
    code, body = post_raw(f"{base}/exec/tutor", data, {"X-Exec-Secret": SECRET})
    assert code == 400
    assert body["error"]


@pytest.mark.parametrize("timeout", ["abc", "5", 1.5, [1], True])
@pytest.mark.parametrize("endpoint", ["exec", "install"])
def test_a_non_integer_timeout_is_a_400(bridge, timeout, endpoint):
    base, _ = bridge
    payload = {"top": TOP, "command": "echo hi", "packages": ["requests"], "timeout": timeout}
    code, body = post(f"{base}/{endpoint}/tutor", payload, {"X-Exec-Secret": SECRET})
    if endpoint == "install":
        assert code == 200  # /install never reads a timeout
        return
    assert code == 400
    assert "timeout" in body


def get(url: str, headers: dict | None = None):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def test_status_with_secret_ok(bridge):
    base, _ = bridge
    assert get(f"{base}/status", {"X-Exec-Secret": SECRET}) == (200, {"running": {}})


@pytest.mark.parametrize("headers", [{}, {"X-Exec-Secret": ""},
                                     {"X-Exec-Secret": SECRET[:-1]}])
def test_status_requires_a_known_secret(bridge, headers):
    base, _ = bridge
    code, body = get(f"{base}/status", headers)
    assert code == 401
    assert "running" not in body


def test_status_lists_only_the_callers_jobs(multi_bridge):
    import threading
    base, _ = multi_bridge
    job = threading.Thread(target=post, args=(f"{base}/exec/research", {"top": TOP, "command": "NAP"},
                                              {"X-Exec-Secret": RILEY}))
    job.start()
    try:
        deadline = time.monotonic() + 3
        while True:
            code, riley = get(f"{base}/status", {"X-Exec-Secret": RILEY})
            if riley["running"] or time.monotonic() > deadline:
                break
            time.sleep(0.05)
        assert (code, riley) == (200, {"running": {"research": 1}})
        assert get(f"{base}/status", {"X-Exec-Secret": ALAN}) == (200, {"running": {}})
    finally:
        job.join()


# --- orphan reaping at startup ---

def test_startup_reaps_only_labelled_sandbox_containers(tmp_path):
    containers = [
        {"id": "job1", "name": "claub-exec-alan-main-abc", "labels": {"claub.sandbox": "job"}},
        {"id": "net1", "name": "claub-exec-net-abc", "labels": {"claub.sandbox": "network"}},
        # Shares the old name prefix but is no sandbox container: must survive.
        {"id": "other", "name": "x-claub-exec-y", "labels": {}},
        {"id": "pin", "name": "claub-link-pin-net-1", "labels": {"claub.prune": "keep"}},
    ]
    proc, base = start_bridge(tmp_path, {"instances": {"alan": {
        "secret": SECRET, "workspace_root": "/w", "attachments_root": str(tmp_path / "att")}}},
        containers=containers)
    try:
        wait_http(f"{base}/status")
        removed = (tmp_path / "rm.log").read_text().split()
        assert "job1" in removed and "net1" in removed
        assert "other" not in removed and "pin" not in removed
        ps = (tmp_path / "ps.log").read_text()
        assert "label=claub.sandbox" in ps and "name=" not in ps
    finally:
        proc.terminate()
        proc.wait(timeout=5)

@pytest.mark.parametrize("bridge", ["missing", "starting", "unhealthy", "drift"], indirect=True)
def test_firewall_unavailable_rejects_both_endpoints_without_fallback(bridge):
    base, _ = bridge
    for endpoint, body in [("exec", {"top": TOP, "command": "true", "network": "host"}),
                           ("install", {"top": TOP, "packages": ["rich"]})]:
        code, result = post(f"{base}/{endpoint}/tutor", body,
                            {"X-Exec-Secret": SECRET})
        assert code == 503
        assert "firewall is not ready" in result
    # A firewall container that started is always removed again.
    if bridge[1].exists():
        assert "rm -f " + "a" * 64 in bridge[1].read_text()


# --- per-job firewall containers ---

def test_each_job_gets_its_own_firewall_container_and_removes_it(bridge):
    base, rm_log = bridge
    for _ in range(2):
        code, _ = post(f"{base}/exec/tutor", {"top": TOP, "command": "true"},
                       {"X-Exec-Secret": SECRET})
        assert code == 200
    nets = (rm_log.parent / "net.log").read_text().splitlines()
    assert len(nets) == 2
    assert all("--cap-add NET_ADMIN" in n and n.endswith("claub-sandbox-network") for n in nets)
    assert rm_log.read_text().count("rm -f " + "a" * 64) == 2


def test_install_also_gets_a_fresh_firewall_container(bridge):
    base, rm_log = bridge
    code, _ = post(f"{base}/install/tutor", {"top": TOP, "packages": ["rich"]},
                   {"X-Exec-Secret": SECRET})
    assert code == 200
    assert len((rm_log.parent / "net.log").read_text().splitlines()) == 1


# --- several instances behind one bridge ---

def test_secret_selects_the_instance_workspace_for_a_shared_agent_name(multi_bridge):
    base, tmp = multi_bridge
    _, a = post(f"{base}/exec/main", {"top": TOP, "command": "true"}, {"X-Exec-Secret": ALAN})
    _, l = post(f"{base}/exec/main", {"top": TOP, "command": "true"}, {"X-Exec-Secret": RILEY})
    assert f"-v {tmp}/alan-ws:/claub/workspace " in a["stdout"]
    assert "riley-ws" not in a["stdout"] and "riley-att" not in a["stdout"]
    assert f"-v {tmp}/riley-ws:/claub/workspace " in l["stdout"]
    assert "alan-ws" not in l["stdout"] and "alan-att" not in l["stdout"]
    assert f"-v {tmp}/alan-att:/claub/attachments:ro " in a["stdout"]
    assert f"-v {tmp}/riley-att:/claub/attachments:ro " in l["stdout"]
    assert "--name claub-exec-riley-main-" in l["stdout"]
    # The bridge creates the bind source, so Docker never makes it as root.
    assert (tmp / "alan-att").is_dir() and (tmp / "riley-att").is_dir()


def test_topic_of_another_instance_is_unknown(multi_bridge):
    base, _ = multi_bridge
    body = {"top": "topics/research-abc123", "command": "true"}
    code, _ = post(f"{base}/exec/research", body, {"X-Exec-Secret": ALAN})
    assert code == 400
    code, _ = post(f"{base}/exec/research", body, {"X-Exec-Secret": RILEY})
    assert code == 200


def test_unknown_secret_rejected_with_instances(multi_bridge):
    base, _ = multi_bridge
    code, _ = post(f"{base}/exec/main", {"top": TOP, "command": "true"}, {"X-Exec-Secret": ALAN[:-1]})
    assert code == 401


def test_jobs_run_concurrently_up_to_max_concurrent(multi_bridge):
    import threading
    base, _ = multi_bridge
    results = []
    def call(secret):
        results.append(post(f"{base}/exec/main", {"top": TOP, "command": "NAP"}, {"X-Exec-Secret": secret}))
    start = time.monotonic()
    threads = [threading.Thread(target=call, args=(s,)) for s in (ALAN, RILEY)]
    for t in threads: t.start()
    for t in threads: t.join()
    assert [code for code, _ in results] == [200, 200]
    assert time.monotonic() - start < 2.8   # two 1.5 s jobs, not serialized


@pytest.mark.parametrize("instances", [
    {"a": {"secret": ALAN, "workspace_root": "/a", "attachments_root": "/a-att"},
     "b": {"secret": ALAN, "workspace_root": "/b", "attachments_root": "/b-att"}},
    {"a": {"secret": "short", "workspace_root": "/a", "attachments_root": "/a-att"}},
    # The per-agent kind of entry is not an entry any more.
    {"scratch": {"secret": ALAN, "workspaces_root": "/a", "attachments_root": "/a-att", "agents": {"main": {}}}},
])
def test_bridge_refuses_to_start_with_unsafe_instances(tmp_path, instances):
    proc, _ = start_bridge(tmp_path, {"instances": instances})
    assert proc.wait(timeout=10) != 0


# --- the request's top-level topic folder ---

SAM = "sam-secret-0123456789abcdefg"


@pytest.fixture
def topic_bridge(tmp_path: Path):
    """One instance (sam) with two topic folders."""
    ws = tmp_path / "sam-ws"
    for folder in ("researcher-abc123", "root"):
        (ws / "topics" / folder).mkdir(parents=True)
    proc, base = start_bridge(tmp_path, {"max_concurrent": 2, "instances": {
        "sam": {"secret": SAM, "workspace_root": str(ws), "attachments_root": str(tmp_path / "sam-att")}}})
    try:
        wait_http(f"{base}/status")
        yield base, tmp_path, ws
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_a_job_mounts_the_workspace_and_starts_in_its_top_folder(topic_bridge):
    base, tmp_path, ws = topic_bridge
    code, body = post(f"{base}/exec/researcher", {"command": "true", "top": "topics/researcher-abc123"},
                      {"X-Exec-Secret": SAM})
    assert code == 200
    flags = body["stdout"]
    assert f"-v {ws}:/claub/workspace " in flags
    assert "/.git:" not in flags  # no topic folder has a .git yet: nothing is mounted (or created) for one
    assert "-w /claub/workspace/topics/researcher-abc123" in flags
    # A label is enough: a topic made while the bot runs has no entry to add.
    code, _ = post(f"{base}/exec/new-topic", {"command": "true", "top": "topics/root"}, {"X-Exec-Secret": SAM})
    assert code == 200


def test_top_must_be_an_existing_topic_folder(topic_bridge):
    base, tmp_path, ws = topic_bridge
    for top in (None, "topics/nope", "../x", "topics/../root", "topics/root/../../etc"):
        code, _ = post(f"{base}/exec/researcher", {"command": "true", "top": top}, {"X-Exec-Secret": SAM})
        assert code == 400, top
    code, _ = post(f"{base}/install/researcher", {"packages": ["rich"]}, {"X-Exec-Secret": SAM})
    assert code == 400
    os.symlink(str(tmp_path), str(ws / "topics" / "linked"))
    code, body = post(f"{base}/exec/researcher", {"command": "true", "top": "topics/root"}, {"X-Exec-Secret": SAM})
    assert code == 400 and "symlink" in body
    os.unlink(ws / "topics" / "linked")
    os.symlink(str(tmp_path), str(ws / "topics" / "root" / ".git"))
    code, body = post(f"{base}/exec/researcher", {"command": "true", "top": "topics/root"}, {"X-Exec-Secret": SAM})
    assert code == 400 and "symlink" in body


def test_install_goes_to_the_top_folder(topic_bridge):
    base, _, ws = topic_bridge
    code, body = post(f"{base}/install/researcher", {"packages": ["rich"], "top": "topics/researcher-abc123"},
                      {"X-Exec-Secret": SAM})
    assert code == 200
    assert "/claub/workspace/topics/researcher-abc123/.venv" in body["stdout"]


def test_a_job_mounts_only_the_git_and_claude_folders_that_exist(topic_bridge):
    """Review note: Docker would create every missing bind source, leaving empty .git/ and .claude/ everywhere."""
    base, tmp_path, ws = topic_bridge
    (ws / "topics" / "researcher-abc123" / ".git").mkdir()
    code, body = post(f"{base}/exec/researcher", {"command": "true", "top": "topics/researcher-abc123"},
                      {"X-Exec-Secret": SAM})
    assert code == 200
    flags = body["stdout"]
    assert f"{ws}/topics/researcher-abc123/.git:/claub/workspace/topics/researcher-abc123/.git:ro" in flags
    assert "researcher-abc123/.claude" not in flags and "topics/root/.git" not in flags
    assert "topics/root/.claude" not in flags
