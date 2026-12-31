#!/usr/bin/env python3
"""Playwright bridge: the one authenticated entry point to the host's browsers.

Every request carries `X-Bridge-Secret`; the secret selects the Claub
instance, so an instance can reach, stop and list only its own agents'
browsers. For an agent of that instance the bridge spawns a `sleight-mcp`
child on demand (on a free loopback port, with the profile
`{profiles_root}/{instance}/{agent}` and a fresh random SLEIGHT_TOKEN in
its environment) and forwards plain HTTP+JSON to it:

    GET  /tools/{agent}     -> child GET /tools
    POST /call/{agent}      -> child POST /call   (600 s, never retried; under the lease)
    POST /release/{agent}   the caller's conversation gives up the lease (after its calls)
    POST /stop/{agent}      SIGTERM, 5 s, then SIGKILL; skipped while a conversation uses it
    GET  /status            the caller's instance only

The lease: one conversation drives a profile at a time. A call's
`X-Claub-Conversation` names the conversation (a caller without one is the
holder `legacy`); the first caller holds the lease until it releases it, or
until `lease_idle_s` (120 s) pass without a call from it. Another
conversation's call waits up to `lease_wait_s` (60 s), then gets 423 and a
message to try again shortly. A browser nobody holds is closed after
`idle_close_s` (30 min) without calls; its profile, and so its logins, stay.

No MCP crosses the network: the MCP server agents talk to runs in their
container and calls these routes. Standard library only, so the launchd
job needs no virtualenv. See README.md.

Limits: connections from addresses outside `allowed_clients` get 403
before the secret is looked at; a request must arrive within 30 s; at most
64 connections at once (more get 503); at most `max_browsers_per_instance`
children per instance (more get 429). Each child holds a pipe on its stdin
and exits when it closes, so children die with the bridge, even on
SIGKILL; at startup the bridge also reaps any process left using its
profiles root.
"""
from __future__ import annotations

import argparse
import contextlib
import hmac
import http.client
import ipaddress
import json
import logging
import os
import re
import secrets
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

log = logging.getLogger("playwright-bridge")

NAME_RE = re.compile(r"[A-Za-z0-9_-]+")
CONFIG_KEYS = {"listen_host", "listen_port", "profiles_root", "sleight_mcp_command", "instances",
               "allowed_clients", "max_browsers_per_instance", "lease_idle_s", "lease_wait_s",
               "idle_close_s", "tls_cert", "tls_key"}
DEFAULT_CLIENTS = ("127.0.0.1", "::1")
DEFAULT_MAX_BROWSERS = 32
SPAWN_TIMEOUT = 15.0   # seconds for a new child to answer GET /tools
PROBE_TIMEOUT = 2.0    # one readiness probe
STOP_GRACE = 5.0       # SIGTERM, then SIGKILL
REAP_GRACE = 3.0       # stale processes at startup: SIGTERM, then SIGKILL
CALL_TIMEOUT = 600.0   # browser_wait_for and friends can take minutes
RECV_TIMEOUT = 30.0    # for a client's whole request to arrive
MAX_CONNECTIONS = 64
MAX_BODY = 128 * 1024 * 1024  # uploads arrive base64 in the call body (50 MiB cap upstream)
LEASE_IDLE = 120.0     # a holder that makes no call this long loses its lease
LEASE_WAIT = 60.0      # another conversation's call waits this long for the lease
IDLE_CLOSE = 1800.0    # a browser nobody holds is closed after this long without calls
LEGACY_HOLDER = "legacy"  # a caller that names no conversation (an image from before leases)
BUSY = "the browser is in use by another conversation; try again shortly"


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Config:
    listen_host: str
    listen_port: int
    profiles_root: str
    command: tuple[str, ...]
    secrets: dict[str, bytes]  # instance -> secret
    allowed: tuple = tuple(ipaddress.ip_network(c) for c in DEFAULT_CLIENTS)
    max_browsers: int = DEFAULT_MAX_BROWSERS
    lease_idle: float = LEASE_IDLE
    lease_wait: float = LEASE_WAIT
    idle_close: float = IDLE_CLOSE
    tls: ssl.SSLContext | None = None


