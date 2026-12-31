"""The Playwright bridge (scripts/playwright-bridge/bridge.py) as a
subprocess on a free port, with a fake sleight-mcp child written here.

The fake child serves the child wire format (GET /tools, POST /call) on the
--port it is given, refuses requests without the X-Child-Token the bridge
put in its environment, and starts a stand-in "Chrome" that carries
`--user-data-dir=DIR ` in its argv. Like
sleight-mcp it exits when its stdin (the bridge's pipe) closes. No real
browser starts. Every process these tests start or reap carries a
profiles root under the test's own tmp_path, so the bridge's startup scan
can never match a real browser.
"""
import concurrent.futures as cf
import http.client
import importlib.util
import json
import os
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

# The bridge finds and reaps its browsers with `ps`; the tests watch its children with it too.
needs_ps = pytest.mark.skipif(shutil.which("ps") is None, reason="needs ps (procps), which this machine lacks")

BRIDGE = Path(__file__).resolve().parents[2] / "scripts" / "playwright-bridge" / "bridge.py"
SECRETS = {"a": "secret-of-instance-a", "b": "secret-of-instance-b"}

FAKE_CHILD = r'''
import hashlib, hmac, json, os, subprocess, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

def exit_on_eof():  # as sleight-mcp's HTTP mode does
    while os.read(0, 65536):
        pass
    os._exit(0)

threading.Thread(target=exit_on_eof, daemon=True).start()

argv = sys.argv
host = argv[argv.index("--host") + 1]
port = int(argv[argv.index("--port") + 1])
udd = argv[argv.index("--user-data-dir") + 1]
token = os.environ["SLEIGHT_TOKEN"]
os.makedirs(udd, exist_ok=True)
with open(os.path.join(udd, "argv.json"), "w") as f:
    json.dump(argv, f)
with open(os.path.join(udd, "token.sha256"), "w") as f:  # never the token
    f.write(hashlib.sha256(token.encode()).hexdigest())
# stands in for Chrome: exits when this process goes away
subprocess.Popen([sys.executable, "-c",
                  "import os, time\nppid = os.getppid()\n"
                  "while os.getppid() == ppid: time.sleep(0.2)\n",
                  f"--user-data-dir={udd}", "--fake-chrome"])
TOOLS = [{"name": "echo", "description": "Echo.", "inputSchema": {"type": "object"}},
         {"name": "sleep", "description": "Sleep.", "inputSchema": {"type": "object"}}]

class H(BaseHTTPRequestHandler):
    def send(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def authorized(self):
        given = self.headers.get("X-Child-Token", "").encode()
        if not hmac.compare_digest(given, token.encode()):
            self.send(401, {"error": "unauthorized"})
            return False
        return True

    def seen(self):
        return {"pid": os.getpid(), "host": self.headers.get("Host"),
                "headers": sorted(k.lower() for k in self.headers)}

    def do_GET(self):
        if not self.authorized():
            return
        if self.path != "/tools":
            return self.send(404, {"error": "no such path"})
        self.send(200, {"tools": TOOLS, "seen": self.seen()})

    def do_POST(self):
        if not self.authorized():
            return
        if self.path != "/call":
            return self.send(404, {"error": "no such path"})
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        try:
            body = json.loads(raw)
            name, args = body["name"], body.get("arguments", {})
        except Exception:
            return self.send(400, {"error": "bad body"})
        if name == "echo":
            text = json.dumps({"arguments": args, **self.seen()})
            return self.send(200, {"content": [{"type": "text", "text": text}], "isError": False})
        if name == "sleep":
            time.sleep(args["seconds"])
            return self.send(200, {"content": [{"type": "text", "text": "slept"}], "isError": False})
        if name == "boom":
            return self.send(200, {"content": [{"type": "text", "text": "it broke"}], "isError": True})
        self.send(404, {"error": f"unknown tool {name!r}"})

    def log_message(self, *a):
        pass

ThreadingHTTPServer((host, port), H).serve_forever()
'''


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def request(method, url, secret=None, body=None, raw=None, headers=None, timeout=30):
    h = dict(headers or {})
    if secret is not None:
        h["X-Bridge-Secret"] = secret
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    if data is not None:
        h.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        payload = e.read()
        try:
            return e.code, json.loads(payload)
        except ValueError:
            return e.code, payload.decode(errors="replace")


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # a zombie still answers kill(0); ps tells them apart
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)],
                         capture_output=True, text=True).stdout.strip()
    return bool(out) and not out.startswith("Z")


def wait_until(cond, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.05)
    return False


def procs_using(root: Path) -> list[int]:
    """Live processes whose command line names this (test-only) root."""
    out = subprocess.run(["ps", "-A", "-ww", "-o", "pid=,stat=,command="],
                         capture_output=True, text=True).stdout
    pids = []
    for line in out.splitlines():
        pid, stat, command = (line.strip().split(None, 2) + ["", ""])[:3]
        if str(root) in command and not stat.startswith("Z") and int(pid) != os.getpid():
            pids.append(int(pid))
    return pids


def raw_request(port: int, data: bytes, timeout=10) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout) as s:
        s.sendall(data)
        chunks = []
        while True:
            try:
                chunk = s.recv(65536)
            except ConnectionResetError:
                break
            if not chunk:
                break
            chunks.append(chunk)
    return b"".join(chunks)


