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

import shutil
from pathlib import Path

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


def authentication_message(backend: str | None = None) -> str:
    """What to tell the user when *backend*'s CLI rejected the server's credentials."""
    if backend == BACKEND_AGY:
        return ("Antigravity (Gemini) rejected this server's credentials (`agy acp --login` on the server). "
                "Renew them and retry.")
    if backend == BACKEND_CODEX:
        return ("Codex rejected the machine's credentials (`codex login status` there says which; "
                "`codex login --device-auth` signs in again). Renew them and retry.")
    return ("Claude rejected this server's credentials (`claude auth status` on the server says which). "
            "Renew them and restart Claub.")


# The CLI's alias, so the one-shot calls follow the newest Haiku that Claude Code knows.
DEFAULT_TRIAGE_MODEL = "haiku"
DEFAULT_AGY_TRIAGE_MODEL = "gemini-4-hydrogen-low"


def agy_available() -> bool:
    """Whether the Antigravity CLI is installed and signed in on this server."""
    if shutil.which("agy") is None:
        return False
    return (Path.home() / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").is_file()


def triage_model_for(default_model: str | None, backend: str | None) -> str | None:
    """Small one-shot model for a conversation on *backend*.

    When no custom ``CLAUB_HEARTBEAT_MODEL`` overrides the default and ``agy`` is signed in,
    conversations running on ``agy`` use a fast Gemini model directly instead of consuming
    Claude quota (or failing when Claude's session limit is exhausted).
    """
    if backend == BACKEND_AGY and default_model == DEFAULT_TRIAGE_MODEL and agy_available():
        return DEFAULT_AGY_TRIAGE_MODEL
    return default_model


def triage_argv(model: str | None, prompt: str, extra_args: tuple[str, ...]) -> list[str] | None:
    """Command line of the one-shot triage CLI for *model*, or ``None`` when there is nothing to run."""
    backend, cli_model = parse_model(model)
    if backend == BACKEND_AGY:
        if not prompt.strip():
            return None
        # ``agy -p`` takes a prompt string as its flag argument; piping stdin without ``-p``
        # runs non-interactively in print mode while keeping the prompt out of argv.
        return [
            "agy", "--output-format", "text", "--disable-slash-commands",
            *(("--model", cli_model) if cli_model else ()),
        ]
    return ["claude", "-p", *(("--model", cli_model) if cli_model else ()), "--no-session-persistence", *extra_args]


def triage_fallback_model(model: str | None) -> str | None:
    """The other backend's triage model to retry on when *model* hit a usage limit (``None``: no other CLI here)."""
    backend = backend_of(model)
    if backend == BACKEND_CLAUDE and agy_available():
        return DEFAULT_AGY_TRIAGE_MODEL
    if backend == BACKEND_AGY and shutil.which("claude") is not None:
        return DEFAULT_TRIAGE_MODEL
    return None
