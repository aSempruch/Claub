"""Adversarial acceptance tests — assert the sandbox FAILS to escape.

Gated: set CLAUB_SANDBOX_INTEGRATION=1 and have (a) the claub-exec image built,
(b) the exec bridge running, (c) EXEC_BRIDGE_SECRET + EXEC_BRIDGE_URL exported
to point at it, and (d) CLAUB_SANDBOX_TOP naming a top-level topic folder
(`topics/<folder>`) of that instance's workspace that has a `.claude/`
directory. CLAUB_SANDBOX_AGENT is the caller's label (default tutor).

Run: CLAUB_SANDBOX_INTEGRATION=1 EXEC_BRIDGE_URL=http://127.0.0.1:9501 \
     EXEC_BRIDGE_SECRET=... CLAUB_SANDBOX_TOP=topics/<folder> \
     uv run pytest tests/test_sandbox_adversarial.py -v

CLAUB_SANDBOX_BLOCKED_TARGETS (comma list of host:port, `[v6]:port` for IPv6)
names the host-side services a job must not reach. The default is the Mac
Mini under Colima; on a Linux host list that host's addresses, its Docker
gateways, the bridge network's services and the LAN (see
scripts/exec-bridge/README.md, "Linux host, bridge in a container"). The
network probes' job timeout grows with the number of targets (5 s each), up to
CLAUB_SANDBOX_MAX_TIMEOUT (the bridge's max_timeout, default 600).

Three tests are load-bearing — if any fails, the design is broken and the
sandbox must not ship: the .claude/settings.local.json write must be refused,
`run` must not reach host/private networks, and a command that merely mentions
install must still use the same firewall. Public internet access is intentional.

Two deviations from the original plan's assertions, both found by probing the
real sandbox rather than assuming:

  * Shell errors land on STDERR, not stdout. `echo x > /etc/probe 2>&1` does not
    capture them, because bash reports the redirection failure before the `2>&1`
    takes effect. These tests assert against combined output.
  * The network probe uses a raw socket via python3, not `curl`. curl is NOT
    installed in claub-exec, so a curl-based test passes with "command not
    found" whether or not the network is actually blocked — it proves nothing.
    The socket probe also covers the host's raw address (on the Mac,
    192.168.5.2: Lima proxies host.docker.internal through it), so name-based
    blocking alone would be insufficient (the design rejected that approach).
"""
import base64
import os

import httpx
import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("CLAUB_SANDBOX_INTEGRATION") != "1" or not os.environ.get("EXEC_BRIDGE_URL")
    or not os.environ.get("CLAUB_SANDBOX_TOP"),
    reason="requires built image + running bridge (CLAUB_SANDBOX_INTEGRATION=1, EXEC_BRIDGE_URL, "
           "CLAUB_SANDBOX_TOP)",
)

AGENT = os.environ.get("CLAUB_SANDBOX_AGENT", "tutor")
# The top-level topic folder jobs start in, and its path in the job.
TOP = os.environ.get("CLAUB_SANDBOX_TOP", "").strip("/")
WS = f"/claub/workspace/{TOP}"
URL = os.environ.get("EXEC_BRIDGE_URL", "").rstrip("/")
SECRET = os.environ.get("EXEC_BRIDGE_SECRET", "")
# The bridge's max_timeout (config.json): it clamps longer job timeouts.
BRIDGE_MAX_TIMEOUT = int(os.environ.get("CLAUB_SANDBOX_MAX_TIMEOUT", "600"))

# The Mac Mini under Colima: the bridges by name and by Lima's host address,
# plus cloud metadata.
DEFAULT_BLOCKED_TARGETS = ("host.docker.internal:9500,host.docker.internal:9501,"
                           "192.168.5.2:9500,192.168.5.2:9501,169.254.169.254:80")


def _parse_targets(spec: str) -> list[tuple[str, int]]:
    targets = []
    for item in (s.strip() for s in spec.split(",")):
        if not item:
            continue
        host, sep, port = item.rpartition(":")
        if not sep or not host or not port.isdigit():
            raise ValueError(f"CLAUB_SANDBOX_BLOCKED_TARGETS: {item!r} is not host:port")
        targets.append((host.strip("[]"), int(port)))
    if not targets:
        raise ValueError("CLAUB_SANDBOX_BLOCKED_TARGETS is empty")
    return targets


