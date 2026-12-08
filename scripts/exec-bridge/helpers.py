"""Pure helpers for the exec bridge — no I/O, unit-testable without Docker."""
from __future__ import annotations

import hmac
import posixpath
import re
from collections.abc import Iterable

AGENT_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
MARKER_RE = re.compile(r"^[A-Za-z0-9_]{16,64}$")
CONTAINER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
# An instance: one workspace, any agent label, the topic folder per request.
INSTANCE_KEYS = frozenset({"secret", "workspace_root", "attachments_root", "extra_mounts"})
# Where an instance's workspace is in its jobs (and in its bot container).
JOB_WORKSPACE = "/claub/workspace"
# A request's `top`: the top-level topic folder the job starts in, relative to the workspace.
TOP_RE = re.compile(r"^topics/[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
# Where the bot saves message attachments (bot/.../attachments.py; CLAUB_HOME's
# attachments/, /claub/attachments in the bot container). Jobs see them at the
# same path, so the paths an agent is given work in the sandbox unchanged.
ATTACHMENTS_DIR = "/claub/attachments"
MIN_SECRET_LEN = 24
# Every container the bridge starts carries this label (value `job` or
# `network`); startup reaping selects by it, never by a name pattern, so other
# containers on a shared Docker host are never touched.
SANDBOX_LABEL = "claub.sandbox"
# Set by the bridge on every job. PATH is built from path_prepend instead.
RESERVED_ENV = frozenset({"PATH", "HOME", "MPLCONFIGDIR", "UV_CACHE_DIR",
                          "UV_PYTHON_DOWNLOADS"})
MAX_ENV_VARS = 64
MAX_ENV_VALUE = 8192
MAX_PATH_PREPEND = 16
# A distribution name must START and END with an alphanumeric. This is not
# cosmetic: the old `^[A-Za-z0-9._-]+...$` accepted a leading `-`, so `-e`,
# `--pre`, `--no-deps` and a bare `.` all validated as "package names" and were
# joined straight into `uv pip install ...`, turning the networked /install
# path into arbitrary `uv` invocation (e.g. `-e .` builds the agent's own
# setup.py WITH network). Requiring alphanumeric bookends rejects every flag
# and the local-build `.`.
PACKAGE_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?(==[A-Za-z0-9][A-Za-z0-9._+!-]*)?$"
)

# The container's trusted, read-only system interpreter. `install` executes THIS
# to do the install — never the agent's workspace venv python, whose
# site-packages is agent-writable and can carry a `.pth` that runs arbitrary
# code on interpreter startup (and this path has network).
SYSTEM_PYTHON = "/usr/local/bin/python3.12"


def load_instances(cfg: dict) -> dict[str, dict]:
    """Return the Claub instances this bridge serves: name -> instance config.

    An instance is {secret, workspace_root, attachments_root, extra_mounts?}.
    Its secret identifies it, so a request can only ever reach its own
    instance's workspace and attachments.
    """
    if any(k in cfg for k in INSTANCE_KEYS):
        raise ValueError("instance settings belong inside an entry of instances")
    raw = cfg.get("instances")
    if not isinstance(raw, dict) or not raw:
        raise ValueError("instances must be a non-empty object")
    instances, seen = {}, set()
    for name, inst in raw.items():
        if not isinstance(name, str) or not AGENT_NAME_RE.match(name):
            raise ValueError(f"invalid instance name: {name!r}")
        instances[name] = _instance(name, inst, seen)
    return instances


def _instance(name: str, inst: object, seen: set) -> dict:
    """One instance entry: {secret, workspace_root, attachments_root, extra_mounts?}."""
    if not isinstance(inst, dict) or set(inst) - INSTANCE_KEYS:
        raise ValueError(f"instance {name}: expected only {sorted(INSTANCE_KEYS)}")
    secret = inst.get("secret")
    if not isinstance(secret, str) or len(secret) < MIN_SECRET_LEN:
        raise ValueError(f"instance {name}: secret must be at least {MIN_SECRET_LEN} characters")
    if secret in seen:
        raise ValueError(f"instance {name}: secret is shared with another instance")
    seen.add(secret)
    for key in ("workspace_root", "attachments_root"):
        root = inst.get(key)
        if not isinstance(root, str) or not root.startswith("/") or "\0" in root:
            raise ValueError(f"instance {name}: {key} must be an absolute path")
    mounts = inst.get("extra_mounts", [])
    if not isinstance(mounts, list) or not all(isinstance(m, str) and m and "\0" not in m for m in mounts):
        raise ValueError(f"instance {name}: extra_mounts must be a list of docker -v specs")
    return {"secret": secret, "workspace_root": inst["workspace_root"],
            "attachments_root": inst["attachments_root"], "extra_mounts": list(mounts)}


