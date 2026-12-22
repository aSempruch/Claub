from __future__ import annotations

import ipaddress
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from claude_assistant.instructions import skill_metadata
import claude_assistant.providers as provider_registry
from claude_assistant.providers import FALLBACK, Provider, choose, listing_order, named, refusal
from claude_assistant.quiet_hours import QuietHours

log = logging.getLogger(__name__)


def validate_model(model: str | None) -> str | None:
    if model is not None and (not isinstance(model, str) or not model.strip()):
        raise ValueError("model must be a nonempty string")
    return model


VALID_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
# What ``runtime.permission_mode`` may be. Every process also gets ``--permission-prompts none``, so whatever
# the mode leaves to a prompt is refused.
PERMISSION_MODES = ("acceptEdits", "auto", "dontAsk")
# How the app knows its caller (``app.auth``): Cloudflare Access's signed header, or one local person.
APP_AUTH_MODES = ("access", "local")
LOOPBACK = ("127.0.0.1", "::1")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def check_permission_mode(value: Any, field: str) -> str:
    if value not in PERMISSION_MODES:
        raise ValueError(f"{field}: must be one of {', '.join(PERMISSION_MODES)}, got {value!r}")
    return value


def check_directory(value: Any, field: str) -> str:
    if not isinstance(value, str) or not Path(value).is_absolute() or ".." in Path(value).parts:
        raise ValueError(f"{field}: must be an absolute path without .., got {value!r}")
    return value


def check_pass_env(value: Any, field: str) -> list[str]:
    """Environment variable names, or ``["*"]`` alone: the whole environment."""
    names = isinstance(value, list) and all(isinstance(n, str) and _ENV_NAME.fullmatch(n) for n in value)
    if not names and value != ["*"]:
        raise ValueError(f'{field}: must be a list of environment variable names, or ["*"] alone, got {value!r}')
    return value


def check_bind(value: Any, field: str) -> str:
    try:
        if not isinstance(value, str):
            raise ValueError
        ipaddress.ip_address(value)
    except ValueError:
        raise ValueError(f"{field}: must be an IP address such as 127.0.0.1, got {value!r}") from None
    return value


def check_app_auth(value: Any, bind: str, access: Any, field: str) -> str:
    """``local`` trusts every caller, so it is only for an app nothing off the machine can reach."""
    if value not in APP_AUTH_MODES:
        raise ValueError(f"{field}: must be one of {', '.join(APP_AUTH_MODES)}, got {value!r}")
    if value == "local" and bind not in LOOPBACK:
        raise ValueError(f"{field}: local needs app.bind 127.0.0.1 or ::1, got {bind!r}")
    if value == "local" and access is not None:
        raise ValueError(f"{field}: local takes no app.access")
    return value


def _validate_compact_pct(value: int | None, context: str) -> int | None:
    if value is not None:
        if not isinstance(value, int) or not (1 <= value <= 100):
            raise ValueError(
                f"{context}: compact_pct must be an integer between 1 and 100, got {value!r}"
            )
    return value


def _validate_heartbeat(raw: dict | None, context: str) -> dict:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{context}: heartbeat must be a mapping, got {raw!r}")
    out: dict = {}
    if "enabled" in raw:
        if not isinstance(raw["enabled"], bool):
            raise ValueError(f"{context}: heartbeat.enabled must be a boolean")
        out["enabled"] = raw["enabled"]
    if "median_minutes" in raw:
        mm = raw["median_minutes"]
        if not isinstance(mm, int) or isinstance(mm, bool) or not (5 <= mm <= 720):
            raise ValueError(
                f"{context}: heartbeat.median_minutes must be an integer "
                f"between 5 and 720, got {mm!r}"
            )
        out["median_minutes"] = mm
    unknown = set(raw) - {"enabled", "median_minutes"}
    if unknown:
        raise ValueError(f"{context}: unknown heartbeat keys {sorted(unknown)}")
    return out