def load_config(raw: object) -> Config:
    """Validate the bridge config. Messages name instances, never secrets."""
    if not isinstance(raw, dict):
        raise ConfigError("the config must be a JSON object")
    unknown = set(raw) - CONFIG_KEYS
    if unknown:
        raise ConfigError(f"unknown keys: {sorted(unknown)}")
    host = raw.get("listen_host", "127.0.0.1")
    port = raw.get("listen_port", 9500)
    if not isinstance(host, str) or not host:
        raise ConfigError("listen_host must be a non-empty string")
    if type(port) is not int or not 0 < port < 65536:
        raise ConfigError("listen_port must be an integer from 1 to 65535")
    root = raw.get("profiles_root")
    if not isinstance(root, str) or not os.path.isabs(root):
        raise ConfigError("profiles_root must be an absolute path")
    command = raw.get("sleight_mcp_command")
    if (not isinstance(command, list) or not command
            or not all(isinstance(a, str) and a for a in command)):
        raise ConfigError("sleight_mcp_command must be a non-empty list of strings")
    instances = raw.get("instances")
    if not isinstance(instances, dict) or not instances:
        raise ConfigError("instances must be a non-empty object")
    found: dict[str, bytes] = {}
    for name, inst in instances.items():
        if not NAME_RE.fullmatch(name):
            raise ConfigError(f"invalid instance name: {name!r}")
        if not isinstance(inst, dict) or set(inst) != {"secret"}:
            raise ConfigError(f"instance {name}: expected exactly one key, secret")
        secret = inst["secret"]
        if not isinstance(secret, str) or not secret.strip():
            raise ConfigError(f"instance {name}: secret must be a non-empty string")
        for other, known in found.items():
            if hmac.compare_digest(known, secret.encode()):
                raise ConfigError(f"instance {name}: secret is the same as instance {other}'s")
        found[name] = secret.encode()
    clients = raw.get("allowed_clients", list(DEFAULT_CLIENTS))
    if not isinstance(clients, list) or not clients:
        raise ConfigError("allowed_clients must be a non-empty list of IP addresses "
                          "or CIDR networks")
    allowed = []
    for entry in clients:
        if not isinstance(entry, str):
            raise ConfigError(f"allowed_clients: {entry!r} is not a string")
        try:
            allowed.append(ipaddress.ip_network(entry))
        except ValueError as e:
            raise ConfigError(f"allowed_clients: {entry!r} is not an IP address or "
                              f"network ({e})") from None
    cap = raw.get("max_browsers_per_instance", DEFAULT_MAX_BROWSERS)
    if type(cap) is not int or cap < 1:
        raise ConfigError("max_browsers_per_instance must be a positive integer")
    times = {}
    for key, default in (("lease_idle_s", LEASE_IDLE), ("lease_wait_s", LEASE_WAIT),
                         ("idle_close_s", IDLE_CLOSE)):
        value = raw.get(key, default)
        if type(value) not in (int, float) or value <= 0:
            raise ConfigError(f"{key} must be a positive number of seconds")
        times[key] = float(value)
    tls = load_tls(raw.get("tls_cert"), raw.get("tls_key"))
    if tls is None and not is_loopback(host):
        raise ConfigError("a listen_host beyond loopback needs tls_cert and tls_key: passwords cross that network")
    return Config(host, port, os.path.normpath(root), tuple(command), found,
                  tuple(allowed), cap, times["lease_idle_s"], times["lease_wait_s"],
                  times["idle_close_s"], tls)


def is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def load_tls(cert: object, key: object) -> ssl.SSLContext | None:
    """The TLS side of the config: both PEM paths, or neither (plain HTTP, for loopback)."""
    if cert is None and key is None:
        return None
    if not all(isinstance(p, str) and os.path.isabs(p) for p in (cert, key)):
        raise ConfigError("tls_cert and tls_key must both be absolute paths")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    # 1.2 too: macOS's own Python (LibreSSL) has no 1.3. Ephemeral keys and AEAD only, as 1.3 has.
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.set_ciphers("ECDHE+AESGCM")
    try:
        context.load_cert_chain(cert, key)
    except OSError as e:  # ssl.SSLError is one
        raise ConfigError(f"tls_cert and tls_key do not load: {type(e).__name__}") from None
    return context


