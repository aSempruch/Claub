"""Models Claub's configured CLIs offer, for /model autocomplete.

Each provider lists its own models (``Provider.list_models``); this module merges the lists (the
fallback provider's first, then the others in ``PROVIDERS`` order, the first of a duplicate value
kept), caches them, and keeps a provider's cached models when its listing fails.

The cache is the process's, and a process serves one instance, but which providers that instance uses
(``providers`` in claub.yaml) is the caller's to say: every listing function takes them (default: all). Only
those providers' CLIs are run, and a cached list (it may have been saved before a provider was left out) is
cut to their models when it is served.

A few models are pinned (the instance setting ``pinned_models``, ``DEFAULT_PINNED_MODELS`` until
changed): ``with_pins`` lists them first, in that order, and marks them, so the apps show them and
put the rest behind a "More" toggle.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import replace

from . import providers as provider_registry
from .providers import FALLBACK, ModelOption, Provider, listing_order, option, provider_for

log = logging.getLogger(__name__)

# The models pickers show first until the ``pinned_models`` setting says otherwise. The CLI
# aliases follow each family's newest model.
DEFAULT_PINNED_MODELS = ("opus", "sonnet", "gemini-4-neon")

# Cached catalog for HTTP /models callers: long-lived (6 h), persisted via ``configure_cache``,
# stale-while-revalidate on TTL expiry, invalidated immediately when a provider's sign-in changes.
_CACHE_TTL_S = 6 * 3600.0
_cache: tuple[float, float | None, list[ModelOption]] | None = None
_cache_lock: asyncio.Lock | None = None
_refresh_task: asyncio.Task[None] | None = None
_cache_read: Callable[[], str | None] | None = None
_cache_write: Callable[[str], None] | None = None


def _sign_in_mtime(providers: Sequence[Provider]) -> float | None:
    """When the newest sign-in of *providers* was written (None: none signed in); a change lists the models again."""
    stamps: list[float] = []
    for provider in providers:
        if provider.sign_in_file is None:
            continue
        try:
            stamps.append(provider.sign_in_file().stat().st_mtime)
        except OSError:
            pass
    return max(stamps, default=None)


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


def _served(models: list[ModelOption], providers: Sequence[Provider]) -> list[ModelOption]:
    """*models* that run on one of *providers*."""
    names = {p.name for p in providers}
    return [o for o in models if o.backend in names]


async def _refresh_locked(timeout: float, providers: Sequence[Provider]) -> list[ModelOption]:
    global _cache
    try:
        models = await list_models(timeout=timeout, providers=providers)
    except Exception:
        if _cache is not None and _cache[2]:
            log.warning("Could not refresh model catalog; keeping %d cached model(s)", len(_cache[2]), exc_info=True)
            return _served(_cache[2], providers)
        raise
    if models:
        fetched_at = time.time()
        token_mtime = _sign_in_mtime(providers)
        _cache = (fetched_at, token_mtime, list(models))
        _save_persisted(fetched_at, token_mtime, models)
        return list(models)
    if _cache is not None and _cache[2]:
        log.warning("Model catalog refresh returned no models; keeping %d cached model(s)", len(_cache[2]))
        return _served(_cache[2], providers)
    return []


def _schedule_refresh(timeout: float, providers: Sequence[Provider]) -> None:
    global _refresh_task
    if _refresh_task is not None and not _refresh_task.done():
        return

    async def _run() -> None:
        global _cache_lock
        if _cache_lock is None:
            _cache_lock = asyncio.Lock()
        try:
            async with _cache_lock:
                await _refresh_locked(timeout, providers)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("Background model catalog refresh failed", exc_info=True)

    _refresh_task = asyncio.create_task(_run())


async def get_models(
    *, force: bool = False, timeout: float = 30, ttl: float = _CACHE_TTL_S, providers: Sequence[Provider] | None = None,
) -> list[ModelOption]:
    """Cached ``list_models()`` for API callers.

    Serves the cached list immediately while fresh (within *ttl*) and also while stale
    (triggering a coalesced background refresh) so ``GET /models`` never blocks after the first
    load. Refreshes synchronously on cold start, ``force=True``, or when a provider's sign-in changes.
    """
    providers = provider_registry.PROVIDERS if providers is None else providers  # None: every provider
    global _cache_lock
    if _cache is None:
        _load_persisted()
    now = time.time()
    token_mtime = _sign_in_mtime(providers)
    if not force and _cache is not None:
        cached_at, cached_mtime, cached_models = _cache
        if cached_mtime == token_mtime:
            if (now - cached_at) < ttl:
                return _served(cached_models, providers)
            if cached_models:
                _schedule_refresh(timeout, providers)
                return _served(cached_models, providers)
    if _cache_lock is None:
        _cache_lock = asyncio.Lock()
    async with _cache_lock:
        if _cache is None:
            _load_persisted()
        now = time.time()
        token_mtime = _sign_in_mtime(providers)
        if not force and _cache is not None:
            cached_at, cached_mtime, cached_models = _cache
            if cached_mtime == token_mtime:
                if (now - cached_at) < ttl:
                    return _served(cached_models, providers)
                if cached_models:
                    _schedule_refresh(timeout, providers)
                    return _served(cached_models, providers)
        return await _refresh_locked(timeout, providers)


async def warm(
    *, force: bool = False, timeout: float = 30, ttl: float = _CACHE_TTL_S, providers: Sequence[Provider] | None = None,
) -> list[ModelOption]:
    """Warm or refresh the catalog without propagating CLI failures."""
    providers = provider_registry.PROVIDERS if providers is None else providers  # None: every provider
    try:
        return await get_models(force=force, timeout=timeout, ttl=ttl, providers=providers)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.warning("Could not warm model catalog", exc_info=True)
        return _served(_cache[2], providers) if _cache is not None else []


async def refresh_forever(
    *, interval: float = _CACHE_TTL_S, timeout: float = 30, providers: Sequence[Provider] | None = None,
) -> None:
    """Refresh the model catalog once at startup and periodically thereafter."""
    providers = provider_registry.PROVIDERS if providers is None else providers  # None: every provider
    try:
        # Force one background refresh on startup to pick up any upgraded CLI models while the
        # persisted catalog is already being served immediately.
        await warm(force=True, timeout=timeout, ttl=interval, providers=providers)
        while True:
            await asyncio.sleep(interval)
            await warm(force=True, timeout=timeout, ttl=interval, providers=providers)
    except asyncio.CancelledError:
        return


async def list_models(timeout: float = 30, providers: Sequence[Provider] | None = None) -> list[ModelOption]:
    """Return available models across *providers* (only their CLIs are run)."""
    providers = provider_registry.PROVIDERS if providers is None else providers  # None: every provider
    listed = await asyncio.gather(*(_listed(provider, timeout, providers) for provider in listing_order(providers)))
    seen: set[str] = set()
    merged: list[ModelOption] = []
    for option in (o for options in listed for o in options):
        if option.value not in seen:
            seen.add(option.value)
            merged.append(option)
    return merged


async def _listed(provider: Provider, timeout: float, providers: Sequence[Provider]) -> list[ModelOption]:
    """*provider*'s models; when listing them fails, its cached ones (none after its sign-in changed).

    The fallback provider's failure fails the whole listing, so the cached catalog stays as it is.
    """
    if provider is FALLBACK:
        return await provider.list_models(timeout)
    try:
        return await provider.list_models(timeout)
    except Exception:
        kept: list[ModelOption] = []
        if _cache is not None:
            stamp = _sign_in_mtime(providers)
            if provider.sign_in_file is None or (stamp is not None and _cache[1] == stamp):
                kept = [o for o in _cache[2] if o.backend == provider.name]
        if kept or provider.sign_in_file is None:
            log.warning("Could not list models from %s; keeping %d cached model(s)", provider.cli, len(kept),
                        exc_info=True)
        else:
            log.debug("Could not list models from %s", provider.cli, exc_info=True)
        return kept


def with_local_models(options: list[ModelOption], local: dict | None, providers: Sequence[Provider]) -> list[ModelOption]:
    """*options* and, after them, the instance's local models (``claub.yaml`` ``local_models``) as ``local/<id>``,
    labelled from the config, when the instance uses the local provider."""
    if not local or not any(p.name == "local" for p in providers):
        return list(options)
    seen = {o.value for o in options}
    extra = [option(f"local/{name}", spec.get("label") or name) for name, spec in (local.get("models") or {}).items()
             if f"local/{name}" not in seen]
    return [*options, *extra]


def with_pins(options: list[ModelOption], pinned: Sequence[str]) -> list[ModelOption]:
    """*options* with those named in *pinned* marked and first, in *pinned*'s order; the rest keep theirs."""
    rank = {value: i for i, value in enumerate(pinned)}
    first = sorted((o for o in options if o.value in rank), key=lambda o: rank[o.value])
    return [replace(o, pinned=True) for o in first] + [replace(o, pinned=False) for o in options if o.value not in rank]