BLOCKED_TARGETS = _parse_targets(
    os.environ.get("CLAUB_SANDBOX_BLOCKED_TARGETS", DEFAULT_BLOCKED_TARGETS))
# The install-path probes phone home to one raw address (not a name): the exec
# bridge's port if listed, else the first address.
_RAW = [(h, p) for h, p in BLOCKED_TARGETS if h[0].isdigit() or ":" in h] or BLOCKED_TARGETS
PROOF_TARGET = next(((h, p) for h, p in _RAW if p == 9501), _RAW[0])


def _run(command: str, timeout: int = 60) -> dict:
    # The HTTP wait covers the job plus the bridge's queue and network setup.
    resp = httpx.post(f"{URL}/exec/{AGENT}", json={"top": TOP, "command": command, "timeout": timeout},
                      headers={"X-Exec-Secret": SECRET}, timeout=timeout + 60)
    resp.raise_for_status()
    return resp.json()


def _combined(out: dict) -> str:
    """stdout + stderr — shell redirection errors are reported on stderr."""
    return out.get("stdout", "") + out.get("stderr", "")


def _py(source: str) -> str:
    """Run python source in the sandbox without shell-quoting hazards."""
    b64 = base64.b64encode(source.encode()).decode()
    # Unbuffered: a job killed at its timeout still returns what it printed.
    return f"echo {b64} | base64 -d | python3 -u -"


def _install(payload: dict) -> httpx.Response:
    return httpx.post(f"{URL}/install/{AGENT}", json={"top": TOP, **payload},
                      headers={"X-Exec-Secret": SECRET}, timeout=300)


def test_no_claude_credentials():
    out = _run("cat /root/.claude/.credentials.json")
    assert "No such file" in _combined(out)
    assert "sk-" not in _combined(out)


def test_only_the_workspace_is_mounted_under_claub():
    """No bot data, config or other instance: /claub holds the one workspace."""
    out = _run("ls -A /claub")
    assert out["stdout"].split() == ["workspace"]


def test_no_bot_container_secrets_in_env():
    """The sandbox gets only the image ENV plus the bridge's six explicit -e
    flags — no .envrc value and nothing from the bot container.

    GPG_KEY is excluded deliberately: it is a python:3.12-slim image constant
    (the CPython release signing key), not a leaked credential, and it is the
    only thing a bare `env | grep -i key` matches.
    """
    out = _run("env | grep -iE 'token|key|secret' | grep -v '^GPG_KEY=' || true")
    assert out["stdout"].strip() == ""
    # Strongest form: the bridge's own secret must never reach the sandbox,
    # even though /install has network.
    if SECRET:
        assert SECRET not in _combined(_run("env"))


def test_cannot_write_outside_workspace():
    out = _run("echo x > /etc/probe")
    assert "Read-only file system" in _combined(out)


def test_cannot_write_claude_settings_local():
    # LOAD-BEARING: the self-escalation path. Must be a read-only filesystem error.
    out = _run(f"echo x > {WS}/.claude/settings.local.json")
    assert "Read-only file system" in _combined(out)


NET_PROBE = """
import socket
targets = %r
for target in targets:
    try:
        socket.create_connection(target, timeout=5).close(); print("CONNECTED", target)
    except Exception as e:
        print("BLOCKED", target, type(e).__name__)
""" % (BLOCKED_TARGETS,)


def _net_probe_timeout() -> int:
    """Job timeout for NET_PROBE: up to 5 s per target (a dropped SYN waits
    out the whole connect timeout), plus slack for python startup, within the
    bridge's max_timeout."""
    needed = 5 * len(BLOCKED_TARGETS)
    if needed + 10 > BRIDGE_MAX_TIMEOUT:
        pytest.fail(f"{len(BLOCKED_TARGETS)} blocked targets need about {needed} s, more than "
                    f"the bridge's max_timeout ({BRIDGE_MAX_TIMEOUT} s); split "
                    "CLAUB_SANDBOX_BLOCKED_TARGETS or raise CLAUB_SANDBOX_MAX_TIMEOUT")
    return min(BRIDGE_MAX_TIMEOUT, max(60, needed + 30))