class Bridge:
    def __init__(self, tmp_path: Path, command=None, extra=None):
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.root = tmp_path / "profiles"
        self.log = tmp_path / "bridge.log"
        child = tmp_path / "fake_child.py"
        child.write_text(FAKE_CHILD)
        self.command = command or [sys.executable, str(child), "--config", "/x.json"]
        cfg = {"listen_host": "127.0.0.1", "listen_port": self.port,
               "profiles_root": str(self.root),
               "sleight_mcp_command": self.command,
               "instances": {k: {"secret": v} for k, v in SECRETS.items()},
               **(extra or {})}
        path = tmp_path / "bridge.json"
        path.write_text(json.dumps(cfg))
        self.logf = open(self.log, "w")
        self.proc = subprocess.Popen([sys.executable, str(BRIDGE), "--config", str(path)],
                                     stdout=self.logf, stderr=subprocess.STDOUT)
        assert wait_until(self._up), self.log.read_text()

    def _up(self) -> bool:
        assert self.proc.poll() is None, self.log.read_text()
        try:
            socket.create_connection(("127.0.0.1", self.port), 0.2).close()
        except OSError:
            return False
        return True

    def call(self, method, path, instance=None, secret=None, **kw):
        return request(method, self.base + path,
                       secret=SECRETS[instance] if instance else secret, **kw)

    def tool(self, instance, name, arguments=None, agent="main", **kw):
        return self.call("POST", f"/call/{agent}", instance,
                         body={"name": name, "arguments": arguments or {}}, **kw)

    def echo(self, instance, agent="main") -> dict:
        code, body = self.tool(instance, "echo", {"x": 1}, agent=agent)
        assert code == 200, body
        return json.loads(body["content"][0]["text"])

    def status(self, instance) -> dict:
        code, body = self.call("GET", "/status", instance)
        assert code == 200
        return body

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.logf.close()


@pytest.fixture
def bridge(tmp_path):
    b = Bridge(tmp_path)
    yield b
    b.stop()


def nothing_spawned(b: Bridge) -> bool:
    return not b.root.exists() or not any(b.root.rglob("argv.json"))


# -- authentication ------------------------------------------------------ #

ENDPOINTS = [("GET", "/tools/main"), ("POST", "/call/main"), ("POST", "/stop/main"),
             ("POST", "/release/main"), ("GET", "/status"), ("GET", "/nope"),
             ("DELETE", "/call/main"), ("GET", "/mcp/main")]


@pytest.mark.parametrize("secret", [None, "", "wrong", SECRETS["a"] + "x", SECRETS["a"][:-1]])
def test_missing_or_wrong_secret_is_401(bridge, secret):
    for method, path in ENDPOINTS:
        body = {"name": "echo", "arguments": {}} if method == "POST" else None
        code, resp = bridge.call(method, path, secret=secret, body=body)
        assert (code, resp) == (401, {"error": "unauthorized"}), (method, path)
    assert nothing_spawned(bridge)


def test_secrets_never_logged(bridge):
    bridge.echo("a")
    bridge.call("GET", "/status", secret="wrong")
    bridge.call("POST", "/stop/main", "a")
    log = bridge.log.read_text()
    assert "a POST /call/main 200" in log  # it does log: instance, route, status
    for s in SECRETS.values():
        assert s not in log
    assert "token" not in log.lower()


# -- forwarding ---------------------------------------------------------- #

def test_tools_spawns_child_and_forwards(bridge):
    code, body = bridge.call("GET", "/tools/main", "a")
    assert code == 200, body
    assert [t["name"] for t in body["tools"]] == ["echo", "sleep"]
    port = bridge.status("a")["main"]["port"]
    seen = body["seen"]
    assert seen["host"] == f"127.0.0.1:{port}"
    assert "x-child-token" in seen["headers"]
    assert "x-bridge-secret" not in seen["headers"]
    argv = json.loads((bridge.root / "a" / "main" / "argv.json").read_text())
    assert argv[1:] == bridge.command[2:] + [
        "--http", "json", "--files", "inline", "--exit-on-stdin-eof",
        "--host", "127.0.0.1", "--port", str(port),
        "--user-data-dir", str(bridge.root / "a" / "main")]


def test_call_forwards_body_and_child_status(bridge):
    seen = bridge.echo("a")
    assert seen["arguments"] == {"x": 1}
    assert "x-bridge-secret" not in seen["headers"]
    assert bridge.tool("a", "boom") == (
        200, {"content": [{"type": "text", "text": "it broke"}], "isError": True})
    code, body = bridge.tool("a", "no_such_tool")
    assert code == 404 and "unknown tool" in body["error"]
    assert bridge.call("POST", "/call/main", "a", raw=b"not json")[0] == 400


def test_child_refuses_requests_without_its_token(bridge):
    bridge.echo("a")
    port = bridge.status("a")["main"]["port"]
    for headers in ({}, {"X-Child-Token": "guess"}, {"X-Bridge-Secret": SECRETS["a"]}):
        code, _ = request("GET", f"http://127.0.0.1:{port}/tools", headers=headers)
        assert code == 401, headers


@needs_ps
def test_each_spawn_gets_a_fresh_token_outside_argv(bridge):
    digest = bridge.root / "a" / "main" / "token.sha256"
    pid1 = bridge.echo("a")["pid"]
    first = digest.read_text()
    bridge.call("POST", "/stop/main", "a")
    pid2 = bridge.echo("a")["pid"]
    assert pid2 != pid1 and digest.read_text() != first
    argv = (bridge.root / "a" / "main" / "argv.json").read_text()
    # argv[0] is the script; the interpreter is not in sys.argv
    assert len(json.loads(argv)) == len(bridge.command) - 1 + 11  # 5 mode + 6 spawn flags
    ps = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid2)],
                        capture_output=True, text=True).stdout
    assert "--port" in ps and "SLEIGHT_TOKEN" not in ps


