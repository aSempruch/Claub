"""Models Claub's configured CLIs offer, for /model autocomplete.

Claude Code reports its catalog over stream-json (answering an ``initialize`` control
request without starting a turn). Antigravity CLI (``agy``) reports its catalog via
``agy models`` (collapsing effort-suffixed entries into base models so they pair with
Claub's ``effort`` setting, and prefixing non-Gemini models with ``agy/`` so they do not
collide with Claude Code's names). Codex's ACP adapter (``codex-acp``) reports its catalog in
``session/options`` without a sign-in; its ``gpt-*`` ids route to Codex as they are.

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

from .backends import BACKEND_AGY, BACKEND_CODEX, backend_of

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

# Cached catalog for HTTP /models callers: long-lived (6 h), persisted via ``configure_cache``,
# stale-while-revalidate on TTL expiry, invalidated immediately on agy auth change.
_CACHE_TTL_S = 6 * 3600.0
_cache: tuple[float, float | None, list[ModelOption]] | None = None
_cache_lock: asyncio.Lock | None = None
_refresh_task: asyncio.Task[None] | None = None
_cache_read: Callable[[], str | None] | None = None
_cache_write: Callable[[str], None] | None = None


def _agy_token_mtime() -> float | None:
    token = Path.home() / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    try:
        return token.stat().st_mtime
    except OSError:
        return None


def configure_cache(
    *,
    read: Callable[[], str | None] | None = None,
    write: Callable[[str], None] | None = None,
) -> None:
    """Attach persistent storage for the catalog (typically ``Store.meta('model_catalog')``) and load it."""
    global _cache_read, _cache_write
    _cache_read = read
    _cache_write = write
    if _cache is None:
        _load_persisted()


def cancel_background_refresh() -> None:
    """Cancel any in-flight stale-while-revalidate refresh task."""
    global _refresh_task
    task = _refresh_task
    _refresh_task = None
    if task is not None and not task.done():
        task.cancel()


def clear_cache(*, keep_persistence: bool = False) -> None:
    """Clear the cached ``get_models()`` result (for tests)."""
    global _cache, _cache_lock, _cache_read, _cache_write
    cancel_background_refresh()
    _cache = None
    _cache_lock = None
    if not keep_persistence:
        _cache_read = None
        _cache_write = None


def _load_persisted() -> None:
    global _cache
    if _cache_read is None:
        return
    try:
        raw = _cache_read()
        if not raw:
            return
        data = json.loads(raw)
        if not isinstance(data, dict):
            return
        fetched_at = float(data["fetched_at"])
        raw_mtime = data.get("token_mtime")
        token_mtime = float(raw_mtime) if raw_mtime is not None else None
        raw_models = data.get("models")
        if not isinstance(raw_models, list) or not raw_models:
            return
        models = [
            ModelOption(str(item["value"]), str(item["label"]))
            for item in raw_models
            if isinstance(item, dict) and item.get("value") and item.get("label")
        ]
        if models:
            _cache = (fetched_at, token_mtime, models)
    except Exception:
        log.debug("Ignoring unreadable persisted model catalog", exc_info=True)


def _save_persisted(fetched_at: float, token_mtime: float | None, models: list[ModelOption]) -> None:
    if _cache_write is None or not models:
        return
    try:
        payload = json.dumps({
            "fetched_at": fetched_at,
            "token_mtime": token_mtime,
            "models": [{"value": m.value, "label": m.label} for m in models],
        })
        _cache_write(payload)
    except Exception:
        log.warning("Could not persist model catalog", exc_info=True)


@dataclass(frozen=True)
class ModelOption:
    value: str  # what /model receives and Claub's backend router accepts
    label: str  # what the autocomplete menu shows
    pinned: bool = False  # set by ``with_pins``

    @property
    def backend(self) -> str:
        return backend_of(self.value)


async def _refresh_locked(timeout: float) -> list[ModelOption]:
    global _cache
    try:
        models = await list_models(timeout=timeout)
    except Exception:
        if _cache is not None and _cache[2]:
            log.warning("Could not refresh model catalog; keeping %d cached model(s)", len(_cache[2]), exc_info=True)
            return list(_cache[2])
        raise
    if models:
        fetched_at = time.time()
        token_mtime = _agy_token_mtime()
        _cache = (fetched_at, token_mtime, list(models))
        _save_persisted(fetched_at, token_mtime, models)
        return list(models)
    if _cache is not None and _cache[2]:
        log.warning("Model catalog refresh returned no models; keeping %d cached model(s)", len(_cache[2]))
        return list(_cache[2])
    return []


def _schedule_refresh(timeout: float) -> None:
    global _refresh_task
    if _refresh_task is not None and not _refresh_task.done():
        return

    async def _run() -> None:
        global _cache_lock
        if _cache_lock is None:
            _cache_lock = asyncio.Lock()
        try:
            async with _cache_lock:
                await _refresh_locked(timeout)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("Background model catalog refresh failed", exc_info=True)

    _refresh_task = asyncio.create_task(_run())


async def get_models(*, force: bool = False, timeout: float = 30, ttl: float = _CACHE_TTL_S) -> list[ModelOption]:
    """Cached ``list_models()`` for API callers.

    Serves the cached list immediately while fresh (within *ttl*) and also while stale
    (triggering a coalesced background refresh) so ``GET /models`` never blocks after the first
    load. Refreshes synchronously on cold start, ``force=True``, or when ``agy`` auth changes.
    """
    global _cache_lock
    if _cache is None:
        _load_persisted()
    now = time.time()
    token_mtime = _agy_token_mtime()
    if not force and _cache is not None:
        cached_at, cached_mtime, cached_models = _cache
        if cached_mtime == token_mtime:
            if (now - cached_at) < ttl:
                return list(cached_models)
            if cached_models:
                _schedule_refresh(timeout)
                return list(cached_models)
    if _cache_lock is None:
        _cache_lock = asyncio.Lock()
    async with _cache_lock:
        if _cache is None:
            _load_persisted()
        now = time.time()
        token_mtime = _agy_token_mtime()
        if not force and _cache is not None:
            cached_at, cached_mtime, cached_models = _cache
            if cached_mtime == token_mtime:
                if (now - cached_at) < ttl:
                    return list(cached_models)
                if cached_models:
                    _schedule_refresh(timeout)
                    return list(cached_models)
        return await _refresh_locked(timeout)


async def warm(*, force: bool = False, timeout: float = 30, ttl: float = _CACHE_TTL_S) -> list[ModelOption]:
    """Warm or refresh the catalog without propagating CLI failures."""
    try:
        return await get_models(force=force, timeout=timeout, ttl=ttl)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.warning("Could not warm model catalog", exc_info=True)
        return list(_cache[2]) if _cache is not None else []


async def refresh_forever(*, interval: float = _CACHE_TTL_S, timeout: float = 30) -> None:
    """Refresh the model catalog once at startup and periodically thereafter."""
    try:
        # Force one background refresh on startup to pick up any upgraded CLI models while the
        # persisted catalog is already being served immediately.
        await warm(force=True, timeout=timeout, ttl=interval)
        while True:
            await asyncio.sleep(interval)
            await warm(force=True, timeout=timeout, ttl=interval)
    except asyncio.CancelledError:
        return


async def list_models(timeout: float = 30) -> list[ModelOption]:
    """Return available models across Claude Code, Antigravity CLI (when installed and signed in) and Codex
    (when ``codex-acp`` is installed)."""
    claude_options, agy_options, codex_options = await asyncio.gather(
        _claude_models(timeout), _agy_models_safe(timeout), _codex_models_safe(timeout),
    )
    seen: set[str] = set()
    merged: list[ModelOption] = []
    for option in (*claude_options, *agy_options, *codex_options):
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
    """Query ``agy models``; return ``[]`` if ``agy`` is absent or unauthenticated.

    If ``agy`` is signed in and fails transiently during a refresh, keep the previously cached
    ``agy`` models rather than dropping them from the catalog.
    """
    try:
        return await _agy_models(timeout)
    except Exception:
        token_mtime = _agy_token_mtime()
        if token_mtime is not None and _cache is not None and _cache[1] == token_mtime:
            kept = [o for o in _cache[2] if o.backend == BACKEND_AGY]
            if kept:
                log.warning("Could not refresh models from agy; keeping %d cached model(s)", len(kept), exc_info=True)
                return kept
        log.debug("Could not list models from agy", exc_info=True)
        return []


def parse_codex_options(response: dict) -> list[ModelOption]:
    """The ``model`` select of a ``codex-acp`` ``session/options`` response as ``ModelOption`` entries.

    Codex's own ids (``gpt-6.3-astra``) already route to Codex; any other id gets a ``codex/`` prefix.
    """
    model = next(
        (o for o in response.get("configOptions") or () if isinstance(o, dict) and o.get("id") == "model"), None,
    )
    out: list[ModelOption] = []
    for choice in (model or {}).get("options") or ():
        if not isinstance(choice, dict) or not isinstance(choice.get("value"), str) or not choice["value"]:
            continue
        slug = choice["value"]
        value = slug if backend_of(slug) == BACKEND_CODEX else f"codex/{slug}"
        name = str(choice.get("name") or slug)
        label = f"GPT-{name}" if name[:1].isdigit() else name
        out.append(_option(value, label, choice.get("description")))
    return out


async def _codex_models(timeout: float) -> list[ModelOption]:
    if shutil.which("codex-acp") is None:
        return []
    from .acp_client import AcpClient  # noqa: PLC0415

    workdir = tempfile.gettempdir()
    client = AcpClient(["codex-acp"], cwd=workdir, env={**os.environ, "NO_BROWSER": "1"}, label="codex:models")
    await client.start()
    try:
        async with asyncio.timeout(timeout):
            await client.initialize(timeout=timeout)
            response = await client.call("session/options", {"cwd": workdir}, timeout=timeout)
    finally:
        await client.stop()
    return parse_codex_options(response)


async def _codex_models_safe(timeout: float) -> list[ModelOption]:
    """Codex's models, or the cached ones (``[]`` without any) when ``codex-acp`` fails."""
    try:
        return await _codex_models(timeout)
    except Exception:
        kept = [o for o in _cache[2] if o.backend == BACKEND_CODEX] if _cache is not None else []
        log.warning("Could not list models from codex-acp; keeping %d cached model(s)", len(kept), exc_info=True)
        return kept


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
