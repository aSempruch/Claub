"""Machine topics' processes: the local ``ssh`` that runs a conversation's CLI on another machine.

The command line (``remote_command``), the environment ssh gets (``ssh_env``), the reverse forward's ports and
the redaction of a logged command are shared by every backend that runs remotely (``claude_process.py``,
``acp_process.py``, ``agy_process.py``). Machines themselves are in ``machines.py``.
"""
from __future__ import annotations

import re
import shlex
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

# Remote topics (machine topics): the conversation's CLI runs on another machine over SSH, on
# that machine's own config and login, always in this mode.
REMOTE_PERMISSION_MODE = "auto"
# The remote ends of the processes' reverse forwards to the embedded MCP server: one port each, as two SSH clients
# cannot hold the same remote forward.
REMOTE_PORTS = range(19400, 19500)
# In front of the remote CLI: SIGTERM when the ssh session that started it ends (``remote_command``).
REMOTE_DIES_WITH_SSH = ("setpriv", "--pdeathsig", "TERM")
# What the local ``ssh`` child gets of the bot's environment.
SSH_ENV = ("PATH", "HOME", "USER", "LOGNAME")


@dataclass(frozen=True)
class Remote:
    """Where a remote process runs: the SSH *host* alias of ``ssh_config``, and the reverse forward from the remote
    machine's 127.0.0.1:*port* to the embedded MCP server's 127.0.0.1:*mcp_port* here."""

    host: str
    ssh_config: Path
    port: int
    mcp_port: int


def remote_command(remote: Remote, cwd: Path, env: Mapping[str, str], argv: Sequence[str],
                   forward: bool = True) -> list[str]:
    """The local ``ssh`` that runs *argv* in *cwd* on *remote* with exactly *env* added.

    ssh joins its arguments into one string the remote shell parses again, so the whole remote command goes as one
    quoted string. No tty: stdio is the pipe, so nothing signals the remote command when this ssh dies,
    and a CLI in the middle of a turn may not stop at its stdin's EOF. ``setpriv --pdeathsig`` (util-linux; the
    remote machine is Linux) has the kernel send it SIGTERM when its parent, sshd's process for this session,
    exits, which it does as soon as the connection is gone.

    *forward* False leaves out the remote forward to Claub's MCP port, for a short command run beside the
    conversation's live process (``agy usage``): that process's ssh already holds the port, and with
    ``ExitOnForwardFailure`` a second forward on it would end this ssh before the command runs."""
    assignments = [f"{key}={shlex.quote(value)}" for key, value in sorted(env.items())]
    script = " ".join(["cd", shlex.quote(str(cwd)), "&&", "exec", "env", *assignments,
                       *REMOTE_DIES_WITH_SSH, shlex.join(argv)])
    forwarding = ["-o", "ExitOnForwardFailure=yes", "-R", f"{remote.port}:127.0.0.1:{remote.mcp_port}"]
    return [
        "ssh", "-F", str(remote.ssh_config), "-o", "BatchMode=yes", *(forwarding[:2] if forward else ()),
        "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3", *(forwarding[2:] if forward else ()),
        remote.host, "--", script,
    ]


_SECRET_ASSIGNMENT = re.compile(r"((?:CLAUB_SECRET_TOKEN|ANTHROPIC_AUTH_TOKEN)=)\S+")


def redact_secrets(text: str) -> str:
    """*text* (a logged command line) without the secret request token a remote process gets on it."""
    return _SECRET_ASSIGNMENT.sub(r"\1<redacted>", text)


def ssh_env(environ: Mapping[str, str]) -> dict[str, str]:
    """The local ``ssh`` child's environment: only what ssh itself needs (``SSH_ENV``)."""
    return {key: environ[key] for key in SSH_ENV if key in environ}