def client_allowed(cfg: Config, host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return any(ip in net for net in cfg.allowed)


def _ps() -> list[tuple[int, str]]:
    out = subprocess.run(["ps", "-A", "-ww", "-o", "pid=,command="], capture_output=True,
                         text=True, timeout=5, check=True).stdout
    rows = []
    for line in out.splitlines():
        pid, _, command = line.strip().partition(" ")
        if pid.isdigit():
            rows.append((int(pid), command))
    return rows


def stale_processes(profiles_root: str) -> list[tuple[int, str]]:
    """Processes using a profile below this root: sleight-mcp children and
    their Chrome, left by an earlier bridge that died without stopping them.
    Only this exact root matches (`<root>/` follows the flag)."""
    root = profiles_root.rstrip("/") + "/"
    needles = (f"--user-data-dir={root}", f"--user-data-dir {root}")
    me = os.getpid()
    return [(pid, cmd) for pid, cmd in _ps()
            if pid != me and any(n in cmd for n in needles)]


def reap_stale(profiles_root: str) -> None:
    """SIGTERM every stale process of this root, wait briefly, SIGKILL the
    rest. They hold profile locks the next spawn would trip over."""
    try:
        found = stale_processes(profiles_root)
    except (subprocess.SubprocessError, OSError) as e:
        log.error("startup: could not look for stale browser processes: %s", e)
        return
    pids = set()
    for pid, command in found:
        log.warning("startup: reaping stale browser process pid=%d: %s", pid, command[:300])
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGTERM)
            pids.add(pid)
    deadline = time.monotonic() + REAP_GRACE
    while pids and time.monotonic() < deadline:
        time.sleep(0.2)
        with contextlib.suppress(subprocess.SubprocessError, OSError):
            pids &= {pid for pid, _ in stale_processes(profiles_root)}
    for pid in pids:
        log.warning("startup: pid=%d ignored SIGTERM; killing it", pid)
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)


class Unavailable(Exception):
    """Answer the request with this HTTP status and error message."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class Refused(Exception):
    """The child's port refused the connection: the request never got there."""


@dataclass
class Child:
    proc: subprocess.Popen
    port: int
    token: str


@dataclass
class Lease:
    """Who drives one profile's browser (see the module docstring)."""
    holder: str | None = None
    calls: int = 0      # the holder's calls in flight
    releasing: bool = False  # the holder released it during a call: freed when its calls end
    last: float = 0.0   # when the holder last started or finished a call
    used: float = 0.0   # when anyone last called, for the idle close

    def free(self, now: float, idle: float) -> bool:
        """Nobody holds it, or its holder has gone `idle` seconds without a call."""
        return self.holder is None or (self.calls == 0 and now - self.last >= idle)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