def _validate_quiet_hours(raw: dict | None) -> QuietHours:
    if raw is None:
        return QuietHours()
    if not isinstance(raw, dict):
        raise ValueError(f"quiet_hours must be a mapping, got {raw!r}")
    unknown = set(raw) - {"start", "end", "timezone"}
    if unknown:
        raise ValueError(f"unknown quiet_hours keys {sorted(unknown)}")
    for key in ("start", "end"):
        value = raw.get(key)
        if key in raw and (not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 23):
            raise ValueError(f"quiet_hours.{key} must be an hour from 0 to 23, got {value!r}")
    quiet = QuietHours(**raw)
    if quiet.start == quiet.end:
        raise ValueError("quiet_hours.start and quiet_hours.end must differ")
    if quiet.timezone is not None:
        try:
            ZoneInfo(quiet.timezone)
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            raise ValueError(
                f"quiet_hours.timezone must be an IANA time zone such as America/New_York, "
                f"got {quiet.timezone!r}"
            ) from None
    return quiet


@dataclass(frozen=True)
class HeartbeatConfig:
    enabled: bool = True
    median_minutes: int = 90


@dataclass(frozen=True)
class AssistantConfig:
    allowed_user_ids: set[str] = field(default_factory=set)
    model: str | None = None
    allowed_skills: list[str] = field(default_factory=list)
    effort: str | None = None
    compact_pct: int | None = None
    on_start: list[str] = field(default_factory=list)
    on_stop: list[str] = field(default_factory=list)
    heartbeat: dict = field(default_factory=dict)
    voice_channel_id: str | None = None
    voice_models: dict[str, str] = field(default_factory=dict)
    voice_name: str | None = None
    quiet_hours: QuietHours = field(default_factory=QuietHours)
    # claub.yaml's app.enabled: this instance runs the app connector and the reach server.
    app_enabled: bool = False
    # Protocol v2 (claub.yaml's app.access, app.min_clients): the Cloudflare Access application whose signed
    # header v2 trusts (``access.AccessConfig``; without it v2 refuses every request), and the oldest client
    # build served per client name.
    app_access: Any = None
    app_min_clients: dict[str, int] = field(default_factory=dict)
    # claub.yaml's app.web: the web app's built files (an absolute directory), served at / beside the API.
    app_web_root: str | None = None
    # claub.yaml's app.url: the instance's public origin (https://claub.example.com). v2 and the page socket
    # refuse a request whose Origin is any other (``Origin: null`` included); pages build their links from it.
    app_url: str | None = None
    # claub.yaml's machines: name -> {"host", "title"} and optionally "private" (bool) and "models" (name -> label):
    # each machine's topic tree runs on that SSH host (``machines``).
    machines: dict[str, dict[str, Any]] = field(default_factory=dict)
    # claub.yaml's embeds: name -> {"topic", "context", "replies"} (each endpoint {"url", "headers", "timeout"} or
    # None), the embedding apps whose conversations live in a topic (``embeds.Embeds``).
    embeds: dict[str, dict] = field(default_factory=dict)
    # claub.yaml's local_models: the instance's own model server {"url", "key", "wake", "status", "models": id ->
    # {"label", "context", "output", "vision"}}, or None (``local_llm``). Its models are ``local/<id>``.
    local_models: dict | None = None
    # claub.yaml's dictation_words: words dictation should expect (names, jargon), ahead of the topics' titles.
    dictation_words: list[str] = field(default_factory=list)
    # claub.yaml's nightly_commit: commit the notes to the instance repository each night (opt-in).
    nightly_commit: bool = False
    # claub.yaml's runtime.max_processes: conversation processes alive at once
    # (running or idle); a voice call has its own slot on top.
    max_processes: int = 4
    # claub.yaml's runtime.pass_env: variables a process's environment keeps besides
    # the allowlist (for instance MCP servers that read them directly); ["*"] keeps
    # the whole environment, as a plain Claude Code run there would see it.
    pass_env: list[str] = field(default_factory=list)
    # claub.yaml's runtime.permission_mode: each process's --permission-mode.
    permission_mode: str = "acceptEdits"
    # claub.yaml's runtime.default_dir: where a conversation starts when neither it
    # nor its topic names a directory (None: the workspace).
    default_dir: str | None = None
    # claub.yaml's app.bind: the address the app connector listens on.
    app_bind: str = "0.0.0.0"
    # claub.yaml's app.auth: "access" (Cloudflare Access) or "local" (one local person, loopback only).
    app_auth: str = "access"
    # claub.yaml's app.push: whether the app sends push notifications (FCM, Web Push).
    app_push: bool = True
    # claub.yaml's schedules.enabled: the scheduler runs, processes get the schedules tools and, with the app,
    # the reminders (reach) and their escalation. False: nothing of it fires or is offered.
    schedules_enabled: bool = True
    # claub.yaml's titles.enabled: a one-shot model call names each new conversation; false keeps the name cut
    # from its first message.
    titles_enabled: bool = True
    # claub.yaml's router.enabled: a one-shot model call picks where a message sent without a topic goes; false
    # sends it to a new conversation in the default topic.
    router_enabled: bool = True
    # claub.yaml's providers: the CLIs this instance runs conversations on. A model of any other is refused.
    providers: tuple[Provider, ...] = field(default_factory=lambda: provider_registry.PROVIDERS)


