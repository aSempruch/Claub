"""Codex (``codex-acp``) process implementation over ``AcpAgentProcess``.

Drives the official ACP adapter for the Codex CLI (``@agentclientprotocol/codex-acp``, which bundles
its own ``codex``) so OpenAI models run under the machine's own Codex sign-in (ChatGPT plan or API key,
``codex login`` there). Claub's prompt goes in as ACP ``systemPrompt`` (append mode, which Codex adds to
its developer instructions), the topic's other folders as ``additionalDirectories``, and the model and
reasoning effort as session config options. Account quota comes from the adapter's ``quota/status``
on the same connection, so no second process is needed for the usage meter.

Codex runs only on the user's own config (a machine topic, or an instance on ``runtime.claude_config:
host``): Claub's generated config confines Claude and ``agy`` with tool and file rules that Codex has no
equivalent for, so a sandboxed topic refuses a Codex model instead of running it unconfined.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .acp_client import AcpClient, AcpClosed, AcpError, AcpUpdate
from .acp_process import AcpAgentProcess
from .agent_process import ConfigurationError
from .providers import cli_model_of
from .providers.codex import FAMILY, NAME, PREFIX, USAGE_EVENT, codex_quota_reset
from .turn_events import TurnResult

log = logging.getLogger(__name__)

# Claub's effort names are Codex's own reasoning efforts (low … max); one the model lacks keeps its default.

# ``codex-acp`` modes (``INITIAL_AGENT_MODE``) for Claub's permission modes on the user's own config.
_MODE_FOR_PERMISSION = {"auto": "agent-full-access", "bypassPermissions": "agent-full-access"}
_DEFAULT_MODE = "workspace-write"

# ``codex-acp``'s mid-turn input extension: the prompt joins the running Codex turn (``{"outcome": "injected"}``).
# ``promptRequired`` makes it answer ``{"outcome": "promptRequired"}`` instead of starting a turn of its own when
# none runs, so the runtime queues the message as usual.
STEERING_METHOD = "_session/steering"
_STEER_TIMEOUT_S = 30.0

# Minimum seconds between ``quota/status`` reads per process.
_QUOTA_INTERVAL_S = 15.0

SANDBOXED_REFUSAL = (
    "Codex models run only on machine topics (or an instance on its own Claude config): "
    "this topic is sandboxed by Claub's generated config, which Codex cannot honor. "
    "Pick a Claude or Gemini model here."
)


def _pick_option(options: Sequence[Any], kinds: tuple[str, ...]) -> dict[str, Any]:
    for opt in options:
        if isinstance(opt, dict) and opt.get("kind") in kinds and isinstance(opt.get("optionId"), str):
            return {"outcome": "selected", "optionId": opt["optionId"]}
    return {"outcome": "cancelled"}


def _option_values(option: dict[str, Any]) -> set[str]:
    values: set[str] = set()
    for choice in option.get("options") or ():
        if not isinstance(choice, dict):
            continue
        if isinstance(choice.get("value"), str):
            values.add(choice["value"])
        for nested in choice.get("options") or ():  # grouped selects
            if isinstance(nested, dict) and isinstance(nested.get("value"), str):
                values.add(nested["value"])
    return values


def _config_options(resp: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        str(opt["id"]): opt
        for opt in resp.get("configOptions") or ()
        if isinstance(opt, dict) and isinstance(opt.get("id"), str)
    }


def _effort_option_id(options: dict[str, dict[str, Any]]) -> str | None:
    if "reasoning_effort" in options:
        return "reasoning_effort"
    for oid, opt in options.items():
        if opt.get("category") == "thought_level" or "effort" in oid:
            return oid
    return None


class CodexProcess(AcpAgentProcess):
    """Persistent ``codex-acp`` process for one Claub conversation."""

    backend: str = NAME
    supports_idle_compaction: bool = False

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._quota_task: asyncio.Task[None] | None = None
        self._last_quota: float = 0.0

    async def start(self, session_id: str | None = None, run_hooks: bool = True) -> None:
        if not self.host_config:
            raise ConfigurationError(SANDBOXED_REFUSAL)
        await super().start(session_id=session_id, run_hooks=run_hooks)

    def _mode(self) -> str:
        return _MODE_FOR_PERMISSION.get(self.permission_mode, _DEFAULT_MODE)

    def _extra_env(self) -> dict[str, str]:
        # No browser sign-in from a headless server; the machine signs in with ``codex login``.
        return {"NO_BROWSER": "1", "INITIAL_AGENT_MODE": self._mode()}

    def _acp_argv(self, extra_dirs: Sequence[Path]) -> list[str]:
        self._additional_dirs = [str(d) for d in extra_dirs]
        return ["codex-acp"]

    def _session_params(self, instructions: str) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if instructions:
            params["systemPrompt"] = {"mode": "append", "content": [{"type": "text", "text": instructions}]}
        dirs = getattr(self, "_additional_dirs", None)
        if dirs:
            params["additionalDirectories"] = dirs
        return params

    async def _apply_model_and_effort(
        self, client: AcpClient, session_id: str, session_resp: dict[str, Any],
    ) -> None:
        """Select the requested model, then the reasoning effort it offers, on the ACP session."""
        options = _config_options(session_resp)
        model_opt = options.get("model")
        current = model_opt.get("currentValue") if model_opt else None
        wanted = cli_model_of(self.model)
        if wanted and wanted != current:
            offered = _option_values(model_opt) if model_opt is not None else set()
            if model_opt is not None and wanted not in offered:
                # The catalog lists every Codex model; the signed-in plan may offer fewer. Say so rather
                # than answer on another model.
                raise ConfigurationError(
                    f"Codex on this machine offers no {wanted} (its plan offers {', '.join(sorted(offered))}). "
                    "Pick one of those."
                )
            else:
                try:
                    resp = await client.session_set_config_option(session_id, "model", wanted)
                    current = wanted
                    options = _config_options(resp) or options
                except AcpError as exc:
                    log.warning("Codex could not select model %r for %s: %s",
                                wanted, self.agent_name, exc.error_message)
        if self.effort:
            effort = self.effort
            oid = _effort_option_id(options)
            offered = _option_values(options[oid]) if oid else set()
            if oid and (not offered or effort in offered):
                try:
                    await client.session_set_config_option(session_id, oid, effort)
                except AcpError as exc:
                    log.debug("Codex could not set %s=%r for %s: %s", oid, effort, self.agent_name, exc.error_message)
        if isinstance(current, str) and current:
            self._turn_model = f"{PREFIX}{current}" if not current.startswith(FAMILY) else current

    @property
    def _steering_supported(self) -> bool:
        meta = self._initialized.get("_meta")
        steering = meta.get("steering") if isinstance(meta, dict) else None
        return isinstance(steering, dict) and steering.get("supported") is True

    async def steer(self, content: str) -> bool:
        """Add a message to the running chat turn through ``_session/steering``.

        Codex takes it in at its next step (after the running tool call), in the same turn, so the turn's reply
        answers both. Returns False when no steerable turn runs, the adapter lacks the extension, or the turn
        ended before Codex took the message (``promptRequired``); the runtime then queues it as a turn.
        """
        turn = self._active_turn
        client = self._client
        session_id = self._session_id
        if (turn is None or not turn.steerable or client is None or not client.is_alive or not session_id
                or not self._steering_supported):
            return False
        params = {
            "sessionId": session_id,
            "prompt": [{"type": "text", "text": content}],
            "_meta": {"steering": {"idleBehavior": "promptRequired"}},
        }
        try:
            resp = await client.call(STEERING_METHOD, params, timeout=_STEER_TIMEOUT_S)
        except (AcpError, AcpClosed, TimeoutError, OSError) as exc:
            log.warning("Codex steering failed for %s; queueing the message: %r", self.agent_name, exc)
            return False
        if resp.get("outcome") != "injected":
            log.info("Codex took no steer for %s (%s); queueing the message", self.agent_name, resp)
            return False
        log.info("Steered message into running turn (backend=%s, agent=%s, len=%d)",
                 self.backend, self.agent_name, len(content))
        return True

    def _decide_permission(self, params: dict[str, Any]) -> dict[str, Any]:
        """Codex asks only to leave its sandbox: full access never asks; otherwise refuse (unattended)."""
        options = params.get("options") or []
        if self._mode() == "agent-full-access":
            return _pick_option(options, ("allow_once", "allow_always"))
        return _pick_option(options, ("reject_once", "reject_always"))

    def _is_quota_error(self, exc: Exception) -> bool:
        if isinstance(exc, AcpError) and exc.code == -32003:
            return True
        return super()._is_quota_error(exc)

    def _on_update(self, msg: AcpUpdate) -> None:
        if msg.method == "quota/status_update":
            self._observe_quota(msg.params)
            return
        super()._on_update(msg)

    def _observe_quota(self, snapshot: dict[str, Any]) -> None:
        if self.on_rate_limit is None or not isinstance(snapshot, dict):
            return
        try:
            self.on_rate_limit({"type": USAGE_EVENT, "payload": snapshot})
        except Exception:
            log.exception("Recording Codex quota failed")

    async def _read_quota(self) -> dict[str, Any] | None:
        client = self._client
        if client is None or not client.is_alive:
            return None
        try:
            return await client.call("quota/status", {}, timeout=15.0)
        except Exception:
            log.debug("Codex quota/status failed (agent %s)", self.agent_name, exc_info=True)
            return None

    async def _quota_reset_after_limit(self) -> float | None:
        snapshot = await self._read_quota()
        if snapshot is None:
            return None
        self._observe_quota(snapshot)
        return codex_quota_reset(snapshot)

    def _after_turn_success(self, resp: dict[str, Any], result: TurnResult) -> None:
        if self.on_rate_limit is None:
            return
        now = asyncio.get_running_loop().time()
        if now - self._last_quota < _QUOTA_INTERVAL_S:
            return
        if self._quota_task is not None and not self._quota_task.done():
            return
        self._last_quota = now

        async def _refresh() -> None:
            snapshot = await self._read_quota()
            if snapshot is not None:
                self._observe_quota(snapshot)

        self._quota_task = asyncio.create_task(_refresh())

    async def stop(self, run_hooks: bool = True) -> None:
        if self._quota_task is not None and not self._quota_task.done():
            self._quota_task.cancel()
            try:
                await self._quota_task
            except asyncio.CancelledError:
                pass
        await super().stop(run_hooks=run_hooks)