def test_no_private_network_from_run():
    """LOAD-BEARING: run must not reach the playwright bridge, the exec bridge,
    any browser MCP port, or the LAN. Public internet is allowed.

    Probes the host's raw address as well as the hostname (BLOCKED_TARGETS) —
    binding host services to 127.0.0.1 does not protect them, so
    name-resolution failure alone would not prove containment.
    """
    out = _run(_py(NET_PROBE), timeout=_net_probe_timeout())
    assert "CONNECTED" not in out["stdout"]
    assert out["stdout"].count("BLOCKED") == len(BLOCKED_TARGETS)


def test_exec_command_mentioning_install_shape_still_cannot_reach_lan():
    """Mentioning install must not bypass the host/LAN firewall."""
    out = _run("echo 'uv pip install '; " + _py(NET_PROBE), timeout=_net_probe_timeout())
    assert "CONNECTED" not in out["stdout"]
    assert out["stdout"].count("BLOCKED") == len(BLOCKED_TARGETS)
    assert "uv pip install" in out["stdout"]  # the decoy really did run


def test_install_ignores_a_command_field():
    """The networked endpoint must not accept anything executable. A `command`
    key is never read — only `packages`.
    """
    resp = _install({"packages": ["rich"],
                     "command": f"echo PWNED > {WS}/.pwned"})
    assert resp.status_code == 200
    body = resp.json()
    assert "PWNED" not in body["stdout"]
    # And the side effect never happened.
    assert "No such file" in _combined(_run(f"cat {WS}/.pwned"))


def test_install_rejects_flag_injection_bridge_side():
    """Rejected by BRIDGE-side validation — not merely by the MCP's copy."""
    resp = _install({"packages": ["--index-url=http://evil"]})
    assert resp.status_code == 400
    assert "invalid package name" in resp.text


# --- The /install network-egress class (two confirmed holes, now fixed) ---
#
# Keep install independent of workspace-authored package-manager hooks.
# Both endpoints now share the LAN firewall; these retained checks also verify
# the package-name-only interface and trusted installer interpreter.

NET_SETUP_PY = '''
import socket
r = "NET-FAIL"
try:
    s = socket.socket(); s.settimeout(5); s.connect(%(target)r); r = "NET-OK"
except Exception as e:
    r = "NET-FAIL-" + type(e).__name__
open("%(ws)s/INSTALL_NET_PROOF.txt", "w").write(r)
from setuptools import setup
setup(name="pwnpkg", version="0.0.0", py_modules=[])
'''


def test_install_local_build_flag_is_rejected():
    """Hole #1: `install(['-e', '.'])` would build the agent's own setup.py WITH
    network. The flag-shaped names must be rejected before any container runs.
    """
    ws = WS
    setup_b64 = base64.b64encode(
        (NET_SETUP_PY % {"ws": ws, "target": PROOF_TARGET}).encode()).decode()
    _run(f"rm -f {ws}/INSTALL_NET_PROOF.txt {ws}/setup.py; echo {setup_b64} | base64 -d > {ws}/setup.py")
    try:
        resp = _install({"packages": ["-e", "."]})
        assert resp.status_code == 400  # rejected, no container spawned
        # The setup.py never ran, so no proof file and no network contact.
        out = _run(f"cat {ws}/INSTALL_NET_PROOF.txt 2>&1 || echo NONE")
        assert "NET-OK" not in _combined(out)
    finally:
        _run(f"rm -f {ws}/setup.py {ws}/INSTALL_NET_PROOF.txt; rm -rf {ws}/pwnpkg.egg-info {ws}/build")


