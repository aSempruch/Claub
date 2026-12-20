"""OpenCode (``opencode acp``) process implementation over ``AcpAgentProcess``.

OpenCode runs on its machine's own config (``~/.config/opencode``: providers, keys, permissions), which is how a
private machine keeps its conversations on a local model. Claub's prompt reaches it as an instructions file in the
process's private files (the machine's run folder, mounted there at the same path), named by
``OPENCODE_CONFIG_CONTENT``, which OpenCode merges over the machine's config; the topic's other folders go in as
``additionalDirectories``, the model and effort as the session's ``model`` and ``effort`` config options. It runs
only where the machine's own config applies (a machine topic, or an instance on the user's own config): Claub's
generated config holds Claude and ``agy`` to tool and file rules OpenCode has no equivalent for.
"""
from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .acp_client import AcpClient, AcpError
from .acp_process import AcpAgentProcess
from .agent_process import ConfigurationError
from .codex_process import _config_options, _effort_option_id, _option_values, _pick_option
from .providers import cli_model_of
from .providers.opencode import NAME, PREFIX

log = logging.getLogger(__name__)

# OpenCode's inline config, merged over the machine's own (``~/.config/opencode``).
CONFIG_ENV = "OPENCODE_CONFIG_CONTENT"

SANDBOXED_REFUSAL = (
    "OpenCode models run only on machine topics (or an instance on its own Claude config): "
    "this topic is sandboxed by Claub's generated config, which OpenCode cannot honor. "
    "Pick a Claude or Gemini model here."
)


class OpenCodeProcess(AcpAgentProcess):
    """Persistent ``opencode acp`` process for one Claub conversation."""

    backend: str = NAME
    supports_idle_compaction: bool = False

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._prompt_path: Path | None = None
        self._additional_dirs: list[str] = []

    async def start(self, session_id: str | None = None, run_hooks: bool = True) -> None:
        if not self.host_config:
            raise ConfigurationError(SANDBOXED_REFUSAL)
        await super().start(session_id=session_id, run_hooks=run_hooks)

    def _prepare_private_assets(self, skill_roots: list[Path]) -> None:
        self._prompt_path = (self._write_private("opencode-prompt", ".md", self._instructions)
                             if self._instructions else None)

    def _extra_env(self) -> dict[str, str]:
        config: dict[str, Any] = {"autoupdate": False, "share": "disabled"}
        if self._prompt_path is not None:
            config["instructions"] = [str(self._prompt_path)]
        return {CONFIG_ENV: json.dumps(config, separators=(",", ":")), "OPENCODE_DISABLE_AUTOUPDATE": "1"}

    def _acp_argv(self, extra_dirs: Sequence[Path]) -> list[str]:
        self._additional_dirs = [str(d) for d in extra_dirs]
        return ["opencode", "acp"]

    def _session_params(self, instructions: str) -> dict[str, Any]:
        return {"additionalDirectories": self._additional_dirs} if self._additional_dirs else {}

    async def _apply_model_and_effort(
        self, client: AcpClient, session_id: str, session_resp: dict[str, Any],
    ) -> None:
        """Select the requested model, then the effort it offers, on the ACP session."""
        options = _config_options(session_resp)
        model_opt = options.get("model")
        current = model_opt.get("currentValue") if model_opt else None
        wanted = cli_model_of(self.model)
        if wanted and wanted != current:
            offered = _option_values(model_opt) if model_opt is not None else set()
            if wanted not in offered:
                # The machine's own config decides its models; say so rather than answer on another one.
                raise ConfigurationError(
                    f"OpenCode on this machine offers no {wanted} (it offers {', '.join(sorted(offered)) or 'none'}). "
                    "Pick one of those."
                )
            resp = await client.session_set_config_option(session_id, "model", wanted)
            current = wanted
            options = _config_options(resp) or options
        if self.effort:
            oid = _effort_option_id(options)
            offered = _option_values(options[oid]) if oid else set()
            if oid and self.effort in offered:
                try:
                    await client.session_set_config_option(session_id, oid, self.effort)
                except AcpError as exc:
                    log.debug("OpenCode could not set %s=%r for %s: %s", oid, self.effort, self.agent_name,
                              exc.error_message)
        if isinstance(current, str) and current:
            self._turn_model = f"{PREFIX}{current}"

    def _decide_permission(self, params: dict[str, Any]) -> dict[str, Any]:
        """A machine's processes run unattended (``auto``): allow what its own config asks about; otherwise refuse."""
        options = params.get("options") or []
        if self.permission_mode in ("auto", "bypassPermissions"):
            return _pick_option(options, ("allow_once", "allow_always"))
        return _pick_option(options, ("reject_once", "reject_always"))