def validate_label(name: str) -> None:
    """The caller's agent label: the safe pattern only (topics come and go while the bot runs)."""
    if not isinstance(name, str) or not AGENT_NAME_RE.match(name):
        raise ValueError(f"unknown agent: {name!r}")


def validate_top(top: object) -> str:
    """A request's `top` (``topics/<folder>``), by pattern; the bridge also checks the directory on the host."""
    if not isinstance(top, str) or not TOP_RE.match(top) or top.endswith((".", "/")) or "/." in top:
        raise ValueError("top must name a topic folder: topics/<folder>")
    return top


def instance_for_secret(instances: dict[str, dict], secret: str) -> str | None:
    """Return the instance whose secret matches, comparing every one in constant time."""
    match = None
    for name, inst in instances.items():
        if hmac.compare_digest(secret.encode(), inst["secret"].encode()):
            match = name
    return match


def build_network_argv(name: str, cfg: dict) -> list[str]:
    """Start one job's firewall container: a fresh network namespace whose
    lanblock rules allow public internet only. Mirrors the hardening of
    docker/sandbox-network. Never publishes ports."""
    if not CONTAINER_NAME_RE.match(name):
        raise ValueError("invalid container name")
    return [
        cfg.get("docker_bin", "docker"), "run", "-d", "--rm",
        "--name", name,
        "--label", f"{SANDBOX_LABEL}=network",
        "--network", "bridge",
        "--dns", "1.1.1.1", "--dns", "9.9.9.9",
        "--cap-drop", "ALL", "--cap-add", "NET_ADMIN",
        "--security-opt", "no-new-privileges:true",
        "--read-only", "--tmpfs", "/run:size=1m",
        "--memory", "32m", "--pids-limit", "32",
        "--sysctl", "net.ipv6.conf.all.disable_ipv6=1",
        "--sysctl", "net.ipv6.conf.default.disable_ipv6=1",
        cfg.get("network_image", "claub-sandbox-network"),
    ]


def validate_packages(packages: list[str]) -> list[str]:
    """Return *packages* unchanged if every entry is a bare (optionally pinned)
    distribution name.

    This is THE security control for the networked /install path: it runs in
    the bridge, the one component a compromised bot container cannot tamper
    with. The MCP validates too, but only as convenience.
    """
    if not packages:
        raise ValueError("no packages given")
    for name in packages:
        if not PACKAGE_RE.match(name):
            raise ValueError(f"invalid package name: {name!r}")
    return packages


def build_install_command(packages: list[str], *, top_dir: str) -> str:
    """Build the install command from validated names. The caller supplies
    NAMES ONLY — there is no code path by which a caller provides a command on
    the networked endpoint.

    Keep package management independent of the agent-writable interpreter and
    site-packages. Install with the trusted system interpreter and place packages
    in the top-level topic's venv via --target. Both execution paths use LAN blocking.
    """
    names = validate_packages(packages)
    # The venv is in the top-level topic's folder (*top_dir*, its path in the job).
    venv = f"{top_dir}/.venv"
    site = f"{venv}/lib/python3.12/site-packages"
    # The venv exists only for the RUN-TIME interpreter; --system-site-packages
    # keeps the baked manim/numpy visible. Creating it does not execute agent
    # code; a pre-existing (possibly poisoned) venv is fine because we never
    # execute its python on this path.
    bootstrap = f"[ -d {venv} ] || uv venv --system-site-packages {venv}"
    # `--` so nothing after it can be parsed as a flag — defense in depth beside
    # PACKAGE_RE. Even if a name slipped past the regex, uv treats it as a
    # (non-existent) distribution, never a flag or a local path.
    install = (
        f"uv pip install --python {SYSTEM_PYTHON} --target {site} -- "
        + " ".join(names)
    )
    return f"{bootstrap} && {install}"