def test_slow_call_is_not_cut_off(bridge):
    t0 = time.monotonic()
    code, body = bridge.tool("a", "sleep", {"seconds": 4}, timeout=60)
    assert (code, body["content"][0]["text"]) == (200, "slept")
    assert time.monotonic() - t0 >= 4


def test_concurrent_first_requests_share_one_child(bridge):
    with cf.ThreadPoolExecutor(6) as ex:
        pids = set(ex.map(lambda _: bridge.echo("a")["pid"], range(6)))
    assert len(pids) == 1


def test_a_slow_call_does_not_block_other_agents(bridge):
    bridge.echo("a", agent="slow")
    with cf.ThreadPoolExecutor(1) as ex:
        slow = ex.submit(bridge.tool, "a", "sleep", {"seconds": 3}, "slow", timeout=60)
        time.sleep(0.3)
        t0 = time.monotonic()
        bridge.echo("a")
        assert time.monotonic() - t0 < 2.5
        assert slow.result()[0] == 200


# -- instance isolation -------------------------------------------------- #

def test_two_instances_same_agent_name_get_separate_children_and_profiles(bridge):
    pa, pb = bridge.echo("a")["pid"], bridge.echo("b")["pid"]
    assert pa != pb
    for inst in ("a", "b"):
        argv = json.loads((bridge.root / inst / "main" / "argv.json").read_text())
        assert argv[argv.index("--user-data-dir") + 1] == str(bridge.root / inst / "main")
    assert bridge.status("a")["main"]["port"] != bridge.status("b")["main"]["port"]


@needs_ps
def test_secret_of_a_cannot_stop_or_see_b(bridge):
    pb = bridge.echo("b")["pid"]
    assert bridge.status("a") == {}
    assert set(bridge.status("b")) == {"main"}
    assert bridge.call("POST", "/stop/main", "a") == (200, {"status": "not-running"})
    assert bridge.call("POST", "/release/main", "a", headers={"X-Claub-Conversation": "legacy"}) == (
        200, {"status": "not-held"})
    assert bridge.status("b")["main"]["lease"] == "legacy"
    assert alive(pb)
    assert bridge.echo("b")["pid"] == pb
    pa = bridge.echo("a")["pid"]
    assert bridge.status("a")["main"]["pid"] == pa
    assert bridge.status("b")["main"]["pid"] == pb


# -- lifecycle ----------------------------------------------------------- #

def test_status_reports_pid_alive_port(bridge):
    pid = bridge.echo("a")["pid"]
    st = bridge.status("a")["main"]
    assert st["pid"] == pid and st["alive"] is True and isinstance(st["port"], int)


@needs_ps
def test_stop_then_request_respawns(bridge):
    assert bridge.call("POST", "/stop/main", "a") == (200, {"status": "not-running"})
    pid1 = bridge.echo("a")["pid"]
    assert bridge.call("POST", "/stop/main", "a") == (200, {"status": "stopped"})
    assert wait_until(lambda: not alive(pid1))
    assert bridge.status("a") == {}
    pid2 = bridge.echo("a")["pid"]
    assert pid2 != pid1 and alive(pid2)


@needs_ps
def test_child_killed_then_request_respawns(bridge):
    """A child that died while idle (the common case: it crashed between
    calls) is replaced on the next call, with no failed call."""
    pid1 = bridge.echo("a")["pid"]
    os.kill(pid1, signal.SIGKILL)
    assert wait_until(lambda: not alive(pid1))
    pid2 = bridge.echo("a")["pid"]
    assert pid2 != pid1


@pytest.mark.parametrize("run", range(5))
def test_call_racing_a_kill_fails_at_most_once(bridge, run):
    """Right after SIGKILL the dying child may still accept and then reset
    the connection; the bridge cannot tell whether that call reached the
    tool, so it does not resend it. At most that one call fails."""
    pid1 = bridge.echo("a")["pid"]
    os.kill(pid1, signal.SIGKILL)
    first = bridge.tool("a", "echo")
    assert first[0] == 200 or (first[0] == 502 and "failed" in first[1]["error"])
    assert bridge.echo("a")["pid"] != pid1


@pytest.mark.parametrize("run", range(5))
def test_tools_racing_a_kill_is_retried(bridge, run):
    pid1 = bridge.echo("a")["pid"]
    os.kill(pid1, signal.SIGKILL)
    code, body = bridge.call("GET", "/tools/main", "a")
    assert code == 200, body
    assert body["seen"]["pid"] != pid1


def test_child_dying_mid_call_fails_that_call_only(bridge):
    pid1 = bridge.echo("a")["pid"]
    with cf.ThreadPoolExecutor(1) as ex:
        slow = ex.submit(bridge.tool, "a", "sleep", {"seconds": 5}, timeout=60)
        time.sleep(0.5)
        os.kill(pid1, signal.SIGKILL)
        code, body = slow.result()
    assert code == 502 and "failed" in body["error"]  # reached the child: not resent
    pid2 = bridge.echo("a")["pid"]
    assert pid2 != pid1


