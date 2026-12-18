"""One short CLI call on the instance's small model (``ClaubCore.small_model``).

Thread titles and the message router use it: ``claude -p`` (or the other
providers' one-shot form) with the prompt on stdin, no workspace, no
session, and a fallback to another provider when the first hits its usage
limit.
"""
from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path

from claude_assistant.providers import PROVIDERS, Provider, backend_of, triage_argv, triage_fallback_model
from claude_assistant.usage_limit import is_notice

log = logging.getLogger(__name__)

TIMEOUT_S = 60.0


async def _kill(proc, group: bool = False) -> None:
    """Kill and reap a one-shot CLI (with *group*, its whole process group); never raises."""
    try:
        if group:
            try:
                os.killpg(proc.pid, 9)
            except (OSError, TypeError):
                proc.kill()
        else:
            proc.kill()
    except ProcessLookupError:
        pass
    try:
        await proc.wait()
    except Exception:  # noqa: BLE001 (already gone)
        pass


async def _run_once(
    prompt: str,
    model: str | None,
    *,
    timeout_s: float,
    workdir: Path,
    extra_args: tuple[str, ...],
    own_group: bool,
) -> tuple[str | None, bool]:
    """Run one one-shot subprocess. Returns ``(stdout_or_none, hit_usage_limit)``."""
    backend = backend_of(model)
    argv = triage_argv(model, prompt, extra_args)
    if argv is None:
        return None, False
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=workdir,
            **({"start_new_session": True} if own_group else {}),
        )
    except Exception:
        log.warning("Failed to spawn one-shot process (%s)", backend, exc_info=True)
        return None, False
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(input=prompt.encode()), timeout=timeout_s)
    except (asyncio.TimeoutError, TimeoutError):
        log.warning("One-shot call timed out after %.0fs (%s)", timeout_s, backend)
        await _kill(proc, own_group)
        return None, False
    except asyncio.CancelledError:
        # The caller gave up (its own timeout): the CLI must not run on unwatched.
        await asyncio.shield(_kill(proc, own_group))
        raise
    except Exception:
        log.warning("One-shot call communicate failed (%s)", backend, exc_info=True)
        await _kill(proc, own_group)
        return None, False
    err_text = stderr.decode(errors="replace").strip()
    out_text = stdout.decode(errors="replace")
    if proc.returncode != 0:
        detail = (err_text or out_text.strip())[:300]
        log.warning("One-shot call exited %s (%s): %s", proc.returncode, backend, detail)
        return None, is_notice(detail)
    if is_notice(out_text):
        log.warning("One-shot call hit usage limit (%s): %s", backend, out_text.strip()[:300])
        return None, True
    return out_text, False


async def run_one_shot(
    prompt: str,
    model: str | None,
    timeout_s: float = TIMEOUT_S,
    cwd: Path | None = None,
    extra_args: tuple[str, ...] = (),
    own_group: bool = False,
    providers: Sequence[Provider] = PROVIDERS,
) -> str | None:
    """Run one short call on the small model. Returns raw stdout, or None on failure.

    Runs ``claude -p`` or ``agy`` in the server's environment: ``--model`` only when
    *model* is given (``ClaubCore.small_model``). The prompt goes on
    stdin, never in argv (where ``ps`` shows it to every user of the host).
    cwd defaults to the system temp dir so the CLI picks up no workspace
    CLAUDE.md bootstrap — its context stays slim by construction. Runs
    alongside any other CLI: every instance runs on a fixed token, which no
    CLI refreshes. When the chosen backend fails with a usage-limit notice and
    another of *providers* (the instance's) is available on this server, retries once on it within
    the remaining *timeout_s* budget.
    """
    workdir = cwd or Path(tempfile.gettempdir())
    deadline = time.monotonic() + timeout_s
    out, limited = await _run_once(
        prompt, model, timeout_s=timeout_s, workdir=workdir, extra_args=extra_args, own_group=own_group,
    )
    if out is not None or not limited:
        return out
    fallback = triage_fallback_model(model, providers)
    if fallback is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0.5:
        return None
    log.info("One-shot call (%s) hit usage limit; retrying with %s", model or backend_of(model), fallback)
    out, _ = await _run_once(
        prompt, fallback, timeout_s=remaining, workdir=workdir, extra_args=extra_args, own_group=own_group,
    )
    return out