def validate_cwd(cwd: str | None) -> str:
    """Return *cwd* as a normalized workspace-relative path ("" for the root).

    Containment is not a security property here (the container only mounts
    this workspace), but a clear error beats a confusing `cd` failure.
    """
    if cwd is None or cwd == "":
        return ""
    if (not isinstance(cwd, str) or len(cwd) > 4096
            or "\0" in cwd or "\n" in cwd):
        raise ValueError("invalid cwd")
    if cwd.startswith("/"):
        raise ValueError("cwd must be relative to the workspace")
    norm = posixpath.normpath(cwd)
    if norm == ".":
        return ""
    if norm == ".." or norm.startswith("../"):
        raise ValueError("cwd must stay inside the workspace")
    return norm


def validate_env(env: dict | None) -> dict[str, str]:
    """Return agent-chosen environment variables for `docker run -e`.

    These grant nothing a command could not `export` itself; the checks keep
    the docker argv well-formed and the bridge's own variables authoritative.
    """
    if not env:
        return {}
    if not isinstance(env, dict) or len(env) > MAX_ENV_VARS:
        raise ValueError(f"env must be an object with at most {MAX_ENV_VARS} entries")
    for key, value in env.items():
        if not isinstance(key, str) or not ENV_KEY_RE.match(key):
            raise ValueError(f"invalid env name: {key!r}")
        if key in RESERVED_ENV:
            raise ValueError(f"env name {key} is set by the sandbox"
                             + ("; use path_prepend" if key == "PATH" else ""))
        if (not isinstance(value, str) or "\0" in value
                or len(value) > MAX_ENV_VALUE):
            raise ValueError(f"invalid env value for {key}")
    return dict(env)


def validate_path_prepend(entries: list | None) -> list[str]:
    """Return PATH entries, absolute or relative to the workspace root."""
    if not entries:
        return []
    if not isinstance(entries, list) or len(entries) > MAX_PATH_PREPEND:
        raise ValueError(f"path_prepend must be a list of at most {MAX_PATH_PREPEND} entries")
    for entry in entries:
        if (not isinstance(entry, str) or not entry or len(entry) > 1024
                or any(c in entry for c in ":\0\n")):
            raise ValueError(f"invalid path_prepend entry: {entry!r}")
    return [posixpath.normpath(e) for e in entries]


def extract_pwd(stderr: str, marker: str) -> tuple[str, str | None]:
    """Strip the wrapper's final-directory frame from *stderr*.

    Returns (stderr without the frame, directory or None). The frame is absent
    when the job timed out, `exec`ed away, or its stderr overflowed the cap.
    """
    token = "\n" + marker
    i = stderr.rfind(token)
    if i < 0:
        return stderr, None
    pwd, newline, rest = stderr[i + len(token):].partition("\n")
    if not newline or not pwd.startswith("/"):
        return stderr, None
    return stderr[:i] + rest, pwd


