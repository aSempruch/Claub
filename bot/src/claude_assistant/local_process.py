"""Claude Code on the instance's own model server (``local/<model>``, ``claub.yaml`` ``local_models``).

The CLI talks to Claub's local model proxy (``local_llm.LocalModelProxy``) as if it were Anthropic's API: the proxy's
``/llm/<conversation>`` base on the embedded server (here, or through a machine's forwarded port), with the
conversation's harness token as its key. The proxy swaps in the model server's own key, wakes its computer and reports
progress to the turn. Everything else is an ordinary Claude Code process, generated config and its rules included, so
an agent's topic can run a local model held to the same tools and files as on a cloud one.

Its environment drops any Anthropic credential (none reaches the model server) and names the model for every role
Claude Code has (main, subagents, the small model), with the model's context window, so no call goes elsewhere.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .claude_process import AgentProcess
from .providers import cli_model_of
from .providers.local import NAME

# Credentials Claude Code would otherwise send; none of them may reach the local server.
_DROPPED = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_BASE_URL",
            "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX")


@dataclass(frozen=True)
class LocalEndpoint:
    """Where a process reaches a local model: the proxy's base URL for its conversation, the token it sends, and the
    model's id (as its server knows it) and limits."""

    base_url: str
    token: str
    model: str
    label: str
    context: int
    output: int
    vision: bool = False

    def claude_env(self) -> dict[str, str]:
        """Claude Code's environment for this endpoint."""
        return {
            "ANTHROPIC_BASE_URL": self.base_url,
            "ANTHROPIC_AUTH_TOKEN": self.token,
            "ANTHROPIC_MODEL": self.model,
            "ANTHROPIC_DEFAULT_OPUS_MODEL": self.model,
            "ANTHROPIC_DEFAULT_SONNET_MODEL": self.model,
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": self.model,
            "ANTHROPIC_SMALL_FAST_MODEL": self.model,
            "CLAUDE_CODE_SUBAGENT_MODEL": self.model,
            "CLAUDE_CODE_MAX_CONTEXT_TOKENS": str(self.context),
            "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(self.output),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            # A local model answers slowly (a sleeping computer, a long prompt): never give up on it early.
            "API_TIMEOUT_MS": str(3_600_000),
        }


class LocalClaudeProcess(AgentProcess):
    """A Claude Code process whose model is a local one (``local/<model>``)."""

    backend: str = NAME

    def __init__(self, *args: Any, local: LocalEndpoint | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if local is None:
            raise ValueError("a local model's process needs its endpoint")
        self.local = local

    def _cli_model(self) -> str | None:
        return cli_model_of(self.model)

    def _context_window(self, result_event: dict, model: str | None) -> int | None:
        return super()._context_window(result_event, model) or self.local.context

    def _env(self) -> dict[str, str]:
        env = super()._env()
        for key in _DROPPED:
            env.pop(key, None)
        env.update(self.local.claude_env())
        return env

    def _claub_env(self) -> dict[str, str]:
        env = super()._claub_env()
        if self.remote is not None:
            # A machine's own login would otherwise answer: point it at the proxy through the forwarded port.
            env.update(self.local.claude_env())
        return env

    @property
    def turn_model(self) -> str | None:
        """The local model (its server reports a file path as the model)."""
        return self.model if self._turn_model else None
