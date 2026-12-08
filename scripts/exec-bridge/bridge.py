#!/usr/bin/env python3
"""Exec bridge daemon.

Runs commands inside a throwaway `claub-exec` container per request, mounting
only the calling instance's workspace and, read-only, its Discord attachments.
Mirrors scripts/playwright-bridge/. The
Docker socket never enters the bot container — this daemon holds that authority
on the host, gated by a per-instance secret.

One bridge serves every Claub instance on the host. The request's secret picks
the instance, and with it the workspace root, so agents of different
instances never reach each other's workspace. Every request names the
conversation's top-level topic folder (`top`, `topics/<folder>`), where the
job starts and whose venv it uses.

Every job, /exec or /install, gets its own throwaway firewall container: a
fresh LAN-blocked network namespace that the bridge verifies before the job
starts and removes when it ends. Jobs never share localhost, so they can run
concurrently.
/exec accepts a command plus optional cwd/env/path_prepend and reports the
shell's final directory as `pwd`; /install accepts package names and builds
its own argv.
Network policy is host-owned and cannot be selected in a request payload.
"""
from __future__ import annotations

import argparse
import hmac
import json
import logging
import secrets
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import os
from helpers import (
    JOB_WORKSPACE,
    SANDBOX_LABEL,
    build_docker_argv,
    build_install_command,
    build_network_argv,
    cap_stream,
    clamp_timeout,
    extract_pwd,
    instance_for_secret,
    load_instances,
    validate_cwd,
    validate_env,
    validate_label,
    validate_path_prepend,
    validate_timeout,
    validate_top,
)

log = logging.getLogger("exec-bridge")

CONFIG: dict = {}
INSTANCES: dict[str, dict] = {}
SEM = threading.Semaphore(1)
MAX_CONCURRENT_CAP = 4
RUNNING: dict[str, int] = {}
RUNNING_LOCK = threading.Lock()
STREAM_CAP = 1024 * 1024  # 1 MiB per stream — hard ceiling against OOM


def _read_capped(pipe, limit: int) -> tuple[bytes, bool]:
    def chunks():
        while True:
            data = pipe.read(65536)
            if not data:
                return
            yield data
    return cap_stream(chunks(), limit)