def validate_timeout(value: object) -> int | None:
    """A request's `timeout`: absent/null, or an integer number of seconds."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("timeout must be an integer number of seconds")
    return value


def clamp_timeout(requested: int | None, default: int, maximum: int) -> int:
    if not requested or requested <= 0:
        return default
    return min(int(requested), maximum)


def build_docker_argv(
    command: str,
    cfg: dict,
    network: str,
    name: str,
    network_namespace: str | None = None,
    *,
    cwd: str = "",
    env: dict[str, str] | None = None,
    path_prepend: list[str] | None = None,
    marker: str | None = None,
    top: str,
    protected: list[str],
) -> list[str]:
    """Build argv using the firewall container ID verified by the bridge.

    The job mounts the whole workspace, each topic folder's .git and .claude
    read-only. It starts in *top* (the top-level topic's folder), whose
    ``.venv`` and ``.uv-cache`` it uses; *cwd* is relative to the workspace.
    *protected* lists the ``<folder>/.git`` and ``<folder>/.claude`` that
    exist on the host. *cwd*, *env* and *path_prepend* must already be
    validated. With *marker*, the shell reports its final directory on
    stderr as a `\\n{marker}{pwd}\\n` frame (see extract_pwd).
    """
    top = validate_top(top)
    host_ws = cfg["workspace_root"].rstrip("/")
    cont_ws = JOB_WORKSPACE
    cont_top = f"{cont_ws}/{top}"
    path = [e if e.startswith("/") else posixpath.normpath(f"{cont_top}/{e}") for e in path_prepend or []]
    path += [f"{cont_top}/.venv/bin", "/usr/local/bin", "/usr/bin", "/bin"]
    argv = [
        cfg.get("docker_bin", "docker"), "run", "--rm",
        "--name", name,
        "--label", f"{SANDBOX_LABEL}=job",
        "--network", network,
        "--read-only",
        "--tmpfs", "/tmp:size=256m,exec",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--memory", "1g", "--cpus", "1.5", "--pids-limit", "256",
        "-e", "HOME=/tmp",
        "-e", "MPLCONFIGDIR=/tmp/mpl",
        "-e", f"UV_CACHE_DIR={cont_top}/.uv-cache",
        "-e", "UV_PYTHON_DOWNLOADS=never",
        "-e", "PATH=" + ":".join(path),
    ]
    for key, value in (env or {}).items():
        argv += ["-e", f"{key}={value}"]
    argv += ["-v", f"{host_ws}:{cont_ws}"]
    # Each topic folder's .claude and .git that exist, read-only (.git config names programs, such as
    # core.fsmonitor, filters and aliases, that the git MCP's git would run as root in the bot container).
    # Missing ones are not mounted: Docker would create every missing bind source as an empty directory
    # in every topic folder. A job may then make a .git where there is none; the git MCP refuses any
    # repository config that names a program, and Claude never reads .claude (--setting-sources '').
    for entry in sorted(protected):
        folder, _, sub = entry.partition("/")
        if not AGENT_NAME_RE.match(folder.replace(".", "_")) or sub not in (".claude", ".git"):
            raise ValueError(f"invalid protected path: {entry!r}")
        argv += ["-v", f"{host_ws}/topics/{folder}/{sub}:{cont_ws}/topics/{folder}/{sub}:ro"]
    # The instance's attachments, read-only: one file scope per instance.
    argv += ["-v", f"{cfg['attachments_root'].rstrip('/')}:{ATTACHMENTS_DIR}:ro"]
    for mount in cfg.get("extra_mounts", []):
        argv += ["-v", mount]
    argv += ["-w", cont_top, cfg["image"]]
    start = cont_top if not cwd else f"{cont_ws}/{cwd}"
    return argv + _shell(command, start, network_namespace, marker)


def _shell(command: str, start: str, network_namespace: str | None, marker: str | None) -> list[str]:
    """The job's shell: check the namespace, cd to *start*, run *command* (both arguments, never spliced)."""
    # The directory and command are arguments, never interpolated. Only the
    # validated namespace and marker are spliced into the script.
    script = []
    if network_namespace is not None:
        if not re.fullmatch(r"net:\[[0-9]+\]", network_namespace):
            raise ValueError("invalid firewall namespace")
        # Reject a restart between preflight and docker run. No user code runs
        # before this check.
        script.append('test "$(/usr/bin/readlink /proc/self/ns/net)" = "' + network_namespace
                      + '" || { echo "sandbox network changed; retry" >&2; exit 125; }')
    script.append('cd -- "$1" || exit 1')
    script.append('__claub_cmd=$2; set --')
    if marker is not None:
        if not MARKER_RE.match(marker):
            raise ValueError("invalid marker")
        # An EXIT trap keeps the command's exit status and also runs on `exit`.
        script.append("trap 'printf \"\\n%s%s\\n\" " + marker + ' "$PWD" >&2\' EXIT')
    # eval, not `bash -c`, so a `cd` in the command moves this shell's $PWD.
    script.append('eval "$__claub_cmd"')
    return ["/bin/bash", "-c", "\n".join(script), "sandbox", start, command]


def cap_stream(chunks: Iterable[bytes], limit: int) -> tuple[bytes, bool]:
    """Keep the first *limit* bytes; return (data, truncated).

    Reads every chunk to the end and discards the excess: stopping early
    would leave the container blocked on a full pipe until its timeout.
    """
    buf = bytearray()
    truncated = False
    for chunk in chunks:
        room = limit - len(buf)
        if len(chunk) > room:
            buf += chunk[:room]
            truncated = True
            continue
        buf += chunk
    return bytes(buf), truncated
