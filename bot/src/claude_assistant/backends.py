"""Model-to-backend routing: one place decides which CLI runs a given model name.

Every layer that talks about models (``claub.yaml``, topic settings, conversation overrides,
Discord ``/model``, voice models, one-shots) passes a plain string. Routing from that string
keeps the configuration and wire protocol uniform while letting each conversation pick its
backend:

- ``gemini-*`` routes to the Antigravity CLI (``agy``) over ACP.
- ``agy/<model>`` routes to ``agy`` with ``<model>`` (so any model ``agy`` offers can be
  addressed explicitly, e.g. ``agy/claude-opus-5-5`` or ``agy/gemini-4-neon``).
- ``gpt-*`` routes to Codex (``codex-acp``, the ACP adapter for the Codex CLI), and
  ``codex/<model>`` to Codex with ``<model>`` (``codex/`` alone: Codex's own default model).
- Everything else (``opus``, ``sonnet``, ``haiku``, ``claude-*``, ``None``) routes to
  Claude Code (``claude``).
"""
from __future__ import annotations

BACKEND_CLAUDE = "claude"
BACKEND_AGY = "agy"
BACKEND_CODEX = "codex"
BACKENDS = (BACKEND_CLAUDE, BACKEND_AGY, BACKEND_CODEX)

_AGY_PREFIX = "agy/"
_GEMINI_PREFIX = "gemini-"
_CODEX_PREFIX = "codex/"
_GPT_PREFIX = "gpt-"


def parse_model(model: str | None) -> tuple[str, str | None]:
    """Return ``(backend, cli_model)`` for a Claub model name.

    ``cli_model`` is the model identifier handed to that backend's CLI (or ``None``
    when no explicit model was given).
    """
    if not model or not isinstance(model, str):
        return BACKEND_CLAUDE, None
    cleaned = model.strip()
    if not cleaned:
        return BACKEND_CLAUDE, None
    lowered = cleaned.lower()
    if lowered.startswith(_AGY_PREFIX):
        rest = cleaned[len(_AGY_PREFIX):].strip()
        return BACKEND_AGY, rest or None
    if lowered.startswith(_GEMINI_PREFIX):
        return BACKEND_AGY, cleaned
    if lowered.startswith(_CODEX_PREFIX):
        rest = cleaned[len(_CODEX_PREFIX):].strip()
        return BACKEND_CODEX, rest or None
    if lowered.startswith(_GPT_PREFIX):
        return BACKEND_CODEX, cleaned
    return BACKEND_CLAUDE, cleaned


def backend_of(model: str | None) -> str:
    """Which backend runs *model* (``"claude"``, ``"agy"`` or ``"codex"``)."""
    return parse_model(model)[0]


def cli_model_of(model: str | None) -> str | None:
    """The backend-native model identifier extracted from *model*."""
    return parse_model(model)[1]