class Browsers:
    """The sleight-mcp children, keyed by (instance, agent).

    `_guard` protects the maps; a per-agent lock serializes spawn and stop
    of one agent. Lock entries are counted and dropped once no request
    holds them and the agent has no child, so the map stays as small as the
    set of running browsers."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.children: dict[tuple[str, str], Child] = {}
        self._locks: dict[tuple[str, str], list] = {}  # key -> [Lock, users]
        self._guard = threading.Lock()
        self._starting: set[subprocess.Popen] = set()  # spawned, not yet in children
        self._pending: dict[str, int] = {}  # instance -> spawns in progress
        self._closing = False
        self.leases: dict[tuple[str, str], Lease] = {}
        self._lease_changed = threading.Condition(self._guard)

    def profile_dir(self, instance: str, agent: str) -> str:
        return os.path.join(self.cfg.profiles_root, instance, agent)

    @contextlib.contextmanager
    def _locked(self, key: tuple[str, str]):
        with self._guard:
            entry = self._locks.setdefault(key, [threading.Lock(), 0])
            entry[1] += 1
        try:
            with entry[0]:
                yield
        finally:
            with self._guard:
                entry[1] -= 1
                if entry[1] == 0 and key not in self.children:
                    del self._locks[key]

    def _reserve(self, instance: str) -> None:
        """Count a spawn against the instance's allowance (under _guard)."""
        if self._closing:
            raise Unavailable(503, "the bridge is shutting down")
        live = sum(1 for (inst, _), c in self.children.items()
                   if inst == instance and c.proc.poll() is None)
        cap = self.cfg.max_browsers
        if live + self._pending.get(instance, 0) >= cap:
            raise Unavailable(429, f"instance {instance} already has {cap} browser servers "
                                   "running or starting (max_browsers_per_instance); "
                                   "stop one first")
        self._pending[instance] = self._pending.get(instance, 0) + 1

    def _unreserve(self, instance: str) -> None:
        left = self._pending[instance] - 1
        if left:
            self._pending[instance] = left
        else:
            del self._pending[instance]

    def ensure(self, instance: str, agent: str) -> Child:
        key = (instance, agent)
        with self._locked(key):
            with self._guard:
                child = self.children.get(key)
            if child is not None:
                if child.proc.poll() is None and listening(child.port):
                    return child
                log.warning("%s/%s: browser server pid=%d is gone; respawning",
                            instance, agent, child.proc.pid)
                self._terminate(child)
                with self._guard:
                    self.children.pop(key, None)
            with self._guard:
                self._reserve(instance)
            try:
                child = self._spawn(instance, agent)
            except BaseException:
                with self._guard:
                    self._unreserve(instance)
                raise
            with self._guard:
                self._unreserve(instance)
                self._starting.discard(child.proc)
                closing = self._closing
                if not closing:
                    self.children[key] = child
            if closing:  # stop_all ran meanwhile; it had this child in _starting
                self._terminate(child)
                raise Unavailable(503, "the bridge is shutting down")
            return child

    def _spawn(self, instance: str, agent: str) -> Child:
        """Start a child and wait until GET /tools with its token answers 200.
        On success its process is still in _starting; ensure() moves it."""
        port, token = free_port(), secrets.token_urlsafe(32)
        profile = self.profile_dir(instance, agent)
        os.makedirs(profile, exist_ok=True)
        # The child's plain HTTP+JSON front, files inline (the agent's files
        # stay in its container) and exit when our stdin pipe closes.
        cmd = [*self.cfg.command, "--http", "json", "--files", "inline",
               "--exit-on-stdin-eof", "--host", "127.0.0.1", "--port", str(port),
               "--user-data-dir", profile]
        with self._guard:  # stop_all either sees this process or ran before it
            if self._closing:
                raise Unavailable(503, "the bridge is shutting down")
            # stdin is a pipe only the bridge holds: when the bridge dies,
            # even by SIGKILL, the child reads EOF and exits.
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                    env={**os.environ, "SLEIGHT_TOKEN": token},
                                    start_new_session=True)
            self._starting.add(proc)
        child = Child(proc, port, token)
        try:
            deadline = time.monotonic() + SPAWN_TIMEOUT
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise Unavailable(502, f"the browser server exited (code {proc.returncode})")
                ready = self._probe(child)
                if ready:
                    log.info("%s/%s: started pid=%d port=%d", instance, agent, proc.pid, port)
                    return child
                if ready is False:
                    log.warning("%s/%s: another process answers on port %d",
                                instance, agent, port)
                    raise Unavailable(502, "another process answers on the browser "
                                           "server's port; try again")
                time.sleep(0.1)
            log.warning("%s/%s: not ready within %.0f s", instance, agent, SPAWN_TIMEOUT)
            raise Unavailable(504, f"the browser server did not start within "
                                   f"{SPAWN_TIMEOUT:.0f} s")
        except BaseException:
            self._terminate(child)
            with self._guard:
                self._starting.discard(proc)
            raise

    def _probe(self, child: Child) -> bool | None:
        """True: the child answers GET /tools with its token. False: something
        else answers on its port. None: nothing answers yet."""
        try:
            status, _, _ = self._forward(child, "GET", "/tools", None, PROBE_TIMEOUT)
        except (Refused, Unavailable):
            return None
        return status == 200

    @staticmethod
    def _terminate(child: Child) -> None:
        try:
            if child.proc.poll() is not None:
                return
            child.proc.terminate()  # sleight-mcp quits Chrome cleanly on SIGTERM
            try:
                child.proc.wait(timeout=STOP_GRACE)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(child.proc.pid, signal.SIGKILL)  # its own session
                except ProcessLookupError:
                    pass
                child.proc.wait(timeout=5)
        finally:
            if child.proc.stdin is not None:
                with contextlib.suppress(OSError):
                    child.proc.stdin.close()

    # -- the lease ------------------------------------------------------ #

    def acquire(self, instance: str, agent: str, holder: str) -> None:
        """Wait until *holder* holds the profile's lease and count its call;
        423 after `lease_wait` seconds of another conversation holding it."""
        key = (instance, agent)
        deadline = time.monotonic() + self.cfg.lease_wait
        with self._lease_changed:
            while True:
                lease = self.leases.setdefault(key, Lease())
                now = time.monotonic()
                if lease.holder == holder or lease.free(now, self.cfg.lease_idle):
                    if lease.holder not in (None, holder):
                        log.info("%s/%s: lease of %s lapsed; %s takes it",
                                 instance, agent, lease.holder, holder)
                        lease.calls = 0
                    lease.holder, lease.releasing = holder, False
                    lease.calls += 1
                    lease.last = lease.used = now
                    return
                left = deadline - now
                if left <= 0:
                    log.info("%s/%s: %s waited %.0f s; %s holds the lease",
                             instance, agent, holder, self.cfg.lease_wait, lease.holder)
                    raise Unavailable(423, BUSY)
                # Woken by a release or a finished call; else when the holder's lease lapses.
                lapse = lease.last + self.cfg.lease_idle - now if lease.calls == 0 else left
                self._lease_changed.wait(timeout=max(0.05, min(left, lapse)))

    def finish(self, instance: str, agent: str, holder: str) -> None:
        """The holder's call is over (answered or failed)."""
        with self._lease_changed:
            lease = self.leases.get((instance, agent))
            if lease is not None:
                lease.used = time.monotonic()
                if lease.holder == holder and lease.calls:
                    lease.calls -= 1
                    lease.last = lease.used
                    if lease.calls == 0 and lease.releasing:
                        lease.holder, lease.releasing = None, False
                        log.info("%s/%s: %s's release took effect", instance, agent, holder)
            self._lease_changed.notify_all()

    def release(self, instance: str, agent: str, holder: str) -> str:
        """*holder* gives up the lease (its turn ended, or its process stopped).

        While its calls are still running at the browser (a stopped turn's
        long wait), the release is pending and takes effect when the last
        one ends, so no other conversation drives the page meanwhile.
        """
        with self._lease_changed:
            lease = self.leases.get((instance, agent))
            if lease is None or lease.holder != holder:
                return "not-held"
            if lease.calls:
                lease.releasing = True
                log.info("%s/%s: %s released the lease; pending its %d call(s)",
                         instance, agent, holder, lease.calls)
                return "pending"
            lease.holder = None
            self._lease_changed.notify_all()
        log.info("%s/%s: %s released the lease", instance, agent, holder)
        return "released"

    def idle(self, now: float) -> list[tuple[str, str]]:
        """Browsers nobody holds that have had no call for `idle_close` seconds."""
        with self._guard:
            keys = list(self.children)
            leases = dict(self.leases)
        return [key for key in keys
                if (lease := leases.get(key)) is not None and lease.free(now, self.cfg.lease_idle)
                and now - lease.used >= self.cfg.idle_close]

    def close_idle(self) -> None:
        """Stop every browser `idle` names; its profile stays, with its logins."""
        for instance, agent in self.idle(time.monotonic()):
            if (instance, agent) not in self.idle(time.monotonic()):
                continue  # a call came in meanwhile
            log.info("%s/%s: closing the browser after %.0f s without calls",
                     instance, agent, self.cfg.idle_close)
            self.stop(instance, agent)

    def stop_requested(self, instance: str, agent: str) -> dict:
        """`POST /stop`: close the browser, unless a conversation is using it.

        Skipped while a call is in flight or a conversation other than
        `legacy` holds the lease: an old config's stop hook, run when any
        one conversation's process stops, must not close the browser under
        another. An old image (the `legacy` holder) idle in between stops
        it as before.
        """
        with self._guard:
            lease = self.leases.get((instance, agent))
            now = time.monotonic()
            busy = lease is not None and (
                lease.calls > 0
                or (lease.holder not in (None, LEGACY_HOLDER) and not lease.free(now, self.cfg.lease_idle)))
            holder = lease.holder if lease else None
        if busy:
            log.info("%s/%s: stop skipped: in use by %s", instance, agent, holder)
            return {"status": "skipped", "reason": f"the browser is in use by conversation {holder}"}
        return {"status": self.stop(instance, agent)}

    def stop(self, instance: str, agent: str) -> str:
        key = (instance, agent)
        with self._locked(key):
            with self._guard:
                self.leases.pop(key, None)
                child = self.children.pop(key, None)
            if child is None:
                return "not-running"
            if child.proc.poll() is not None:
                self._terminate(child)  # closes its pipe
                return "already-exited"
            self._terminate(child)
            log.info("%s/%s: stopped pid=%d", instance, agent, child.proc.pid)
            return "stopped"

    def stop_all(self) -> None:
        """Stop every child, including ones still starting; no new spawn
        starts after this (ensure answers 503)."""
        with self._guard:
            self._closing = True
            procs = [c.proc for c in self.children.values()] + list(self._starting)
            self.children.clear()
        for proc in procs:
            if proc.poll() is None:
                proc.terminate()
        deadline = time.monotonic() + STOP_GRACE
        for proc in procs:
            try:
                proc.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if proc.stdin is not None:
                with contextlib.suppress(OSError):
                    proc.stdin.close()

    def status(self, instance: str) -> dict:
        with self._guard:
            children = list(self.children.items())
            leases = dict(self.leases)
        now = time.monotonic()

        def holder(key):
            lease = leases.get(key)
            return None if lease is None or lease.free(now, self.cfg.lease_idle) else lease.holder

        return {agent: {"pid": c.proc.pid, "port": c.port,
                        "alive": c.proc.poll() is None and listening(c.port),
                        "lease": holder((inst, agent))}
                for (inst, agent), c in children if inst == instance}

    def request(self, instance: str, agent: str, method: str, path: str,
                body: bytes | None) -> tuple[int, bytes, str]:
        """Forward to the agent's child, spawning it if needed. A child that
        died after the liveness check refuses the connection; the request
        never reached it, so it goes once more to a new child. Any other
        transport failure may have reached the tool, so a call is not resent
        (that call fails; the next one gets a new child). GET /tools is
        idempotent and is retried once on any transport failure."""
        with self._guard:  # any request counts against the idle close
            self.leases.setdefault((instance, agent), Lease()).used = time.monotonic()
        for attempt in (1, 2):
            child = self.ensure(instance, agent)
            try:
                return self._forward(child, method, path, body)
            except Refused:
                log.warning("%s/%s: browser server pid=%d refused the connection",
                            instance, agent, child.proc.pid)
                key = (instance, agent)
                with self._locked(key):
                    with self._guard:
                        current = self.children.get(key) is child
                        if current:
                            del self.children[key]
                    if current:
                        self._terminate(child)
            except Unavailable as e:
                if not (method == "GET" and e.status == 502 and attempt == 1):
                    raise
        raise Unavailable(502, "the browser server refused the connection")

    def _forward(self, child: Child, method: str, path: str, body: bytes | None,
                 timeout: float = CALL_TIMEOUT) -> tuple[int, bytes, str]:
        conn = http.client.HTTPConnection("127.0.0.1", child.port, timeout=timeout)
        try:
            conn.connect()
        except ConnectionRefusedError:
            raise Refused() from None
        except OSError as e:
            raise Unavailable(502, f"the browser server failed: {type(e).__name__}")
        try:
            headers = {"X-Child-Token": child.token}  # Host: 127.0.0.1:{port}
            if body is not None:
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            return (resp.status, resp.read(),
                    resp.getheader("Content-Type", "application/json"))
        except socket.timeout:
            raise Unavailable(504, f"the browser call took longer than {timeout:.0f} s")
        except (OSError, http.client.HTTPException) as e:
            raise Unavailable(502, f"the browser server failed: {type(e).__name__}")
        finally:
            conn.close()


