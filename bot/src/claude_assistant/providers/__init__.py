"""The CLIs Claub runs conversations on, one module each, and the model-name routing between them.

Every layer that talks about models (``claub.yaml``, topic settings, conversation overrides,
Discord ``/model``, voice models, one-shots) passes a plain string. Routing from that string
keeps the configuration and wire protocol uniform while letting each conversation pick its
provider:

- ``gemini-*`` routes to the Antigravity CLI (``agy``, ``agy.py``) over ACP.
- ``agy/<model>`` routes to ``agy`` with ``<model>`` (so any model ``agy`` offers can be
  addressed explicitly, e.g. ``agy/claude-opus-5-5`` or ``agy/gemini-4-neon``).
- ``gpt-*`` routes to Codex (``codex-acp``, the ACP adapter for the Codex CLI, ``codex.py``), and
  ``codex/<model>`` to Codex with ``<model>`` (``codex/`` alone: Codex's own default model).
- Everything else (``opus``, ``sonnet``, ``haiku``, ``claude-*``, ``None``) routes to
  Claude Code (``claude``, ``claude.py``).

A ``Provider`` describes one CLI: the model names it claims, its process class, how it lists its
models and reads its usage, its credential message, one-shot (triage) model and command line, voice
model keys, built-in tool names and usage-limit notices. Generic modules look a provider up by model
(``provider_for``) or by its stored name (``named``), or iterate ``PROVIDERS``, which they read when they
use it: a different entry point may add its own provider before the instance starts (``register``).

Layering: this package imports no process module when it loads; a provider's process class is
imported when a process is built (``Provider.process_class``), so process modules (and the modules
they import, such as ``turn_events`` and ``usage_limit``) import from here freely. The types a
provider returns (``ModelOption``, ``Window``, ``ProviderUsage``) live here, above the provider
modules, which import them from this package.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..agent_process import AgentProcessProtocol

# Discord caps an autocomplete choice's display name at 100 characters.
_LABEL_LIMIT = 100
# The usage windows Claub shows, by name.
WINDOWS = ("five_hour", "seven_day")


@dataclass(frozen=True)
class ModelOption:
    value: str  # what /model receives and Claub's model routing accepts
    label: str  # what the autocomplete menu shows
    pinned: bool = False  # set by ``model_catalog.with_pins``

    @property
    def backend(self) -> str:
        return backend_of(self.value)


def option(value: str, name: str | None, description: str | None = None) -> ModelOption:
    """A listed model, its label made of *name* (else *value*) and *description*, cut to Discord's limit."""
    label = " — ".join(p for p in (name or value, description) if p)
    if len(label) > _LABEL_LIMIT:
        label = label[: _LABEL_LIMIT - 1] + "…"
    return ModelOption(value, label)


@dataclass(frozen=True)
class Window:
    utilization: float  # a fraction, 0.0 to 1.0 (more past the limit)
    resets_at: float  # Unix seconds


@dataclass(frozen=True)
class ProviderUsage:
    label: str
    windows: dict[str, Window]
    observed_at: float
    used_at: float | None = None  # when the user last messaged a conversation on this provider

    def to_json(self) -> dict[str, Any]:
        body: dict[str, Any] = {"label": self.label, "observed_at": self.observed_at}
        for name in WINDOWS:
            window = self.windows.get(name)
            body[name] = None if window is None else {
                "utilization": window.utilization, "resets_at": window.resets_at,
            }
        if self.used_at is not None:
            body["used_at"] = self.used_at
        return body


def number(value: object) -> float | None:
    """*value* as a float when it is a JSON number (not a bool), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def iso_timestamp(value: object) -> float | None:
    """An ISO-8601 time string as Unix seconds, else None."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


