"""OpenCode (``opencode acp``): how a private machine runs a local model (``local/<model>``).

Claub gives OpenCode everything it needs in ``OPENCODE_CONFIG_CONTENT``, merged over the machine's own config: an
OpenAI-compatible provider ``local`` whose base is Claub's local model proxy for this conversation (through the
machine's forwarded port, ``local_llm``) with the conversation's harness token as its key and the model's limits,
that one model as the default and small model, and Claub's prompt as an instructions file in the process's private
files (the machine's run folder, mounted there at the same path). The topic's other folders go in as
``additionalDirectories``, the effort as the session's ``effort`` config option. It runs only on a machine (its own
config, ``host_config``): Claub's generated config holds Claude and ``agy`` to tool and file rules OpenCode has no
equivalent for.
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
from .local_process import LocalEndpoint
from .providers.local import NAME, PREFIX

log = logging.getLogger(__name__)

# OpenCode's inline config, merged over the machine's own (``~/.config/opencode``).
CONFIG_ENV = "OPENCODE_CONFIG_CONTENT"

SANDBOXED_REFUSAL = (
    "OpenCode runs only on machine topics: this topic is sandboxed by Claub's generated config, which OpenCode "
    "cannot honor."
)
# OpenCode's id of the provider Claub defines for it.
PROVIDER = "local"


class OpenCodeProcess(AcpAgentProcess):
    """Persistent ``opencode acp`` process for one Claub conversation."""

    backend: str = NAME
    supports_compaction: bool = True
    supports_idle_compaction: bool = False

    def __init__(self, *args: Any, local: LocalEndpoint | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if local is None:
            raise ValueError("a local model's process needs its endpoint")
        self.local = local
        self._prompt_path: Path | None = None
        self._additional_dirs: list[str] = []

    async def start(self, session_id: str | None = None, run_hooks: bool = True) -> None:
        if not self.host_config:
            raise ConfigurationError(SANDBOXED_REFUSAL)
        await super().start(session_id=session_id, run_hooks=run_hooks)

    def _prepare_private_assets(self, skill_roots: list[Path]) -> None:
        self._prompt_path = (self._write_private("opencode-prompt", ".md", self._instructions)
                             if self._instructions else None)

    def _model_id(self) -> str:
        """OpenCode's ``<provider>/<model>`` for the local model."""
        return f"{PROVIDER}/{self.local.model}"

    def config(self) -> dict[str, Any]:
        """What ``OPENCODE_CONFIG_CONTENT`` carries (see the module)."""
        local = self.local
        model = {"name": local.label, "tool_call": True, "reasoning": True,
                 "limit": {"context": local.context, "output": local.output},
                 "modalities": {"input": ["text", "image"] if local.vision else ["text"], "output": ["text"]},
                 "variants": {e: {"reasoningEffort": e} for e in ("low", "medium", "high", "xhigh")}}
        config: dict[str, Any] = {
            "autoupdate": False, "share": "disabled",
            "enabled_providers": [PROVIDER], "model": self._model_id(), "small_model": self._model_id(),
            "provider": {PROVIDER: {
                "name": "Local (Claub)", "npm": "@ai-sdk/openai-compatible",
                "options": {"baseURL": f"{local.base_url}/v1", "apiKey": local.token,
                            "timeout": False, "headerTimeout": False, "chunkTimeout": 86_400_000},
                "models": {local.model: model},
            }},
        }
        if self._prompt_path is not None:
            config["instructions"] = [str(self._prompt_path)]
        return config

    def _extra_env(self) -> dict[str, str]:
        return {CONFIG_ENV: json.dumps(self.config(), separators=(",", ":")), "OPENCODE_DISABLE_AUTOUPDATE": "1",
                "OPENCODE_DISABLE_MODELS_FETCH": "1"}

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
        wanted = self._model_id()
        if wanted != current:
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
        if isinstance(current, str) and current.startswith(f"{PROVIDER}/"):
            self._turn_model = f"{PREFIX}{current[len(PROVIDER) + 1:]}"

    def _decide_permission(self, params: dict[str, Any]) -> dict[str, Any]:
        """A machine's processes run unattended (``auto``): allow what its own config asks about; otherwise refuse."""
        options = params.get("options") or []
        if self.permission_mode in ("auto", "bypassPermissions"):
            return _pick_option(options, ("allow_once", "allow_always"))
        return _pick_option(options, ("reject_once", "reject_always"))