# ``voice_models``' keys: each provider's (``Provider.voice_model_keys``).
VOICE_MODEL_KEYS = tuple(key for provider in listing_order() for key in provider.voice_model_keys)


def _voice_models(raw: dict, context: str, providers: tuple[Provider, ...]) -> dict[str, str]:
    models = raw["voice_models"] if "voice_models" in raw else {}
    if not isinstance(models, dict) or set(models) - set(VOICE_MODEL_KEYS):
        raise ValueError(f"{context}.voice_models must map {', '.join(VOICE_MODEL_KEYS[:-1])} or "
                         f"{VOICE_MODEL_KEYS[-1]} to a model name")
    for key, model in models.items():
        problem = refusal(validate_model(model), providers)
        if problem:
            raise ValueError(f"{context}.voice_models.{key}: {problem}")
    return dict(models)


def default_voice_model(voice_models: dict[str, str], backend: str | None, *, private: bool = False) -> str | None:
    """The instance's voice model for a conversation on *backend*: its ``voice_models`` under the backend's keys (a
    provider without any, such as Codex: the fallback provider's, ``claude``). None: calls run on the chat model, as
    they always do on a *private* machine, which runs no cloud model."""
    if private:
        return None
    keys = (named(backend) or FALLBACK).voice_model_keys or FALLBACK.voice_model_keys
    return next((model for key in keys if (model := voice_models.get(key))), None)


def resolve_voice_model(
    config: AssistantConfig, settings: Any, conversation: str | None = None, *, backend: str | None = None,
    private: bool = False,
) -> str | None:
    """The voice copy's model: the conversation's own (*conversation*), else its topic's (inherited)
    ``voice.model``, else the instance's (``default_voice_model``); None leaves it to the chat model's
    resolution."""
    voice = getattr(settings, "voice", None) or {}
    if conversation or voice.get("model"):
        return conversation or voice.get("model")
    return default_voice_model(config.voice_models, backend, private=private)


def resolve_voice_name(config: AssistantConfig, settings: Any, default: str | None = None) -> str | None:
    """The TTS voice: the topic's (inherited) ``voice.name``, else the instance's, else *default*."""
    voice = getattr(settings, "voice", None) or {}
    return voice.get("name") or config.voice_name or default