@dataclass(eq=False)
class Provider:
    """What is specific to one CLI that runs conversations."""

    # The stored backend id (sessions' ``backend``) and the processes' ``backend``.
    name: str
    # The CLI's command, as log lines name it.
    cli: str
    # ``<prefix><model>`` runs ``<model>`` on this CLI (``<prefix>`` alone: the CLI's default model).
    prefix: str | None
    # Model names starting with one of these run on this CLI as they are.
    families: tuple[str, ...]
    # The process class a conversation on this CLI runs in.
    process_class: Callable[[], type[AgentProcessProtocol]]
    # Whether the CLI is installed (and signed in) on this server.
    available: Callable[[], bool]
    # The models the CLI offers; raises when listing them fails.
    list_models: Callable[[float], Awaitable[list[ModelOption]]]
    # The file the CLI's sign-in writes: when it changes the cached model list is listed again and a
    # failed listing keeps no cached models (None: listing does not depend on a sign-in).
    sign_in_file: Callable[[], Path] | None
    # What to tell the user when the CLI rejected the server's credentials.
    credentials_message: str
    # The one-shot (triage) model on this CLI (None: one-shots run on the fallback provider's CLI).
    triage_model: str | None
    # The one-shot command line for a CLI model, prompt and extra arguments (None: no one-shot CLI).
    triage_argv: Callable[[str | None, str, tuple[str, ...]], list[str] | None] | None
    # The type of the event a process reports the plan's usage in, and its parser.
    usage_event: str
    read_usage: Callable[[dict, float], ProviderUsage | None]
    # The provider's key in the usage frame's ``providers`` and its label there.
    usage_key: str
    usage_label: str
    # Keys of ``voice_models`` for a conversation on this CLI, first found wins (none: the fallback's).
    voice_model_keys: tuple[str, ...] = ()
    # The argument that best says what a call of a built-in tool is about, by tool name.
    tool_detail_keys: Mapping[str, str] = field(default_factory=dict)
    # Built-in tools' arguments that name a file.
    tool_path_keys: frozenset[str] = frozenset()
    # Built-in tools that change a file.
    changing_tools: frozenset[str] = frozenset()
    # Patterns (regular expressions, matched case-insensitively at the start of a turn's last text)
    # of the CLI's notice that the plan's usage limit stopped it.
    limit_notices: tuple[str, ...] = ()


def listing_order(providers: Sequence[Provider] | None = None) -> tuple[Provider, ...]:
    """*providers* (default ``PROVIDERS``) with the fallback first: the order of the model list and of
    messages naming them all."""
    return (FALLBACK, *(p for p in (PROVIDERS if providers is None else providers) if p is not FALLBACK))


def choose(names: object, context: str) -> tuple[Provider, ...]:
    """The providers an instance uses: the ``PROVIDERS`` named in *names* (a list of provider names), in
    ``PROVIDERS`` order. The fallback cannot be left out: it runs every model no other provider claims and the
    one-shot calls."""
    known = [p.name for p in PROVIDERS]
    if (not isinstance(names, (list, tuple)) or len(set(names)) != len(names)
            or any(not isinstance(n, str) or n not in known for n in names)):
        raise ValueError(f"{context}: must be a list of provider names without repeats, from {', '.join(known)}")
    if FALLBACK.name not in names:
        raise ValueError(f"{context}: must include {FALLBACK.name} (it runs every model no other provider claims)")
    return tuple(p for p in PROVIDERS if p.name in names)


def refusal(model: str | None, providers: Sequence[Provider]) -> str | None:
    """Why *model* cannot run on an instance that uses *providers* (None: it can)."""
    provider = provider_for(model)
    if provider in providers:
        return None
    return (f"The model {model!r} runs on {provider.name}, which this instance does not use "
            f"(providers: {', '.join(p.name for p in listing_order(providers))}).")


def named(name: str | None) -> Provider | None:
    """The provider stored as *name* (a session's backend), or None."""
    return next((p for p in PROVIDERS if p.name == name), None)