def run_container(argv: list[str], name: str, exec_timeout: int, docker_bin: str) -> dict:
    """Run the container, streaming output under a byte cap; kill on timeout."""
    start = time.monotonic()
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out_holder: dict = {}

    def reader(pipe, key):
        out_holder[key] = _read_capped(pipe, STREAM_CAP)

    t_out = threading.Thread(target=reader, args=(proc.stdout, "out"))
    t_err = threading.Thread(target=reader, args=(proc.stderr, "err"))
    t_out.start(); t_err.start()

    timed_out = False
    try:
        proc.wait(timeout=exec_timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        # Kill the CONTAINER, not just the docker CLI: `docker rm -f` on the name.
        subprocess.run([docker_bin, "rm", "-f", name],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    t_out.join(); t_err.join()
    stdout, out_trunc = out_holder.get("out", (b"", False))
    stderr, err_trunc = out_holder.get("err", (b"", False))
    return {
        "exit_code": proc.returncode,
        "stdout": stdout.decode(errors="replace"),
        "stdout_truncated": out_trunc,
        "stderr": stderr.decode(errors="replace"),
        "stderr_truncated": err_trunc,
        "timed_out": timed_out,
        "duration_s": round(time.monotonic() - start, 2),
    }


def remove_container(ref: str) -> None:
    subprocess.run([CONFIG.get("docker_bin", "docker"), "rm", "-f", ref],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)


def start_job_network(name: str) -> tuple[str, str]:
    """Start a job's firewall container and wait until its rules are verified.

    Returns (container ID, network namespace). The caller removes the
    container. On failure the container is removed here and ValueError raised.
    """
    import re
    docker = CONFIG.get("docker_bin", "docker")
    cid = subprocess.check_output(build_network_argv(name, CONFIG), text=True,
                                  stderr=subprocess.DEVNULL, timeout=30).strip()
    if not re.fullmatch(r"[0-9a-f]{64}", cid):
        remove_container(name)
        raise ValueError("network container did not start")
    deadline = time.monotonic() + float(CONFIG.get("network_ready_timeout", 15))
    while True:
        # The rules themselves, not a health status: lanblock check compares
        # the live ruleset to the hash it recorded once setup finished.
        probe = subprocess.run(
            [docker, "exec", cid, "sh", "-c",
             "/usr/local/bin/lanblock check && readlink /proc/self/ns/net"],
            capture_output=True, text=True, timeout=10)
        namespace = probe.stdout.strip()
        if probe.returncode == 0 and re.fullmatch(r"net:\[[0-9]+\]", namespace):
            return cid, namespace
        if time.monotonic() >= deadline:
            remove_container(cid)
            raise ValueError("firewall did not become ready")
        time.sleep(0.1)


def topic_folders(workspace_root: str, top: str) -> list[str]:
    """The ``<folder>/.git`` and ``<folder>/.claude`` that exist, checked: *top* is a topic folder,
    and no link anywhere on the way.

    Docker resolves a symlinked bind source on the host, so a link as the
    workspace, as ``topics/``, as a topic folder or as its ``.git`` or
    ``.claude`` would mount whatever it names; each is refused (ValueError).
    """
    root = Path(workspace_root)
    topics = root / "topics"
    for path in (root, topics):
        if path.is_symlink() or not path.is_dir():
            raise ValueError(f"{path.name or path} is not a directory")
    folders, protected = [], []
    for entry in os.scandir(topics):
        if entry.is_symlink():
            raise ValueError(f"topics/{entry.name} is a symlink")
        if not entry.is_dir(follow_symlinks=False):
            continue
        for sub in (".git", ".claude"):
            if os.path.islink(os.path.join(entry.path, sub)):
                raise ValueError(f"topics/{entry.name}/{sub} is a symlink")
            if os.path.lexists(os.path.join(entry.path, sub)):
                protected.append(f"{entry.name}/{sub}")
        folders.append(entry.name)
    if top.removeprefix("topics/") not in folders:
        raise ValueError(f"{top} is not a topic folder of this instance")
    return protected


def _topic(instance: str, payload: dict) -> dict:
    """The request's `top`, checked on the host, and the folders to mount read-only."""
    top = validate_top(payload.get("top"))
    return {"top": top, "protected": topic_folders(INSTANCES[instance]["workspace_root"], top)}


def _dispatch(instance: str, agent: str, command: str, requested_timeout: int | None,
              topic: dict, shell: dict | None = None) -> tuple[int, dict]:
    """Admit the job, give it a verified firewall of its own, then spawn and
    reap its container.

    *shell* holds validated cwd/env/path_prepend for /exec; with it the
    result gains `pwd`, the shell's final directory (None when unknown).
    """
    exec_timeout = clamp_timeout(requested_timeout, CONFIG["default_timeout"], CONFIG["max_timeout"])
    # Queue wait is bounded separately, so a queued call fails fast with
    # "sandbox busy" rather than blocking to the outer timeout.
    ready_timeout = int(CONFIG.get("network_ready_timeout", 15))
    queue_wait = max(1, CONFIG.get("bridge_total_timeout", 540) - exec_timeout - ready_timeout)
    if not SEM.acquire(timeout=queue_wait):
        with RUNNING_LOCK:
            ahead = sum(RUNNING.values())
        return 503, {"error": f"sandbox busy, {ahead} ahead — try again shortly"}

    key = f"{instance}/{agent}"
    job_id = uuid.uuid4().hex[:12]
    try:
        try:
            net_id, namespace = start_job_network(f"claub-exec-net-{job_id}")
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            log.warning("sandbox network unavailable: %s", exc)
            return 503, {"error": "sandbox network firewall is not ready"}
        try:
            cfg = {**CONFIG, **INSTANCES[instance]}
            # Docker would create a missing bind source itself, owned by root.
            Path(cfg["attachments_root"]).mkdir(parents=True, exist_ok=True)
            name = f"claub-exec-{instance}-{agent}-{job_id}"
            marker = f"__CLAUB_PWD_{secrets.token_hex(12)}__" if shell is not None else None
            argv = build_docker_argv(command, cfg, "container:" + net_id, name,
                                     network_namespace=namespace, marker=marker,
                                     **(shell or {}), **topic)
            with RUNNING_LOCK:
                RUNNING[key] = RUNNING.get(key, 0) + 1
            try:
                result = run_container(argv, name, exec_timeout, cfg.get("docker_bin", "docker"))
                if marker is not None:
                    result["stderr"], result["pwd"] = extract_pwd(result["stderr"], marker)
                return 200, result
            finally:
                with RUNNING_LOCK:
                    RUNNING[key] = max(0, RUNNING.get(key, 1) - 1)
                    if not RUNNING[key]:
                        del RUNNING[key]
        finally:
            remove_container(net_id)
    finally:
        SEM.release()


def _check_agent(agent: str) -> tuple[int, dict] | None:
    try:
        validate_label(agent)
    except ValueError:
        return 404, {"error": "unknown agent"}
    return None


def handle_exec(instance: str, agent: str, payload: dict) -> tuple[int, dict]:
    """/exec — arbitrary command with internet access and host/LAN blocking."""
    bad = _check_agent(agent)
    if bad:
        return bad
    try:
        shell = {
            "cwd": validate_cwd(payload.get("cwd")),
            "env": validate_env(payload.get("env")),
            "path_prepend": validate_path_prepend(payload.get("path_prepend")),
        }
        timeout = validate_timeout(payload.get("timeout"))
        topic = _topic(instance, payload)
    except (OSError, ValueError) as e:
        return 400, {"error": str(e)}
    return _dispatch(instance, agent, payload.get("command", ""), timeout, topic, shell)


def handle_install(instance: str, agent: str, payload: dict) -> tuple[int, dict]:
    """/install — package names ONLY. The networked path never accepts a
    command: any `command` key in the payload is simply never read, and the
    bridge builds the argv itself from validated names."""
    bad = _check_agent(agent)
    if bad:
        return bad
    try:
        topic = _topic(instance, payload)
        command = build_install_command(payload.get("packages") or [],
                                        top_dir=f"{JOB_WORKSPACE}/{topic['top']}")
    except (OSError, ValueError) as e:
        return 400, {"error": str(e)}
    return _dispatch(instance, agent, command, CONFIG.get("max_timeout"), topic)


def reap_orphans() -> None:
    """Remove job and firewall containers left by a previous bridge process.

    Both carry the claub.sandbox label (helpers.py). Selecting by label, not by
    a name pattern, leaves every other container on the host alone, including
    the bridge's own container and anything else whose name happens to match."""
    docker = CONFIG.get("docker_bin", "docker")
    try:
        out = subprocess.check_output(
            [docker, "ps", "-aq", "--filter", f"label={SANDBOX_LABEL}"], text=True)
        ids = [i for i in out.split() if i]
        if ids:
            subprocess.run([docker, "rm", "-f", *ids],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            log.info("reaped %d orphaned container(s)", len(ids))
    except Exception as e:
        log.warning("orphan reap failed: %s", e)


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:
        # Paths are /exec/{agent} and /install/{agent}; unquote so encoded
        # traversal is caught by the agent-name regex.
        from urllib.parse import unquote
        parts = [unquote(p) for p in self.path.strip("/").split("/")]
        handlers = {"exec": handle_exec, "install": handle_install}
        if len(parts) == 2 and parts[0] in handlers:
            instance = instance_for_secret(INSTANCES, self.headers.get("X-Exec-Secret", ""))
            if instance is None:
                self._send(401, {"error": "missing or invalid secret"})
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
                payload = json.loads(self.rfile.read(length) or b"{}")
            except (ValueError, UnicodeDecodeError) as e:  # JSONDecodeError is a ValueError
                self._send(400, {"error": f"request body is not valid JSON: {e}"})
                return
            if not isinstance(payload, dict):
                self._send(400, {"error": "request body must be a JSON object"})
                return
            code, body = handlers[parts[0]](instance, parts[1], payload)
            self._send(code, body)
            return
        self._send(404, {"error": "unknown path"})

    def do_GET(self) -> None:
        if self.path.rstrip("/") == "/status":
            # Same secret as the job endpoints; it shows only that instance's
            # running jobs, as {agent: count}.
            instance = instance_for_secret(INSTANCES, self.headers.get("X-Exec-Secret", ""))
            if instance is None:
                self._send(401, {"error": "missing or invalid secret"})
                return
            prefix = instance + "/"
            with RUNNING_LOCK:
                mine = {key[len(prefix):]: n for key, n in RUNNING.items()
                        if key.startswith(prefix)}
            self._send(200, {"running": mine})
            return
        self._send(404, {"error": "unknown path"})

    def log_message(self, fmt: str, *args) -> None:
        log.info("%s - %s", self.address_string(), fmt % args)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    global CONFIG, INSTANCES, SEM
    CONFIG = json.loads(Path(args.config).read_text())
    INSTANCES = load_instances(CONFIG)
    # Each job has its own network namespace, so concurrency is bounded only by
    # the VM's memory (every job may use up to 1 GiB).
    limit = int(CONFIG.get("max_concurrent", 1))
    if not 1 <= limit <= MAX_CONCURRENT_CAP:
        raise ValueError(f"max_concurrent must be between 1 and {MAX_CONCURRENT_CAP}")
    SEM = threading.Semaphore(limit)
    reap_orphans()
    host = CONFIG.get("listen_host", "127.0.0.1")
    port = int(CONFIG.get("listen_port", 9501))
    server = ThreadingHTTPServer((host, port), Handler)
    log.info("exec bridge listening on %s:%d for instances %s (max_concurrent=%d)",
             host, port, ", ".join(sorted(INSTANCES)), limit)
    server.serve_forever()


if __name__ == "__main__":
    main()
