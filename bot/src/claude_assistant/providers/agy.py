"""Antigravity CLI (``agy``): ``gemini-*`` and ``agy/<model>``, under the user's Google AI plan.

``agy models`` reports its catalog (collapsing effort-suffixed entries into base models so they pair
with Claub's ``effort`` setting, and prefixing non-Gemini models with ``agy/`` so they do not collide
with Claude Code's names). ``agy usage --json`` reports its quota: ``command.data.groups`` holds
``5h`` and ``weekly`` buckets with ``remaining_fraction`` and ISO-8601 ``reset_time``.
"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import signal
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from . import ModelOption, Provider, ProviderUsage, Window, iso_timestamp, number, option

if TYPE_CHECKING:
    from ..agy_process import AgyProcess

NAME = "agy"
PREFIX = "agy/"
FAMILY = "gemini-"
TRIAGE_MODEL = "gemini-4-hydrogen-low"
USAGE_EVENT = "agy_usage"
USAGE_KEY = "gemini"
USAGE_LABEL = "Gemini"

_EFFORT_SLUG_SUFFIX = re.compile(r"-(?:low|medium|high|xhigh|max)$", re.IGNORECASE)
_EFFORT_LABEL_SUFFIX = re.compile(r"\s*\((?:Low|Medium|High|XHigh|Max)\)\s*$", re.IGNORECASE)
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_COLUMN_SPLIT = re.compile(r"\t+|\s{2,}")


def _process_class() -> type[AgyProcess]:
    from ..agy_process import AgyProcess  # noqa: PLC0415 (agy_process imports this package)

    return AgyProcess


def token_file() -> Path:
    """The Antigravity CLI's sign-in token."""
    return Path.home() / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"


def agy_available() -> bool:
    """Whether the Antigravity CLI is installed and signed in on this server."""
    if shutil.which("agy") is None:
        return False
    return token_file().is_file()


def parse_agy_models(output: str) -> list[ModelOption]:
    """Parse ``agy models`` stdout into deduplicated ``ModelOption`` entries.

    Effort-suffixed entries (e.g. ``gemini-4-neon-high``) collapse into their base model
    (``gemini-4-neon``) so Claub's ``effort`` setting controls thinking level cleanly.
    Non-Gemini models offered by ``agy`` are prefixed with ``agy/`` so selecting them
    routes through ``agy`` rather than Claude Code.
    """
    seen: dict[str, ModelOption] = {}
    for raw_line in output.splitlines():
        # Strip carriage-return spinner updates and ANSI escape codes.
        line = _ANSI_ESCAPE.sub("", raw_line.rsplit("\r", 1)[-1]).strip()
        if not line or line.startswith("Fetching ") or ("\t" not in line and "  " not in line):
            continue
        slug, display = _COLUMN_SPLIT.split(line, maxsplit=1)
        slug = slug.strip()
        display = display.strip()
        if not slug or " " in slug:
            continue
        base_slug = _EFFORT_SLUG_SUFFIX.sub("", slug)
        base_display = _EFFORT_LABEL_SUFFIX.sub("", display).strip() or base_slug
        if base_slug.lower().startswith(FAMILY):
            value = base_slug
            label_name = base_display
        else:
            value = f"{PREFIX}{base_slug}"
            label_name = f"{base_display} (agy)"
        if value not in seen:
            seen[value] = option(value, label_name)
    return list(seen.values())