def route(model: str | None) -> tuple[Provider, str | None]:
    """The provider that runs the Claub model name *model*, and the model identifier handed to its CLI
    (``None`` when no explicit model was given)."""
    if not model or not isinstance(model, str):
        return FALLBACK, None
    cleaned = model.strip()
    if not cleaned:
        return FALLBACK, None
    lowered = cleaned.lower()
    for provider in PROVIDERS:
        if provider.prefix and lowered.startswith(provider.prefix):
            rest = cleaned[len(provider.prefix):].strip()
            return provider, rest or None
        if provider.families and lowered.startswith(provider.families):
            return provider, cleaned
    return FALLBACK, cleaned


def parse_model(model: str | None) -> tuple[str, str | None]:
    """Return ``(backend, cli_model)`` for a Claub model name: the provider's name and its CLI's model."""
    provider, cli_model = route(model)
    return provider.name, cli_model


def provider_for(model: str | None) -> Provider:
    """The provider that runs *model*."""
    return route(model)[0]


def backend_of(model: str | None) -> str:
    """Which backend runs *model* (``"claude"``, ``"agy"``, ``"codex"`` or ``"local"``)."""
    return route(model)[0].name


def cli_model_of(model: str | None) -> str | None:
    """The backend-native model identifier extracted from *model*."""
    return route(model)[1]


def authentication_message(backend: str | None = None) -> str:
    """What to tell the user when *backend*'s CLI rejected the server's credentials."""
    return (named(backend) or FALLBACK).credentials_message


def triage_model_for(default_model: str | None, backend: str | None, providers: Sequence[Provider]) -> str | None:
    """Small one-shot model for a conversation on *backend*.

    When no custom ``CLAUB_SMALL_MODEL`` overrides the default and the conversation's CLI has a
    one-shot model of its own and is available, conversations use that model directly instead of
    consuming Claude quota (or failing when Claude's session limit is exhausted).
    """
    provider = named(backend)
    if (provider is not None and provider in providers and provider.triage_model
            and default_model == FALLBACK.triage_model and provider.available()):
        return provider.triage_model
    return default_model


def triage_argv(model: str | None, prompt: str, extra_args: tuple[str, ...]) -> list[str] | None:
    """Command line of the one-shot triage CLI for *model*, or ``None`` when there is nothing to run."""
    provider, cli_model = route(model)
    runner = provider if provider.triage_argv is not None else FALLBACK
    assert runner.triage_argv is not None
    return runner.triage_argv(cli_model, prompt, extra_args)


def triage_fallback_model(model: str | None, providers: Sequence[Provider]) -> str | None:
    """Another of *providers*' triage model to retry on when *model* hit a usage limit (``None``: no other CLI here)."""
    provider = provider_for(model)
    if provider.triage_model is None:
        return None
    return next(
        (p.triage_model for p in providers if p is not provider and p.triage_model and p.available()), None,
    )


# The provider modules build their descriptions from the types and functions above.
from .agy import AGY  # noqa: E402
from .claude import CLAUDE  # noqa: E402
from .codex import CODEX  # noqa: E402
from .local import LOCAL  # noqa: E402

# Every provider, in routing order: Claude last, since it runs every model no other provider claims.
PROVIDERS: tuple[Provider, ...] = (AGY, CODEX, LOCAL, CLAUDE)
# The provider of a model no other claims, and of the one-shot calls' default model.
FALLBACK = CLAUDE


def register(provider: Provider) -> None:
    """Add *provider* to ``PROVIDERS``, before the fallback (Claude Code stays last: it runs every model no other
    provider claims). For a different entry point to call before ``instance.build``; ValueError for a name that is
    already a provider's."""
    global PROVIDERS
    if named(provider.name) is not None:
        raise ValueError(f"a provider named {provider.name!r} is already registered")
    PROVIDERS = (*(p for p in PROVIDERS if p is not FALLBACK), provider, FALLBACK)
