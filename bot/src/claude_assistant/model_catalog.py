"""Models Claub's configured CLIs offer, for /model autocomplete.

Claude Code reports its catalog over stream-json (answering an ``initialize`` control
request without starting a turn). Antigravity CLI (``agy``) reports its catalog via
``agy models`` (collapsing effort-suffixed entries into base models so they pair with
Claub's ``effort`` setting, and prefixing non-Gemini models with ``agy/`` so they do not
collide with Claude Code's names).

A few models are pinned (the instance setting ``pinned_models``, ``DEFAULT_PINNED_MODELS`` until
changed): ``with_pins`` lists them first, in that order, and marks them, so the apps show them and
put the rest behind a "More" toggle.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .backends import backend_of

log = logging.getLogger(__name__)

# Discord caps an autocomplete choice's display name at 100 characters.
_LABEL_LIMIT = 100

_EFFORT_SLUG_SUFFIX = re.compile(r"-(?:low|medium|high|xhigh|max)$", re.IGNORECASE)
_EFFORT_LABEL_SUFFIX = re.compile(r"\s*\((?:Low|Medium|High|XHigh|Max)\)\s*$", re.IGNORECASE)
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_COLUMN_SPLIT = re.compile(r"\t+|\s{2,}")

# The models pickers show first until the ``pinned_models`` setting says otherwise. The CLI
# aliases follow each family's newest model.
DEFAULT_PINNED_MODELS = ("opus", "sonnet", "gemini-4-neon")

# Cached catalog for HTTP /models callers (coalesced per refresh, invalidated on agy sign-in).
_CACHE_TTL_S = 300.0
_cache: tuple[float, float | None, list[ModelOption]] | None = None
_cache_lock: asyncio.Lock | None = None


def _agy_token_mtime() -> float | None:
    token = Path.home() / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    try:
        return token.stat().st_mtime
    except OSError:
        return None


def clear_cache() -> None:
    """Clear the cached ``get_models()`` result (for tests)."""
    global _cache, _cache_lock
    _cache = None
    _cache_lock = None


@dataclass(frozen=True)
class ModelOption:
    value: str  # what /model receives and Claub's backend router accepts
    label: str  # what the autocomplete menu shows
    pinned: bool = False  # set by ``with_pins``

    @property
    def backend(self) -> str:
        return backend_of(self.value)


async def get_models(*, force: bool = False, timeout: float = 30, ttl: float = _CACHE_TTL_S) -> list[ModelOption]:
    """Cached ``list_models()`` for API callers; refreshes after *ttl* or when ``agy`` auth changes."""
    global _cache, _cache_lock
    now = time.monotonic()
    token_mtime = _agy_token_mtime()
    if not force and _cache is not None:
        cached_at, cached_mtime, cached_models = _cache
        if (now - cached_at) < ttl and cached_mtime == token_mtime:
            return list(cached_models)
    if _cache_lock is None:
        _cache_lock = asyncio.Lock()
    async with _cache_lock:
        now = time.monotonic()
        token_mtime = _agy_token_mtime()
        if not force and _cache is not None:
            cached_at, cached_mtime, cached_models = _cache
            if (now - cached_at) < ttl and cached_mtime == token_mtime:
                return list(cached_models)
        models = await list_models(timeout=timeout)
        _cache = (time.monotonic(), token_mtime, list(models))
        return models


async def list_models(timeout: float = 30) -> list[ModelOption]:
    """Return available models across Claude Code and (when installed & signed in) Antigravity CLI."""
    claude_task = asyncio.create_task(_claude_models(timeout))
    agy_task = asyncio.create_task(_agy_models_safe(timeout))
    claude_options, agy_options = await asyncio.gather(claude_task, agy_task)
    seen: set[str] = set()
    merged: list[ModelOption] = []
    for option in (*claude_options, *agy_options):
        if option.value not in seen:
            seen.add(option.value)
            merged.append(option)
    return merged


def with_pins(options: list[ModelOption], pinned: Sequence[str]) -> list[ModelOption]:
    """*options* with those named in *pinned* marked and first, in *pinned*'s order; the rest keep theirs."""
    rank = {value: i for i, value in enumerate(pinned)}
    first = sorted((o for o in options if o.value in rank), key=lambda o: rank[o.value])
    return [replace(o, pinned=True) for o in first] + [replace(o, pinned=False) for o in options if o.value not in rank]


def _option(value: str, name: str | None, description: str | None = None) -> ModelOption:
    label = " — ".join(p for p in (name or value, description) if p)
    if len(label) > _LABEL_LIMIT:
        label = label[: _LABEL_LIMIT - 1] + "…"
    return ModelOption(value, label)


async def _claude_models(timeout: float) -> list[ModelOption]:
    def pick(msg: dict) -> list[dict] | None:
        if msg.get("type") != "control_response":
            return None
        response = msg.get("response") or {}
        if response.get("request_id") != "models":
            return None
        if response.get("subtype") == "error":
            raise RuntimeError(f"Claude initialize failed: {response.get('error')}")
        return (response.get("response") or {}).get("models") or []

    models = await _query(
        ["claude", "-p", "--input-format", "stream-json", "--output-format", "stream-json",
         "--verbose", "--no-session-persistence"],
        [{"type": "control_request", "request_id": "models", "request": {"subtype": "initialize"}}],
        pick,
        timeout,
    )
    # "default" is the CLI's own default, which /model reset already covers
    # (reset returns to the claub.yaml model, the one Claub actually runs).
    return [
        _option(m["value"], m.get("displayName"), m.get("description"))
        for m in models
        if m.get("value") and m["value"] != "default"
    ]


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
        if base_slug.lower().startswith("gemini-"):
            value = base_slug
            label_name = base_display
        else:
            value = f"agy/{base_slug}"
            label_name = f"{base_display} (agy)"
        if value not in seen:
            seen[value] = _option(value, label_name)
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


async def _agy_models_safe(timeout: float) -> list[ModelOption]:
    """Query ``agy models``; return ``[]`` if ``agy`` is absent or unauthenticated."""
    try:
        return await _agy_models(timeout)
    except Exception:
        log.debug("Could not list models from agy", exc_info=True)
        return []


async def _query(
    cmd: list[str],
    requests: list[dict],
    pick: Callable[[dict], Any],
    timeout: float,
) -> Any:
    """Write ``requests`` to a JSON-lines process; return the first non-None ``pick``."""
    process = await asyncio.create_subprocess_exec(
        *cmd, cwd=tempfile.gettempdir(),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, limit=4 * 1024 * 1024,
        # Kill the whole process group: a child left holding stdout open
        # would make wait() block forever.
        start_new_session=True,
    )
    try:
        async with asyncio.timeout(timeout):
            assert process.stdin and process.stdout
            process.stdin.write("".join(json.dumps(r) + "\n" for r in requests).encode())
            await process.stdin.drain()
            while line := await process.stdout.readline():
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if isinstance(msg, dict) and (result := pick(msg)) is not None:
                    return result
        raise RuntimeError(f"{cmd[0]} exited without listing models")
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await process.wait()