async def _agy_models(timeout: float) -> list[ModelOption]:
    if shutil.which("agy") is None:
        return []
    process = await asyncio.create_subprocess_exec(
        "agy", "models",
        cwd=tempfile.gettempdir(),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except (asyncio.TimeoutError, TimeoutError):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await process.wait()
        raise
    if process.returncode != 0:
        raise RuntimeError(f"agy models exited {process.returncode}")
    return parse_agy_models(stdout.decode(errors="replace"))


def from_agy_usage(payload: dict, now: float) -> ProviderUsage | None:
    """Parse ``agy usage --json`` into a ``ProviderUsage`` for Gemini models; None when absent."""
    cmd = payload.get("command")
    data = cmd.get("data") if isinstance(cmd, dict) else None
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return None
    gemini_group = next(
        (g for g in groups if isinstance(g, dict) and "gemini" in str(g.get("name", "")).lower()),
        None,
    )
    if gemini_group is None:
        return None
    windows: dict[str, Window] = {}
    for bucket in gemini_group.get("buckets") or ():
        if not isinstance(bucket, dict):
            continue
        win = str(bucket.get("window") or "").lower()
        target = "five_hour" if win == "5h" else "seven_day" if win == "weekly" else None
        if target is None:
            continue
        rem = number(bucket.get("remaining_fraction"))
        resets = iso_timestamp(bucket.get("reset_time"))
        if rem is None:
            continue
        utilization = max(0.0, min(1.0, round(1.0 - rem, 6)))
        # ``agy usage --json`` omits reset_time when a bucket is 100% unused; synthesize a far-future
        # reset only when reset_time is present, otherwise skip empty-without-reset buckets unless used.
        if resets is None:
            if utilization <= 0.0:
                continue
            resets = now + (5 * 3600 if target == "five_hour" else 7 * 86400)
        windows[target] = Window(utilization, resets)
    return ProviderUsage(USAGE_LABEL, windows, now) if windows else None


def _usage_from_event(event: dict, now: float) -> ProviderUsage | None:
    payload = event.get("payload")
    return from_agy_usage(payload, now) if isinstance(payload, dict) else None


def agy_quota_reset(payload: dict) -> float | None:
    """When ``agy usage --json`` shows a depleted Gemini bucket, return its reset timestamp."""
    cmd = payload.get("command")
    data = cmd.get("data") if isinstance(cmd, dict) else None
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return None
    resets: list[float] = []
    for group in groups:
        if not isinstance(group, dict) or "gemini" not in str(group.get("name", "")).lower():
            continue
        for bucket in group.get("buckets") or ():
            if not isinstance(bucket, dict):
                continue
            rem = number(bucket.get("remaining_fraction"))
            ts = iso_timestamp(bucket.get("reset_time"))
            if rem is not None and rem <= 0.001 and ts is not None:
                resets.append(ts)
    return max(resets) if resets else None


def triage_argv(cli_model: str | None, prompt: str, extra_args: tuple[str, ...]) -> list[str] | None:
    """``agy`` in print mode, or None for an empty prompt."""
    if not prompt.strip():
        return None
    # ``agy -p`` takes a prompt string as its flag argument; piping stdin without ``-p``
    # runs non-interactively in print mode while keeping the prompt out of argv.
    return [
        "agy", "--output-format", "text", "--disable-slash-commands",
        *(("--model", cli_model) if cli_model else ()),
    ]


AGY = Provider(
    name=NAME,
    cli="agy",
    prefix=PREFIX,
    families=(FAMILY,),
    process_class=_process_class,
    available=agy_available,
    list_models=_agy_models,
    sign_in_file=token_file,
    credentials_message=("Antigravity (Gemini) rejected this server's credentials (`agy acp --login` on the server). "
                         "Renew them and retry."),
    triage_model=TRIAGE_MODEL,
    triage_argv=triage_argv,
    usage_event=USAGE_EVENT,
    read_usage=_usage_from_event,
    usage_key=USAGE_KEY,
    usage_label=USAGE_LABEL,
    voice_model_keys=("agy", "gemini"),
    tool_detail_keys={
        "read_file": "Path", "view_file": "AbsolutePath", "write_file": "Path", "write_to_file": "TargetFile",
        "edit_file": "Path", "replace_file_content": "TargetFile", "multi_replace_file_content": "TargetFile",
        "list_dir": "DirectoryPath", "find_by_name": "Pattern", "grep_search": "Query",
        "run_command": "CommandLine", "search_web": "query", "read_url": "Url", "read_url_content": "Url",
        "invoke_subagent": "Role",
    },
    tool_path_keys=frozenset({"Path", "AbsolutePath", "TargetFile", "DirectoryPath"}),
    changing_tools=frozenset({
        "write_file", "write_to_file", "edit_file", "replace_file_content", "multi_replace_file_content",
    }),
    # Antigravity/Gemini quota exhaustion notices.
    limit_notices=(r"(?:quota|rate limit) exceeded\b", r"RESOURCE_EXHAUSTED\b"),
)