def test_stop_after_child_died_is_already_exited(bridge):
    pid = bridge.echo("a")["pid"]
    os.kill(pid, signal.SIGKILL)
    assert wait_until(lambda: bridge.status("a")["main"]["alive"] is False)
    assert bridge.call("POST", "/stop/main", "a") == (200, {"status": "already-exited"})


def test_stop_kills_a_child_that_ignores_sigterm(tmp_path):
    stubborn = tmp_path / "stubborn.py"
    stubborn.write_text(
        "import signal, sys\n"
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "class H(BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        self.send_response(200); self.send_header('Content-Length', '13')\n"
        "        self.end_headers(); self.wfile.write(b'{\"tools\": []}')\n"
        "    def log_message(self, *a): pass\n"
        "HTTPServer(('127.0.0.1', int(sys.argv[sys.argv.index('--port') + 1])), H)"
        ".serve_forever()\n")
    b = Bridge(tmp_path, command=[sys.executable, str(stubborn)])
    try:
        assert b.call("GET", "/tools/main", "a") == (200, {"tools": []})
        pid = b.status("a")["main"]["pid"]
        t0 = time.monotonic()
        assert b.call("POST", "/stop/main", "a") == (200, {"status": "stopped"})
        assert 4.5 <= time.monotonic() - t0 < 9
        assert wait_until(lambda: not alive(pid))
    finally:
        b.stop()


def test_sigterm_stops_children(bridge):
    pids = [bridge.echo("a")["pid"], bridge.echo("b")["pid"]]
    bridge.proc.terminate()
    assert bridge.proc.wait(timeout=15) == 0
    assert wait_until(lambda: not any(alive(p) for p in pids))


