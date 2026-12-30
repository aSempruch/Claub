"""Antigravity CLI (``agy acp``) process implementation over ``AcpAgentProcess``.

Drives the unmodified ``agy`` binary over ACP JSON-RPC so Gemini models (and any other
models exposed by ``agy``) run under the user's Google AI Pro/Ultra subscription.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .acp_client import AcpClient, AcpError
from .acp_process import AcpAgentProcess, acp_mcp_servers
from .agy_policy import POLICY_ENV_VAR, build_policy, evaluate_tool_call
from .providers import cli_model_of
from .providers.agy import NAME, USAGE_EVENT, agy_quota_reset
from .turn_events import TurnResult

log = logging.getLogger(__name__)

# Map Claub effort values to ``agy`` ACP ``thought_level`` values.
_EFFORT_MAP = {
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "max": "xhigh",
}

# Minimum seconds between background ``agy usage --json`` probes per process.
_USAGE_PROBE_INTERVAL_S = 15.0

# ``agy acp`` 1.5.0 steers a running turn when given another ``session/prompt``.
_PROMPT_STEERING_VERSION = (1, 5, 0)
# ``agy acp`` 1.5.26 lazy-loads client MCP servers via ``call_mcp_tool`` unless ``_meta`` lists them eager.
_EAGER_MCP_VERSION = (1, 5, 26)
_AGY_VERSION_RE = re.compile(r"(?:^|_)(\d+)\.(\d+)\.(\d+)")


def _parse_agy_version(raw: Any) -> tuple[int, int, int] | None:
    if not isinstance(raw, str):
        return None
    match = _AGY_VERSION_RE.search(raw.strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _pick_option(options: Sequence[dict[str, Any]], kinds: tuple[str, ...]) -> dict[str, Any]:
    for opt in options:
        if isinstance(opt, dict) and opt.get("kind") in kinds and isinstance(opt.get("optionId"), str):
            return {"outcome": "selected", "optionId": opt["optionId"]}
    return {"outcome": "cancelled"}


class AgyProcess(AcpAgentProcess):
    """Persistent Antigravity CLI (``agy acp``) process for one Claub conversation."""

    backend: str = NAME
    supports_idle_compaction: bool = False

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._policy: dict[str, Any] | None = None
        self._policy_path: Path | None = None
        self._usage_task: asyncio.Task[None] | None = None
        self._last_usage_probe: float = 0.0

    def _prepare_private_assets(self, skill_roots: list[Path]) -> None:
        self._policy = None
        self._policy_path = None
        if self.host_config:
            return
        policy = build_policy(
            workspace=self.workspace,
            config_dir=self.config_dir,
            read_roots=[*skill_roots, *self.read_roots],
            add_dirs=self.add_dirs,
            granted_mcp=self.granted_mcp,
            harness_mcp=self.harness_mcp,
            allowed_tools_additional=self.allowed_tools_additional,
            disallowed_tools=self.disallowed_tools,
            mcp_servers_allowed=self.mcp_servers_allowed,
            hidden_roots=self.hidden_roots,
            subagent_tools=self.subagent_tools,
        )
        self._policy = policy
        self._policy_path = self._write_private("agy-policy", ".json", json.dumps(policy, indent=2))

    def _extra_env(self) -> dict[str, str]:
        if self._policy_path is not None:
            return {POLICY_ENV_VAR: str(self._policy_path)}
        return {}

    def _acp_argv(self, extra_dirs: Sequence[Path]) -> list[str]:
        argv = ["agy", "acp"]
        if not self.host_config:
            argv.append("--include-default-customizations=false")
        elif self.permission_mode == "auto":
            argv.append("--dangerously-skip-permissions")
        for directory in extra_dirs:
            argv.extend(["--add-dir", str(directory)])
        return argv

    @property
    def _agy_version(self) -> tuple[int, int, int] | None:
        info = self._initialized.get("agentInfo")
        return _parse_agy_version(info.get("version")) if isinstance(info, dict) else None

    @property
    def _steers_with_prompt(self) -> bool:
        version = self._agy_version
        return version is not None and version >= _PROMPT_STEERING_VERSION

    def _session_meta(self, instructions: str) -> dict[str, Any] | None:
        antigravity: dict[str, Any] = {}
        if instructions:
            antigravity["systemPrompt"] = {"append": instructions}
        version = self._agy_version
        if version is not None and version >= _EAGER_MCP_VERSION:
            eager = [s["name"] for s in acp_mcp_servers(self.granted_mcp, self.harness_mcp) if s.get("name")]
            if eager:
                antigravity["eagerMcpServers"] = eager
        return {"antigravity": antigravity} if antigravity else None

    async def _apply_model_and_effort(
        self, client: AcpClient, session_id: str, session_resp: dict[str, Any],
    ) -> None:
        """Select the requested model and thinking level on the ACP session."""
        config_options = session_resp.get("configOptions") or []
        models_block = session_resp.get("models") or {}

        available_config_models: set[str] = set()
        available_thoughts: set[str] = set()
        current_model = None
        for opt in config_options:
            if not isinstance(opt, dict):
                continue
            oid = opt.get("id")
            vals = {c.get("value") for c in (opt.get("options") or ()) if isinstance(c, dict) and isinstance(c.get("value"), str)}
            if oid == "model":
                available_config_models = vals
                current_model = opt.get("currentValue")
            elif oid == "thought_level":
                available_thoughts = vals

        available_combined = {
            m.get("modelId")
            for m in (models_block.get("availableModels") or ())
            if isinstance(m, dict) and isinstance(m.get("modelId"), str)
        }
        if not current_model and isinstance(models_block.get("currentModelId"), str):
            current_model = models_block["currentModelId"]

        wanted = cli_model_of(self.model)
        if wanted:
            try:
                if wanted in available_config_models or not available_combined:
                    resp = await client.session_set_config_option(session_id, "model", wanted)
                    current_model = wanted
                    for opt in (resp.get("configOptions") or ()):
                        if isinstance(opt, dict) and opt.get("id") == "thought_level":
                            available_thoughts = {
                                c.get("value") for c in (opt.get("options") or ())
                                if isinstance(c, dict) and isinstance(c.get("value"), str)
                            }
                elif wanted in available_combined:
                    await client.session_set_model(session_id, wanted)
                    current_model = wanted
                else:
                    # Try config option first, then legacy set_model.
                    try:
                        await client.session_set_config_option(session_id, "model", wanted)
                        current_model = wanted
                    except AcpError:
                        await client.session_set_model(session_id, wanted)
                        current_model = wanted
            except AcpError as exc:
                log.warning("agy could not select model %r for %s: %s", wanted, self.agent_name, exc.error_message)

        if self.effort:
            thought = _EFFORT_MAP.get(self.effort, self.effort)
            if not available_thoughts or thought in available_thoughts:
                try:
                    await client.session_set_config_option(session_id, "thought_level", thought)
                except AcpError as exc:
                    log.debug("agy could not set thought_level %r for %s: %s", thought, self.agent_name, exc.error_message)

        if isinstance(current_model, str) and current_model:
            self._turn_model = current_model

    def _decide_permission(self, params: dict[str, Any]) -> dict[str, Any]:
        """Enforce generated policy as defense-in-depth; auto-approve allowed calls so ACP never hangs."""
        options = params.get("options") or []
        if self.host_config:
            # Host / remote-machine topics run unattended like Claude's --permission-prompts none.
            if self.permission_mode == "auto":
                return _pick_option(options, ("allow_once", "allow_always"))
            tc = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
            name = str(tc.get("name") or "")
            if self.permission_mode == "acceptEdits" and name not in ("run_command",):
                return _pick_option(options, ("allow_once", "allow_always"))
            return _pick_option(options, ("reject_once", "reject_always"))

        # Generated config: PreToolUse hook handles denials cleanly before this runs,
        # and this callback acts as a fail-closed backstop.
        tc = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        name = str(tc.get("name") or "")
        args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
        if self._policy is None:
            return _pick_option(options, ("reject_once", "reject_always"))
        allowed, reason = evaluate_tool_call(self._policy, name, args)
        if not allowed:
            log.warning("AgyProcess ACP permission backstop denied %s (%s): %s", name, self.agent_name, reason)
            return _pick_option(options, ("reject_once", "reject_always"))
        return _pick_option(options, ("allow_once", "allow_always"))

    async def _query_agy_usage(self) -> dict[str, Any] | None:
        """Run ``agy usage --json`` (locally or on remote) without ever raising."""
        argv = ["agy", "usage", "--json"]
        if self.remote is not None:
            from .remote import remote_command, ssh_env  # noqa: PLC0415

            cmd = remote_command(self.remote, self.cwd, {}, argv, forward=False)
            cwd = self.workspace
            env = ssh_env(self._env())
        else:
            cmd = argv
            cwd = self.cwd
            env = self._env()
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                cwd=cwd,
                env=env,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=15.0)
            if proc.returncode != 0:
                log.warning("agy usage --json exited %s (agent %s)", proc.returncode, self.agent_name)
                return None
            data = json.loads(stdout.decode(errors="replace"))
            return data if isinstance(data, dict) else None
        except Exception:
            log.warning("agy usage --json probe failed", exc_info=True)
            return None

    async def _quota_reset_after_limit(self) -> float | None:
        payload = await self._query_agy_usage()
        if payload is None:
            return None
        if self.on_rate_limit is not None:
            try:
                self.on_rate_limit({"type": USAGE_EVENT, "payload": payload})
            except Exception:
                log.exception("Recording agy usage failed")
        return agy_quota_reset(payload)

    def _after_turn_success(self, resp: dict[str, Any], result: TurnResult) -> None:
        if self.on_rate_limit is None:
            return
        now = time.monotonic()
        if now - self._last_usage_probe < _USAGE_PROBE_INTERVAL_S:
            return
        if self._usage_task is not None and not self._usage_task.done():
            return
        self._last_usage_probe = now

        async def _refresh() -> None:
            payload = await self._query_agy_usage()
            if payload is not None and self.on_rate_limit is not None:
                try:
                    self.on_rate_limit({"type": USAGE_EVENT, "payload": payload})
                except Exception:
                    log.exception("Recording agy subscription usage failed")

        self._usage_task = asyncio.create_task(_refresh())

    async def stop(self, run_hooks: bool = True) -> None:
        if self._usage_task is not None and not self._usage_task.done():
            self._usage_task.cancel()
            try:
                await self._usage_task
            except asyncio.CancelledError:
                pass
        await super().stop(run_hooks=run_hooks)