def load_config(path: Path) -> AssistantConfig:
    with open(path) as f:
        raw = yaml.safe_load(f)

    def _validate_effort(value: str | None, context: str) -> str | None:
        if value is not None and value not in VALID_EFFORT_LEVELS:
            raise ValueError(
                f"{context}: effort must be one of {VALID_EFFORT_LEVELS}, got {value!r}"
            )
        return value

    allowed_user_ids = set(raw.get("allowed_user_ids") or [])
    providers = choose(raw["providers"], "providers") if "providers" in raw else provider_registry.PROVIDERS
    model = validate_model(raw.get("model"))
    problem = refusal(model, providers)
    if problem:
        raise ValueError(f"model: {problem}")
    allowed_skills = raw.get("allowed_skills") or []
    effort = _validate_effort(raw.get("effort"), "top-level")
    compact_pct = _validate_compact_pct(raw.get("compact_pct"), "top-level")
    on_start = raw.get("on_start") or []
    on_stop = raw.get("on_stop") or []
    heartbeat = _validate_heartbeat(raw.get("heartbeat"), "top-level")

    app_enabled = raw.get("app_enabled", False)
    if type(app_enabled) is not bool:
        raise ValueError(f"app_enabled must be a boolean, got {app_enabled!r}")

    app_access = None
    if raw.get("app_access") is not None:
        from claude_assistant.access import AccessConfig  # noqa: PLC0415

        access = raw["app_access"]
        app_access = AccessConfig(
            team_domain=access["team_domain"], aud=access["aud"], emails=tuple(access.get("emails") or ()),
            service_tokens=dict(access.get("service_tokens") or {}),
        )
    nightly_commit = raw.get("nightly_commit", False)
    if type(nightly_commit) is not bool:
        raise ValueError(f"nightly_commit must be a boolean, got {nightly_commit!r}")

    max_processes = raw.get("max_processes", 4)
    if type(max_processes) is not int or max_processes < 1:
        raise ValueError(f"max_processes must be a positive integer, got {max_processes!r}")

    pass_env = check_pass_env(raw.get("pass_env") or [], "pass_env")
    permission_mode = check_permission_mode(raw.get("permission_mode", "acceptEdits"), "permission_mode")
    default_dir = raw.get("default_dir")
    if default_dir is not None:
        check_directory(default_dir, "default_dir")
    app_bind = check_bind(raw.get("app_bind", "0.0.0.0"), "app_bind")
    app_auth = check_app_auth(raw.get("app_auth", "access"), app_bind, app_access, "app_auth")
    app_push = raw.get("app_push", True)
    if type(app_push) is not bool:
        raise ValueError(f"app_push must be a boolean, got {app_push!r}")
    switches = {}
    for key in ("schedules_enabled", "titles_enabled", "router_enabled"):
        switches[key] = raw.get(key, True)
        if type(switches[key]) is not bool:
            raise ValueError(f"{key} must be a boolean, got {switches[key]!r}")

    voice_channel_id = raw.get("voice_channel_id")
    if voice_channel_id is not None and (not str(voice_channel_id).isdigit() or int(voice_channel_id) <= 0):
        raise ValueError("voice_channel_id must be a Discord snowflake")

    return AssistantConfig(
        allowed_user_ids=allowed_user_ids,
        model=model,
        allowed_skills=allowed_skills,
        effort=effort,
        compact_pct=compact_pct,
        on_start=on_start,
        on_stop=on_stop,
        heartbeat=heartbeat,
        voice_channel_id=str(voice_channel_id) if voice_channel_id is not None else None,
        voice_models=_voice_models(raw, "top-level", providers),
        voice_name=raw.get("voice_name"),
        nightly_commit=nightly_commit,
        dictation_words=list(raw.get("dictation_words") or []),
        machines={name: dict(spec) for name, spec in (raw.get("machines") or {}).items()},
        embeds={name: dict(spec) for name, spec in (raw.get("embeds") or {}).items()},
        local_models=raw.get("local_models"),
        quiet_hours=_validate_quiet_hours(raw.get("quiet_hours")),
        app_enabled=app_enabled,
        app_access=app_access,
        app_min_clients=dict(raw.get("app_min_clients") or {}),
        app_web_root=raw.get("app_web_root"),
        app_url=raw.get("app_url"),
        max_processes=max_processes,
        pass_env=pass_env,
        permission_mode=permission_mode,
        default_dir=default_dir,
        app_bind=app_bind,
        app_auth=app_auth,
        app_push=app_push,
        providers=providers,
        **switches,
    )


def resolve_heartbeat(config: AssistantConfig, settings: Any) -> HeartbeatConfig:
    """Effective heartbeat config: defaults ← global ← the topic's (inherited), per key."""
    merged: dict = {}
    merged.update(config.heartbeat)
    merged.update(getattr(settings, "heartbeat", None) or {})
    return HeartbeatConfig(**merged)


def discover_skills(skills_dir: Path) -> list[str]:
    """Scan a skills directory and return all skill names.

    Each skill is a subdirectory containing a SKILL.md file. The skill name
    is taken from the ``name`` field in the YAML frontmatter, falling back
    to the directory name if not specified or malformed (read as the
    prompt's skills index reads it: ``instructions.skill_metadata``).
    """
    names: list[str] = []
    if not skills_dir.is_dir():
        return names
    for skill_md in sorted(skills_dir.glob("*/SKILL.md")):
        try:
            text = skill_md.read_text()
        except (OSError, UnicodeDecodeError):
            log.warning("Failed to read skill file: %s", skill_md)
            names.append(skill_md.parent.name)
            continue
        names.append(skill_metadata(text, skill_md)[0])
    log.info("Discovered %d skill(s): %s", len(names), names)
    return names