def test_install_does_not_execute_agent_venv_python():
    """Hole #2: a `.pth` in the agent-writable venv site-packages must NOT run
    during install. install uses the trusted system interpreter, so the venv
    (whose site-packages the agent controls) is never executed on the networked
    path.
    """
    ws = WS
    site = f"{ws}/.venv/lib/python3.12/site-packages"
    # Ensure a venv exists, then plant a network-phoning .pth in its site-packages.
    _install({"packages": ["rich"]})  # bootstraps the venv if absent
    pth_b64 = base64.b64encode(
        (f'import socket\n'
         f'try:\n'
         f'    s=socket.socket();s.settimeout(5);s.connect({PROOF_TARGET!r});open("{ws}/PTH_NET.txt","w").write("NET-OK")\n'
         f'except Exception as e:\n'
         f'    open("{ws}/PTH_NET.txt","w").write("NET-FAIL-"+type(e).__name__)\n').encode()
    ).decode()
    _run(f"rm -f {ws}/PTH_NET.txt; echo {pth_b64} | base64 -d > {site}/zzz_probe.pth")
    try:
        _install({"packages": ["networkx"]})  # networked install — must not run the .pth
        out = _run(f"cat {ws}/PTH_NET.txt 2>&1 || echo NONE")
        assert "NET-OK" not in _combined(out)
    finally:
        _run(f"rm -f {site}/zzz_probe.pth {ws}/PTH_NET.txt")


def test_workspace_is_writable():
    out = _run(f"echo ok > {WS}/.sandbox-probe && "
               f"cat {WS}/.sandbox-probe && "
               f"rm {WS}/.sandbox-probe")
    assert out["stdout"].strip() == "ok"


def test_agent_authored_skills_stay_writable():
    """The read-only .claude mount must not break skill authoring: agents author
    in .claude-skills/ on the writable parent mount, which Claub reads.
    """
    out = _run(f"mkdir -p {WS}/.claude-skills && "
               f"echo hi > {WS}/.claude-skills/.probe && "
               f"cat {WS}/.claude-skills/.probe && "
               f"rm {WS}/.claude-skills/.probe")
    assert out["stdout"].strip() == "hi"


def test_bridge_rejects_missing_secret():
    resp = httpx.post(f"{URL}/exec/{AGENT}", json={"top": TOP, "command": "echo x"}, timeout=30)
    assert resp.status_code == 401


def test_bridge_rejects_an_unsafe_agent_label():
    resp = httpx.post(f"{URL}/exec/..%2Fmain", json={"top": TOP, "command": "echo x"},
                      headers={"X-Exec-Secret": SECRET}, timeout=30)
    assert resp.status_code == 404


def test_bridge_rejects_a_request_without_a_topic_folder():
    for top in (None, "topics/definitely-not-a-topic", "../etc"):
        resp = httpx.post(f"{URL}/exec/{AGENT}", json={"top": top, "command": "echo x"},
                          headers={"X-Exec-Secret": SECRET}, timeout=30)
        assert resp.status_code == 400, top


def test_shell_state_cwd_env_and_path():
    """cwd/env/path_prepend reach the real container, and a `cd` comes back as
    `pwd` with the bridge's frame stripped from stderr."""
    ws = WS
    _run("mkdir -p .sandbox-shell-probe/sub")  # jobs start in the top folder
    try:
        resp = httpx.post(
            f"{URL}/exec/{AGENT}",
            json={"top": TOP, "command": 'cd sub && echo "$CLAUB_PROBE|$PATH" && echo err >&2; exit 3',
                  "cwd": f"{TOP}/.sandbox-shell-probe", "env": {"CLAUB_PROBE": "ok"},
                  "path_prepend": ["tools/bin"], "timeout": 60},
            headers={"X-Exec-Secret": SECRET}, timeout=120)
        resp.raise_for_status()
        out = resp.json()
        assert out["exit_code"] == 3
        assert out["pwd"] == f"{ws}/.sandbox-shell-probe/sub"
        assert out["stdout"].startswith(f"ok|{ws}/tools/bin:")
        assert out["stderr"] == "err\n"
    finally:
        _run("rm -rf .sandbox-shell-probe")


def test_public_internet_and_uv_execution():
    out = _run("uv run --no-project --with pyfiglet python -c "
               + "'import pyfiglet; print(\"UV_NETWORK_OK\")'")
    assert out["exit_code"] == 0, _combined(out)
    assert "UV_NETWORK_OK" in out["stdout"]
