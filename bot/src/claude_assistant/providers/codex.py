"""Codex (``codex-acp``, the ACP adapter for the Codex CLI): ``gpt-*`` and ``codex/<model>``.

The adapter reports its catalog in ``session/options`` without a sign-in; its ``gpt-*`` ids route to
Codex as they are. It answers ACP ``quota/status`` (and pushes ``quota/status_update``) with ``pools``
of ``meters``: ``usedPercent``, an ISO-8601 duration ``window`` (``PT5H``, ``P7D``) and ISO-8601
``resetsAt``; the ``codex`` pool is the plan's own allowance.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from typing import TYPE_CHECKING

from ..acp_client import AcpClient
from . import ModelOption, Provider, ProviderUsage, Window, backend_of, iso_timestamp, number, option

if TYPE_CHECKING:
    from ..codex_process import CodexProcess

NAME = "codex"
PREFIX = "codex/"
FAMILY = "gpt-"
USAGE_EVENT = "codex_quota"
USAGE_LABEL = "Codex"

# ISO-8601 durations of Codex's meters, as Claub's window names.
_CODEX_WINDOWS = {"PT5H": "five_hour", "P7D": "seven_day", "P1W": "seven_day", "PT168H": "seven_day"}


def _process_class() -> type[CodexProcess]:
    from ..codex_process import CodexProcess  # noqa: PLC0415 (codex_process imports this package)

    return CodexProcess


def available() -> bool:
    """Whether the Codex ACP adapter is installed on this server."""
    return shutil.which("codex-acp") is not None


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
        value = slug if backend_of(slug) == NAME else f"{PREFIX}{slug}"
        name = str(choice.get("name") or slug)
        label = f"GPT-{name}" if name[:1].isdigit() else name
        out.append(option(value, label, choice.get("description")))
    return out


async def _codex_models(timeout: float) -> list[ModelOption]:
    if shutil.which("codex-acp") is None:
        return []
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


def from_codex_quota(snapshot: dict, now: float) -> ProviderUsage | None:
    """Parse a ``codex-acp`` ``quota/status`` snapshot into a ``ProviderUsage``; None without the plan's pool."""
    pools = snapshot.get("pools")
    if not isinstance(pools, list):
        return None
    pool = next((p for p in pools if isinstance(p, dict) and p.get("poolId") == "codex"), None)
    if pool is None:
        return None
    windows: dict[str, Window] = {}
    for meter in pool.get("meters") or ():
        if not isinstance(meter, dict):
            continue
        target = _CODEX_WINDOWS.get(str(meter.get("window") or "").upper())
        used = number(meter.get("usedPercent"))
        if target is None or used is None:
            continue
        resets = iso_timestamp(meter.get("resetsAt"))
        if resets is None:
            resets = now + (5 * 3600 if target == "five_hour" else 7 * 86400)
        windows[target] = Window(max(0.0, round(used / 100.0, 6)), resets)
    return ProviderUsage(USAGE_LABEL, windows, now) if windows else None


def _usage_from_event(event: dict, now: float) -> ProviderUsage | None:
    payload = event.get("payload")
    return from_codex_quota(payload, now) if isinstance(payload, dict) else None


def codex_quota_reset(snapshot: dict) -> float | None:
    """When a ``quota/status`` snapshot shows used-up meters, the latest of their resets (each must reset)."""
    resets: list[float] = []
    for pool in snapshot.get("pools") or ():
        if not isinstance(pool, dict):
            continue
        for meter in pool.get("meters") or ():
            if not isinstance(meter, dict):
                continue
            used = number(meter.get("usedPercent"))
            ts = iso_timestamp(meter.get("resetsAt"))
            if used is not None and used >= 100 and ts is not None:
                resets.append(ts)
    return max(resets) if resets else None


CODEX = Provider(
    name=NAME,
    cli="codex-acp",
    prefix=PREFIX,
    families=(FAMILY,),
    process_class=_process_class,
    available=available,
    list_models=_codex_models,
    sign_in_file=None,
    credentials_message=("Codex rejected the machine's credentials (`codex login status` there says which; "
                         "`codex login --device-auth` signs in again). Renew them and retry."),
    # One-shots for a conversation on Codex run on the fallback provider's CLI.
    triage_model=None,
    triage_argv=None,
    usage_event=USAGE_EVENT,
    read_usage=_usage_from_event,
    usage_key=NAME,
    usage_label=USAGE_LABEL,
)