class Handler(BaseHTTPRequestHandler):
    browsers: Browsers  # set in main()
    server_version = "playwright-bridge"
    sys_version = ""
    # Per socket operation (StreamRequestHandler.setup). The whole request
    # must also arrive within RECV_TIMEOUT (handle_one_request). Neither
    # applies while a call is forwarded: the client socket is idle then.
    timeout = RECV_TIMEOUT

    def handle_one_request(self) -> None:
        self._timer = threading.Timer(RECV_TIMEOUT, self._expire)
        self._timer.daemon = True
        self._timer.start()
        try:
            super().handle_one_request()
        finally:
            self._timer.cancel()

    def _expire(self) -> None:
        with contextlib.suppress(OSError):
            self.connection.shutdown(socket.SHUT_RDWR)

    def _received(self) -> None:
        """The request is in; what follows (a forwarded call) may take long."""
        self._timer.cancel()

    def _send(self, status: int, body: bytes | dict,
              content_type: str = "application/json") -> None:
        data = json.dumps(body).encode() if isinstance(body, dict) else body
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        self._status = status

    def _instance(self) -> str | None:
        given = self.headers.get("X-Bridge-Secret", "").encode()
        match = None
        for name, secret in self.browsers.cfg.secrets.items():  # compare all, constant time
            if hmac.compare_digest(given, secret):
                match = name
        return match if given else None

    def _handle(self) -> None:
        self._status = 0
        route = urlsplit(self.path).path
        client = self.client_address[0]
        if not client_allowed(self.browsers.cfg, client):
            self.close_connection = True
            self._send(403, {"error": "forbidden"})
            log.info("- %s %s 403 (client %s is not in allowed_clients)",
                     self.command, route, client)
            return
        if not (self.command == "POST" and route.startswith("/call/")):
            self._received()  # no body to wait for
        instance = self._instance()
        if instance is None:
            self._send(401, {"error": "unauthorized"})
            log.info("- %s %s 401", self.command, route)
            return
        try:
            self._route(instance, route)
        except Unavailable as e:
            self._send(e.status, {"error": str(e)})
        finally:
            log.info("%s %s %s %s", instance, self.command, route, self._status)

    def _route(self, instance: str, route: str) -> None:
        parts = route.split("/")
        if route == "/status" and self.command == "GET":
            return self._send(200, self.browsers.status(instance))
        if len(parts) != 3 or parts[0] or not NAME_RE.fullmatch(parts[2]):
            return self._send(404, {"error": "not found"})
        action, agent = parts[1], parts[2]
        b = self.browsers
        if (action, self.command) == ("tools", "GET"):
            self._send(*b.request(instance, agent, "GET", "/tools", None))
        elif (action, self.command) == ("call", "POST"):
            body = self._body()
            if body is None:
                return
            holder = self._holder()
            b.acquire(instance, agent, holder)
            try:
                self._send(*b.request(instance, agent, "POST", "/call", body))
            finally:
                b.finish(instance, agent, holder)
        elif (action, self.command) == ("release", "POST"):
            self._send(200, {"status": b.release(instance, agent, self._holder())})
        elif (action, self.command) == ("stop", "POST"):
            self._send(200, b.stop_requested(instance, agent))
        else:
            self._send(404, {"error": "not found"})

    def _holder(self) -> str:
        """The calling conversation, from `X-Claub-Conversation`; `legacy` without one."""
        given = self.headers.get("X-Claub-Conversation", "").strip()
        return given if NAME_RE.fullmatch(given) else LEGACY_HOLDER

    def _body(self) -> bytes | None:
        """The request body, or None once the request has been answered
        (400 malformed Content-Length, 413 too large) or the client left.
        Nothing is read before the length is known to fit."""
        given = self.headers.get("Content-Length")
        length = 0
        if given is not None:
            given = given.strip()
            if not (given.isascii() and given.isdigit()):
                self.close_connection = True
                self._send(400, {"error": "malformed Content-Length"})
                return None
            length = int(given) if len(given) <= 12 else MAX_BODY + 1
        if length > MAX_BODY:
            self.close_connection = True
            self._send(413, {"error": "request body too large"})
            return None
        body = self.rfile.read(length)
        if len(body) < length:  # the client left or took too long
            self.close_connection = True
            return None
        self._received()
        return body

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _handle


