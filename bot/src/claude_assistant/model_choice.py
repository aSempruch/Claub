"""Which model and effort level a conversation's process runs with.

``resolve_model`` and ``resolve_effort`` are the one place both are worked out, from the conversation's own
overrides, its topic's (inherited) settings and the instance's defaults. ``ModelChoice`` reads and writes those
overrides for the runtime (``AgentRuntime.models``), which builds processes and compares live ones with them.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping

from claude_assistant.config import AssistantConfig, validate_model
from claude_assistant.store import Store
from claude_assistant.store.topics import ResolvedSettings


def resolve_model(
    config: AssistantConfig, settings: ResolvedSettings | None, override: str | None
) -> str | None:
    """Model a process runs with: conversation override → /model channel default → topic's → global.

    Single source of truth, shared by process construction and the live-process
    comparison in ``_process_for``. If those two resolutions drifted, a
    ``/model`` change could silently never trigger a restart (or trigger one on
    every message), so they must not be computed independently.
    """
    return validate_model(
        override or (settings.channel_model if settings else None) or (settings.model if settings else None)
        or config.model
    )


# The effort a call runs on when its conversation names none: a voice copy answers fast.
VOICE_EFFORT = "medium"
_VARIANT_SUFFIX = re.compile(r"\[.*]$")
_CLAUDE_EFFORT_WORDS = frozenset({"low", "medium", "high", "xhigh", "max"})


def model_default_effort(model: str | None, model_efforts: Mapping[str, str] | None) -> str | None:
    """Look up a per-model default effort level for *model*.

    Checks exact match first, then strips any ``[variant]`` suffix (e.g. ``opus[1m]``), and
    for bare ``claude-<family>-...`` ids also falls back to the CLI family alias (``opus``,
    ``sonnet``, ``haiku``, ``fable``) so a rule on ``opus`` covers ``claude-opus-5-5`` too.
    """
    if not model or not model_efforts:
        return None
    if model in model_efforts:
        return model_efforts[model]
    base = _VARIANT_SUFFIX.sub("", model)
    if base in model_efforts:
        return model_efforts[base]
    if base.startswith("claude-"):
        parts = [p for p in base.split("-")[1:] if not (len(p) == 8 and p.isdigit())]
        if len(parts) > 1 and parts[-1] in _CLAUDE_EFFORT_WORDS:
            parts = parts[:-1]
        words = [p for p in parts if p and not p.isdigit()]
        if len(words) == 1 and words[0] in model_efforts:
            return model_efforts[words[0]]
    return None


def resolve_effort(
    config: AssistantConfig,
    settings: ResolvedSettings | None,
    model: str | None,
    *,
    model_override: str | None = None,
    effort_override: str | None = None,
    model_efforts: Mapping[str, str] | None = None,
) -> str | None:
    """Effort level a process runs with (single source of truth for build and fingerprint):

    1. Conversation's own ``effort_override``
    2. Per-model default when the conversation overrode the model (beats the topic's own model's effort)
    3. Topic's own/inherited ``effort``
    4. Per-model default for the effective model (beats the instance's global default)
    5. Instance default (``config.effort``)
    """
    if effort_override:
        return effort_override
    per_model = model_default_effort(model, model_efforts)
    if model_override and per_model:
        return per_model
    if settings and settings.effort:
        return settings.effort
    if per_model:
        return per_model
    return config.effort


class ModelChoice:
    """A conversation's model and effort level: its overrides, its topic's ``/model`` default and what they resolve
    to (``resolve_model``, ``resolve_effort``)."""

    def __init__(
        self, *, config: AssistantConfig, store: Store,
        settings_for: Callable[..., ResolvedSettings | None],
    ) -> None:
        """*settings_for* gives a conversation's resolved topic settings (``AgentRuntime.settings_for``)."""
        self.config = config
        self.store = store
        self._settings_for = settings_for
        # Per-model default effort levels (``ReachEngine.model_efforts``).
        self.model_efforts: Callable[[], Mapping[str, str]] = lambda: {}

    def model_override(self, name: str, conv: str | None = None) -> str | None:
        """``/model`` override for a conversation: its own, else its channel's default (``channel_model``)."""
        settings = self._settings_for(name, conv)
        return (self.conversation_model(conv) if conv else None) or (settings.channel_model if settings else None)

    def agent_model(self, agent: str) -> str | None:
        """The agent's channel-default ``/model`` (``channel_model`` of its topic), not its configured model."""
        topic = self.store.topics.by_agent(agent)
        return topic.settings.get("channel_model") if topic else None

    def topic_model(self, agent: str) -> str | None:
        """The model the agent's topic sets, under any /model."""
        settings = self._settings_for(agent)
        return settings.model if settings else None

    def set_agent_model(self, agent: str, model: str | None) -> None:
        self.store.topics.set_setting(self.store.topics.id_of(agent), "channel_model", model, actor="discord:/model")

    def conversation_model(self, conv: str | None) -> str | None:
        """The conversation's own ``/model``, if it has one."""
        if conv is None:
            return None
        conversation = self.store.conversations.get(conv)
        return conversation.model_override if conversation else None

    def set_conversation_model(self, conv: str, model: str | None) -> None:
        self.store.conversations.set_model_override(conv, model)

    def conversation_voice_model(self, conv: str | None) -> str | None:
        """The conversation's own voice model (its calls'), if it has one."""
        conversation = self.store.conversations.get(conv) if conv else None
        return conversation.voice_model_override if conversation else None

    def set_conversation_voice_model(self, conv: str, model: str | None) -> None:
        """A call already running keeps its model; the next one starts on this."""
        self.store.conversations.set_voice_model_override(conv, model)

    def conversation_voice_effort(self, conv: str | None, settings: ResolvedSettings | None = None) -> str:
        """The effort its calls run on: its own, else its topic's (inherited) ``voice.effort`` (*settings*), else
        medium (a voice copy answers fast)."""
        conversation = self.store.conversations.get(conv) if conv else None
        return ((conversation.voice_effort_override if conversation else None)
                or ((settings.voice or {}).get("effort") if settings else None) or VOICE_EFFORT)

    def set_conversation_voice_effort(self, conv: str, effort: str | None) -> None:
        """A call already running keeps its effort; the next one starts on this."""
        self.store.conversations.set_voice_effort_override(conv, effort)

    def conversation_effort(self, conv: str | None) -> str | None:
        """The conversation's own effort level, if it has one."""
        conversation = self.store.conversations.get(conv) if conv else None
        return conversation.effort_override if conversation else None

    def set_conversation_effort(self, conv: str, effort: str | None) -> None:
        self.store.conversations.set_effort_override(conv, effort)

    def effective_model(self, agent_name: str, conv: str | None = None) -> str | None:
        """Model for a conversation: thread override → its topic's (inherited) → global."""
        return resolve_model(
            self.config, self._settings_for(agent_name, conv), self.conversation_model(conv)
        )

    def effective_effort(self, agent_name: str, conv: str | None = None) -> str | None:
        """Effort level for a conversation: override → model default (when model overridden) → topic → model default → global."""
        settings = self._settings_for(agent_name, conv)
        conv_model = self.conversation_model(conv)
        model = resolve_model(self.config, settings, conv_model)
        return resolve_effort(
            self.config, settings, model,
            model_override=conv_model,
            effort_override=self.conversation_effort(conv),
            model_efforts=self.model_efforts(),
        )