def test_spawn_timeout_is_504(tmp_path):
    b = Bridge(tmp_path, command=[sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        t0 = time.monotonic()
        code, body = b.call("GET", "/tools/main", "a", timeout=40)
        assert code == 504 and "error" in body
        assert 14 <= time.monotonic() - t0 < 25
        assert b.status("a") == {}
    finally:
        b.stop()


def test_child_that_exits_is_502(tmp_path):
    b = Bridge(tmp_path, command=[sys.executable, "-c", "raise SystemExit(3)"])
    try:
        t0 = time.monotonic()
        code, body = b.call("GET", "/tools/main", "a")
        assert code == 502 and "exited" in body["error"]
        assert time.monotonic() - t0 < 10
    finally:
        b.stop()


@needs_ps
def test_port_answered_by_another_process_is_a_failed_start(tmp_path):
    """Ready means GET /tools with this child's token answers 200. Something
    else answering on the port (the child lost a port race) is a failed
    start, not a browser server."""
    imposter = tmp_path / "imposter.py"
    imposter.write_text(
        "import sys\n"
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        "class H(BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        self.send_response(401); self.send_header('Content-Length', '0')\n"
        "        self.end_headers()\n"
        "    def log_message(self, *a): pass\n"
        "HTTPServer(('127.0.0.1', int(sys.argv[sys.argv.index('--port') + 1])), H)"
        ".serve_forever()\n")
    b = Bridge(tmp_path, command=[sys.executable, str(imposter)])
    try:
        t0 = time.monotonic()
        code, body = b.call("GET", "/tools/main", "a", timeout=40)
        assert code == 502 and "port" in body["error"], body
        assert time.monotonic() - t0 < 10
        assert b.status("a") == {}
        assert wait_until(lambda: not procs_using(b.root))
    finally:
        b.stop()


# -- request limits ------------------------------------------------------ #

@pytest.mark.parametrize("value,expected", [
    ("-1", 400), ("abc", 400), ("1e3", 400), ("+5", 400), ("٢", 400),
    (str(128 * 1024 * 1024 + 1), 413), ("9" * 40, 413)])
def test_bad_content_length_is_refused_without_reading(bridge, value, expected):
    head = (f"POST /call/main HTTP/1.1\r\nHost: x\r\nX-Bridge-Secret: {SECRETS['a']}\r\n"
            f"Content-Type: application/json\r\nContent-Length: {value}\r\n\r\n")
    t0 = time.monotonic()
    resp = raw_request(bridge.port, head.encode())
    assert resp.split(b" ", 2)[1] == str(expected).encode(), resp
    assert time.monotonic() - t0 < 5
    assert bridge.proc.poll() is None and nothing_spawned(bridge)
    bridge.echo("a")  # still serving


def test_stalled_client_is_dropped_but_a_long_call_is_not(bridge):
    """A request must arrive within 30 s; a call the bridge is forwarding
    holds its client's connection for as long as the call runs."""
    bridge.echo("a")
    with cf.ThreadPoolExecutor(1) as ex:
        slow = ex.submit(bridge.tool, "a", "sleep", {"seconds": 36}, timeout=90)
        with socket.create_connection(("127.0.0.1", bridge.port), 5) as s:
            s.sendall(b"GET /stat")  # half a request line, then nothing
            s.settimeout(50)
            t0 = time.monotonic()
            try:
                data = s.recv(100)
            except ConnectionResetError:
                data = b""
            elapsed = time.monotonic() - t0
        assert data == b"" and 25 < elapsed < 40, (data, elapsed)
        code, body = slow.result()
    assert (code, body["content"][0]["text"]) == (200, "slept")


def test_connections_over_the_cap_get_503(bridge):
    idle = []
    try:
        for _ in range(64):
            idle.append(socket.create_connection(("127.0.0.1", bridge.port), 5))
        time.sleep(0.5)
        t0 = time.monotonic()
        code, body = bridge.call("GET", "/status", "a", timeout=5)
        assert (code, body) == (503, {"error": "too many connections"})
        assert time.monotonic() - t0 < 3
    finally:
        for s in idle:
            s.close()
    assert wait_until(lambda: bridge.call("GET", "/status", "a")[0] == 200)


def test_browser_cap_per_instance_is_429(tmp_path):
    b = Bridge(tmp_path, extra={"max_browsers_per_instance": 2})
    try:
        b.echo("a", "x")
        b.echo("a", "y")
        for code, body in (b.tool("a", "echo", agent="z"),
                           b.call("GET", "/tools/z", "a")):
            assert code == 429 and "max_browsers_per_instance" in body["error"], body
        assert set(b.status("a")) == {"x", "y"}
        b.echo("b", "z")  # another instance has its own allowance
        assert b.call("POST", "/stop/x", "a") == (200, {"status": "stopped"})
        b.echo("a", "z")
    finally:
        b.stop()


# -- source addresses ---------------------------------------------------- #

def test_clients_outside_allowed_clients_get_403(tmp_path):
    b = Bridge(tmp_path, extra={"allowed_clients": ["10.0.0.0/8", "192.168.5.2"]})
    try:
        for method, path in ENDPOINTS:
            for secret in (SECRETS["a"], None):
                code, body = b.call(method, path, secret=secret)
                assert (code, body) == (403, {"error": "forbidden"}), (method, path)
        assert nothing_spawned(b)
        assert "403" in b.log.read_text()
    finally:
        b.stop()


def test_allowed_clients_admits_networks(tmp_path):
    b = Bridge(tmp_path, extra={"allowed_clients": ["10.0.0.0/8", "127.0.0.0/8"]})
    try:
        b.echo("a")
    finally:
        b.stop()


# -- in process: locks, shutdown ----------------------------------------- #

def load_bridge():
    spec = importlib.util.spec_from_file_location("bridge_under_test", BRIDGE)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def in_process(tmp_path, child_source=FAKE_CHILD, **extra):
    m = load_bridge()
    child = tmp_path / "child.py"
    child.write_text(child_source)
    cfg = m.load_config({"profiles_root": str(tmp_path / "profiles"),
                         "sleight_mcp_command": [sys.executable, str(child)],
                         "instances": {"a": {"secret": "s"}}, **extra})
    return m, m.Browsers(cfg)


def test_lock_entries_are_freed(tmp_path):
    m, b = in_process(tmp_path, max_browsers_per_instance=1)
    try:
        b.ensure("a", "x")
        with pytest.raises(m.Unavailable) as refused:
            b.ensure("a", "y")
        assert refused.value.status == 429
        assert set(b._locks) == {("a", "x")}
        assert b.stop("a", "x") == "stopped"
        assert b.stop("a", "nobody") == "not-running"
        assert b._locks == {}
    finally:
        b.stop_all()


@needs_ps
def test_stop_all_during_a_spawn_leaves_no_child(tmp_path):
    m, b = in_process(tmp_path, "import time\ntime.sleep(2)\n" + FAKE_CHILD)
    root = tmp_path / "profiles"
    with cf.ThreadPoolExecutor(1) as ex:
        spawn = ex.submit(b.ensure, "a", "main")
        assert wait_until(lambda: bool(b._starting))
        b.stop_all()
        with pytest.raises(m.Unavailable) as failed:
            spawn.result(timeout=30)
    assert failed.value.status in (502, 503)
    assert b.children == {}
    assert wait_until(lambda: not procs_using(root))
    with pytest.raises(m.Unavailable) as refused:
        b.ensure("a", "other")
    assert refused.value.status == 503
    assert not procs_using(root)


# -- orphans ------------------------------------------------------------- #

@needs_ps
def test_children_exit_when_the_bridge_is_killed(bridge):
    child = bridge.echo("a")["pid"]
    assert len(procs_using(bridge.root)) >= 2  # the child and its "Chrome"
    bridge.proc.kill()
    bridge.proc.wait()
    assert wait_until(lambda: not procs_using(bridge.root), 15)
    assert not alive(child)


@needs_ps
def test_startup_reaps_stale_processes_of_its_profiles_root(tmp_path):
    root = tmp_path / "profiles"
    sleep = "import time\nwhile True: time.sleep(1)\n"
    stubborn = ("import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                "while True: time.sleep(1)\n")

    def start(code, *args):
        return subprocess.Popen([sys.executable, "-c", code, *args])

    stale = [start(sleep, f"--user-data-dir={root}/a/main"),
             start(sleep, "--user-data-dir", f"{root}/b/x", "--fake-chrome"),
             start(stubborn, f"--user-data-dir={root}/a/stubborn")]
    keep = [start(sleep, f"--user-data-dir={root}-other/a/main"),
            start(sleep, f"--user-data-dir={tmp_path}/elsewhere/a/main"),
            start(sleep, f"--user-data-dir={root}")]
    b = None
    try:
        assert wait_until(lambda: len(procs_using(tmp_path)) >= 6)
        b = Bridge(tmp_path)
        assert wait_until(lambda: all(p.poll() is not None for p in stale), 20), \
            b.log.read_text()
        assert all(p.poll() is None for p in keep)
        log = b.log.read_text()
        for p in stale:
            assert f"pid={p.pid}" in log
        b.echo("a")  # serving after the reap
    finally:
        if b is not None:
            b.stop()
        for p in stale + keep:
            if p.poll() is None:
                p.kill()
            p.wait()


# -- the real sleight-mcp behind the bridge (no browser opens) -------------- #

SLEIGHT_MCP = BRIDGE.parent / "sleight-mcp" / ".venv" / "bin" / "sleight-mcp"
EXAMPLE_SLEIGHT_CONFIG = BRIDGE.parent / "sleight-mcp-config.example.json"


def test_example_config_blocks_claub_service_names():
    """Claub's own service names resolve only where Claub runs: the browser
    must not reach them by name (blocked_hostnames, refused at navigation)
    nor by the page's own requests (blocked_origins)."""
    config = json.loads(EXAMPLE_SLEIGHT_CONFIG.read_text())
    assert config["block_private_networks"] is True
    assert {"mac-link", "exec-bridge", ".claub"} <= set(config["blocked_hostnames"])
    origins = set(config["blocked_origins"])
    for entry in ["host.docker.internal", "host.docker.internal:*", "mac-link", "mac-link:*",
                  "exec-bridge", "exec-bridge:*", "*.claub", "*.claub:*"]:
        assert entry in origins, entry


@pytest.mark.skipif(not SLEIGHT_MCP.exists(), reason="sleight-mcp venv not synced")
def test_real_sleight_mcp_behind_the_bridge(tmp_path):
    """Task 1's CLI as the bridge spawns it: the token from the bridge,
    the loopback Host, the wire format. Only tools that never touch the
    page run, so no Chrome starts."""
    # The example config as deployed (every key must be one sleight-mcp knows),
    # minus evaluate, which this test expects to be off.
    config = json.loads(EXAMPLE_SLEIGHT_CONFIG.read_text())
    config.update(action_snapshots=False, allow_evaluate=False)
    (tmp_path / "sleight.json").write_text(json.dumps(config))
    b = Bridge(tmp_path, command=[str(SLEIGHT_MCP), "--config", str(tmp_path / "sleight.json")])
    try:
        code, body = b.call("GET", "/tools/main", "a", timeout=40)
        assert code == 200, body
        tools = {t["name"]: t for t in body["tools"]}
        assert "browser_navigate" in tools and "browser_evaluate" not in tools
        assert set(tools["browser_file_upload"]["inputSchema"]["properties"]) == {"files"}
        assert b.tool("a", "browser_handle_dialog", {"accept": True}) == (200, {
            "content": [{"type": "text", "text": "The next dialog will be accepted. "
                                                 "Repeat the action that opens it."}],
            "isError": False})
        code, body = b.tool("a", "browser_file_upload", {"files": None})
        assert code == 200 and body["isError"] is True
        assert "No file chooser" in body["content"][0]["text"]
        assert b.tool("a", "browser_nope")[0] == 404
        port = b.status("a")["main"]["port"]
        assert request("GET", f"http://127.0.0.1:{port}/tools")[0] == 401
        assert b.call("POST", "/stop/main", "a") == (200, {"status": "stopped"})
    finally:
        b.stop()


# -- request validation -------------------------------------------------- #

@pytest.mark.parametrize("path", ["/tools/bad.name", "/tools/a%20b", "/call/x!y", "/tools/",
                                  "/stop/..", "/release/a$b", "/tools/main/extra",
                                  "/tools/main%0A", "/tools/main%2Fx"])
def test_bad_agent_name_is_404(bridge, path):
    method = "POST" if path.startswith(("/call", "/stop")) else "GET"
    body = {"name": "echo"} if method == "POST" else None
    assert bridge.call(method, path, "a", body=body)[0] == 404
    assert nothing_spawned(bridge)


def test_wrong_method_is_404(bridge):
    assert bridge.call("POST", "/tools/main", "a", body={})[0] == 404
    assert bridge.call("GET", "/call/main", "a")[0] == 404
    assert bridge.call("GET", "/stop/main", "a")[0] == 404
    assert nothing_spawned(bridge)


# -- config -------------------------------------------------------------- #

def good_config(tmp_path):
    return {"listen_host": "127.0.0.1", "listen_port": free_port(),
            "profiles_root": str(tmp_path / "profiles"),
            "sleight_mcp_command": [sys.executable, "-c", "pass"],
            "instances": {"a": {"secret": "s-one"}, "b": {"secret": "s-two"}}}


@pytest.mark.parametrize("change,message", [
    (lambda c: c.pop("instances"), "instances"),
    (lambda c: c.update(instances={}), "instances"),
    (lambda c: c.update(instances={"a/b": {"secret": "s"}}), "instance name"),
    (lambda c: c.update(instances={"": {"secret": "s"}}), "instance name"),
    (lambda c: c["instances"]["a"].update(secret=""), "secret"),
    (lambda c: c["instances"]["a"].update(secret="   "), "secret"),
    (lambda c: c["instances"]["a"].pop("secret"), "secret"),
    (lambda c: c["instances"]["b"].update(secret="s-one"), "secret"),
    (lambda c: c.update(profiles_root="relative/profiles"), "profiles_root"),
    (lambda c: c.pop("profiles_root"), "profiles_root"),
    (lambda c: c.update(sleight_mcp_command=[]), "sleight_mcp_command"),
    (lambda c: c.update(command_template=["x"]), "unknown"),
    (lambda c: c["instances"]["a"].update(agents={}), "instance a"),
    (lambda c: c.update(listen_port="9500"), "listen_port"),
    (lambda c: c.update(allowed_clients="127.0.0.1"), "allowed_clients"),
    (lambda c: c.update(allowed_clients=[]), "allowed_clients"),
    (lambda c: c.update(allowed_clients=["localhost"]), "localhost"),
    (lambda c: c.update(allowed_clients=["10.0.0.1/33"]), "10.0.0.1/33"),
    (lambda c: c.update(allowed_clients=["10.0.0.1/8"]), "10.0.0.1/8"),
    (lambda c: c.update(allowed_clients=["127.0.0.1", 5]), "allowed_clients"),
    (lambda c: c.update(max_browsers_per_instance=0), "max_browsers_per_instance"),
    (lambda c: c.update(max_browsers_per_instance="4"), "max_browsers_per_instance"),
    (lambda c: c.update(max_browsers_per_instance=True), "max_browsers_per_instance"),
    (lambda c: c.update(listen_host="0.0.0.0"), "tls_cert"),
    (lambda c: c.update(tls_cert="/x/cert.pem"), "tls_key"),
    (lambda c: c.update(tls_cert="/x/cert.pem", tls_key="/x/key.pem"), "do not load"),
])
def test_bad_config_exits_2(tmp_path, change, message):
    cfg = good_config(tmp_path)
    change(cfg)
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(cfg))
    proc = subprocess.run([sys.executable, str(BRIDGE), "--config", str(path)],
                          capture_output=True, text=True, timeout=20)
    assert proc.returncode == 2, proc.stderr
    assert message in proc.stderr
    assert "s-one" not in proc.stderr and "s-two" not in proc.stderr


def test_unreadable_config_exits_2(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text("{not json")
    proc = subprocess.run([sys.executable, str(BRIDGE), "--config", str(path)],
                          capture_output=True, text=True, timeout=20)
    assert proc.returncode == 2


# -- apply-zoom-prefs.py ------------------------------------------------- #

ZOOM = BRIDGE.parent / "apply-zoom-prefs.py"


def test_zoom_prefs_follow_the_profiles_root(tmp_path):
    cfg = good_config(tmp_path)
    root = Path(cfg["profiles_root"])
    prefs = root / "a" / "main" / "Default" / "Preferences"
    prefs.parent.mkdir(parents=True)
    prefs.write_text(json.dumps({"keep": 1}))
    (root / "b" / "main").mkdir(parents=True)
    path = tmp_path / "bridge.json"
    path.write_text(json.dumps(cfg))

    def run(*names):
        return subprocess.run([sys.executable, str(ZOOM), "--config", str(path), *names],
                              capture_output=True, text=True, timeout=20)

    out = run()
    assert out.returncode == 0, out.stderr
    assert json.loads(prefs.read_text())["keep"] == 1
    for profile in ("a/main", "b/main"):
        data = json.loads((root / profile / "Default" / "Preferences").read_text())
        assert data["profile"]["default_zoom_level"] < 0
    # A named profile is created ahead of the bridge's first spawn.
    assert run("a/new-agent").returncode == 0
    assert (root / "a" / "new-agent" / "Default" / "Preferences").exists()
    assert run("../etc").returncode != 0



# -- the lease (review focus 4) -------------------------------------------- #

def _as(conversation):
    return {"X-Claub-Conversation": conversation}


def test_a_second_conversation_waits_for_the_first_to_release(bridge):
    assert bridge.tool("a", "echo", headers=_as("c_one"))[0] == 200
    assert bridge.status("a")["main"]["lease"] == "c_one"
    with cf.ThreadPoolExecutor(1) as ex:
        t0 = time.monotonic()
        second = ex.submit(bridge.tool, "a", "echo", headers=_as("c_two"), timeout=90)
        time.sleep(1.0)
        assert not second.done(), "c_two waits while c_one holds the browser"
        # c_one can still call while it holds it.
        assert bridge.tool("a", "echo", headers=_as("c_one"))[0] == 200
        assert bridge.call("POST", "/release/main", "a", headers=_as("c_one")) == (200, {"status": "released"})
        assert second.result()[0] == 200
        assert 1.0 <= time.monotonic() - t0 < 10
    assert bridge.status("a")["main"]["lease"] == "c_two"
    # Only the holder releases.
    assert bridge.call("POST", "/release/main", "a", headers=_as("c_one")) == (200, {"status": "not-held"})


def test_a_call_that_waits_too_long_is_told_the_browser_is_busy(tmp_path):
    b = Bridge(tmp_path, extra={"lease_wait_s": 1})
    try:
        assert b.tool("a", "echo", headers=_as("c_one"))[0] == 200
        t0 = time.monotonic()
        code, body = b.tool("a", "echo", headers=_as("c_two"))
        assert code == 423 and "in use by another conversation" in body["error"]
        assert 1 <= time.monotonic() - t0 < 5
        # Another agent's browser is its own.
        assert b.tool("a", "echo", agent="other", headers=_as("c_two"))[0] == 200
    finally:
        b.stop()


def test_a_crashed_holder_loses_the_lease_once_it_goes_quiet(tmp_path):
    b = Bridge(tmp_path, extra={"lease_idle_s": 1.5})
    try:
        assert b.tool("a", "echo", headers=_as("c_crashed"))[0] == 200
        t0 = time.monotonic()
        assert b.tool("a", "echo", headers=_as("c_next"))[0] == 200
        assert 1.0 <= time.monotonic() - t0 < 1.5 + 5
        assert b.status("a")["main"]["lease"] == "c_next"
    finally:
        b.stop()


def test_a_holder_mid_call_keeps_the_lease(tmp_path):
    b = Bridge(tmp_path, extra={"lease_idle_s": 0.5, "lease_wait_s": 10})
    try:
        b.echo("a")  # the child is up
        with cf.ThreadPoolExecutor(1) as ex:
            slow = ex.submit(b.tool, "a", "sleep", {"seconds": 2}, headers=_as("c_slow"), timeout=60)
            time.sleep(1.0)  # past lease_idle_s, but its call is still running
            t0 = time.monotonic()
            assert b.tool("a", "echo", headers=_as("c_other"))[0] == 200
            assert slow.result()[0] == 200
            assert time.monotonic() - t0 >= 0.5, "c_other waited for the call to end"
    finally:
        b.stop()


def test_callers_without_the_header_share_the_legacy_lease(bridge):
    with cf.ThreadPoolExecutor(3) as ex:
        assert set(ex.map(lambda _: bridge.tool("a", "echo")[0], range(3))) == {200}
    assert bridge.status("a")["main"]["lease"] == "legacy"


def test_an_idle_browser_nobody_holds_is_closed_and_its_profile_kept(tmp_path):
    b = Bridge(tmp_path, extra={"idle_close_s": 1, "lease_idle_s": 0.5})
    try:
        pid = b.echo("a")["pid"]
        assert wait_until(lambda: b.status("a") == {}, timeout=10), b.log.read_text()
        assert wait_until(lambda: not alive(pid))
        assert (b.root / "a" / "main" / "argv.json").exists(), "the profile stays"
        assert b.echo("a")["pid"] != pid, "the next call starts it again"
    finally:
        b.stop()


@pytest.mark.parametrize("key", ["lease_idle_s", "lease_wait_s", "idle_close_s"])
def test_lease_times_must_be_positive(key):
    bridge_module = load_bridge()
    base = {"profiles_root": "/tmp/x", "sleight_mcp_command": ["x"], "instances": {"a": {"secret": "s"}}}
    assert getattr(bridge_module.load_config(base), "lease_idle") == 120.0
    with pytest.raises(bridge_module.ConfigError, match=key):
        bridge_module.load_config({**base, key: 0})


def test_a_release_during_the_holders_call_takes_effect_when_the_call_ends(tmp_path):
    """Review S2: a turn stopped mid browser call releases at once, but its call still drives the page."""
    b = Bridge(tmp_path, extra={"lease_idle_s": 120, "lease_wait_s": 10})
    try:
        b.echo("a")
        b.call("POST", "/release/main", "a", headers=_as("legacy"))
        with cf.ThreadPoolExecutor(1) as ex:
            slow = ex.submit(b.tool, "a", "sleep", {"seconds": 3}, headers=_as("c_slow"), timeout=60)
            time.sleep(0.5)
            assert b.call("POST", "/release/main", "a", headers=_as("c_slow")) == (200, {"status": "pending"})
            assert b.tool("a", "echo", headers=_as("c_other"))[0] == 200
            assert slow.done(), "c_other waited for c_slow's call to end"
            assert slow.result()[0] == 200
        assert b.status("a")["main"]["lease"] == "c_other"
    finally:
        b.stop()


def test_stop_leaves_a_browser_another_conversation_uses(bridge):
    """Review S3: an old config's stop hook, run when one conversation's process stops, must not
    close the browser a conversation holds or a call is using."""
    pid = bridge.tool("a", "echo", headers=_as("c_one"))[1]
    code, body = bridge.call("POST", "/stop/main", "a")
    assert code == 200 and body["status"] == "skipped" and "c_one" in body["reason"]
    assert bridge.status("a")["main"]["lease"] == "c_one" and bridge.status("a")["main"]["alive"]
    bridge.call("POST", "/release/main", "a", headers=_as("c_one"))
    # A legacy (old image's) call in flight keeps it open too.
    with cf.ThreadPoolExecutor(1) as ex:
        slow = ex.submit(bridge.tool, "a", "sleep", {"seconds": 2}, timeout=60)
        time.sleep(0.5)
        assert bridge.call("POST", "/stop/main", "a")[1]["status"] == "skipped"
        assert slow.result()[0] == 200
    # The legacy holder with nothing in flight: stopped as before.
    assert bridge.call("POST", "/stop/main", "a") == (200, {"status": "stopped"})
    assert pid


@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl is not installed")
def test_with_a_certificate_it_speaks_only_tls_to_those_who_know_it(tmp_path):
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
                    "-days", "2", "-subj", "/CN=mac-link", "-addext", "subjectAltName=DNS:mac-link,IP:127.0.0.1",
                    "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
    b = Bridge(tmp_path, extra={"tls_cert": str(cert), "tls_key": str(key)})
    try:
        ask = urllib.request.Request(f"https://127.0.0.1:{b.port}/status", headers={"X-Bridge-Secret": SECRETS["a"]})
        with urllib.request.urlopen(ask, context=ssl.create_default_context(cafile=str(cert)), timeout=10) as resp:
            assert resp.status == 200 and json.load(resp) == {}
        with pytest.raises(OSError):  # a client that does not know the certificate
            urllib.request.urlopen(ask, context=ssl.create_default_context(), timeout=10)
        with pytest.raises((OSError, http.client.HTTPException)):  # plain HTTP
            urllib.request.urlopen(f"http://127.0.0.1:{b.port}/status", timeout=10)
    finally:
        b.stop()