class BridgeServer(ThreadingHTTPServer):
    """At most MAX_CONNECTIONS connections are served at once; more get a
    quick 503 from the accepting thread, without a handler thread."""
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, address, handler, tls: ssl.SSLContext | None = None):
        self._tls = tls
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        super().__init__(address, handler)

    def process_request(self, request, client_address) -> None:
        if not self._slots.acquire(blocking=False):
            self._refuse(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def finish_request(self, request, client_address) -> None:
        """In the connection's own thread, so a slow handshake holds up nobody else."""
        if self._tls is None:
            super().finish_request(request, client_address)
            return
        request.settimeout(RECV_TIMEOUT)
        try:
            secure = self._tls.wrap_socket(request, server_side=True)
        except OSError as e:  # plain HTTP, another trust root, or a client that left
            log.info("TLS handshake failed: %s", type(e).__name__)
            return
        try:
            super().finish_request(secure, client_address)
        finally:
            self.shutdown_request(secure)

    def _refuse(self, request) -> None:
        body = b'{"error": "too many connections"}'
        try:
            request.settimeout(0.5)
            request.sendall(b"HTTP/1.1 503 Service Unavailable\r\n"
                            b"Content-Type: application/json\r\n"
                            b"Content-Length: %d\r\nConnection: close\r\n\r\n%s"
                            % (len(body), body))
            request.shutdown(socket.SHUT_WR)
            # Take in what the client sent so closing does not reset the
            # connection before it reads the answer.
            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline and request.recv(65536):
                pass
        except OSError:
            pass
        finally:
            request.close()
        log.warning("refused a connection: %d already open", MAX_CONNECTIONS)

    def log_message(self, fmt: str, *args) -> None:
        pass  # _handle logs instance, route and status; never headers


def main() -> None:
    ap = argparse.ArgumentParser(description="Claub's Playwright bridge")
    ap.add_argument("--config", required=True, help="path to the bridge config JSON")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        with open(args.config, encoding="utf-8") as f:
            raw = json.load(f)
        cfg = load_config(raw)
    except (OSError, ValueError) as e:  # ConfigError and JSON errors are ValueErrors
        log.error("invalid config %s: %s", args.config, e)
        sys.exit(2)

    Handler.browsers = browsers = Browsers(cfg)
    try:  # bind first: a bridge already running keeps its port and children
        server = BridgeServer((cfg.listen_host, cfg.listen_port), Handler, cfg.tls)
    except OSError as e:
        log.error("cannot listen on %s:%d: %s", cfg.listen_host, cfg.listen_port, e)
        sys.exit(1)
    reap_stale(cfg.profiles_root)

    def shutdown(*_args) -> None:
        log.info("shutdown: stopping %d browser servers", len(browsers.children))
        browsers.stop_all()
        sys.exit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    def close_idle_browsers() -> None:
        while True:
            time.sleep(min(60.0, browsers.cfg.idle_close / 4))
            try:
                browsers.close_idle()
            except Exception:
                log.exception("closing idle browsers failed")

    threading.Thread(target=close_idle_browsers, name="idle-close", daemon=True).start()
    log.info("bridge listening on %s:%d for instances %s; clients %s", cfg.listen_host,
             cfg.listen_port, ", ".join(sorted(cfg.secrets)),
             ", ".join(str(n) for n in cfg.allowed))
    server.serve_forever()


if __name__ == "__main__":
    main()
