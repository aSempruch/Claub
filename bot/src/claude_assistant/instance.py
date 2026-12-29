"""An instance, assembled once at startup: its config, store, runtime, core and features, then its connectors.

``build(features)`` reads the environment and the config, takes the instance lock, checks the databases,
opens the store and makes the runtime and the core with the features chosen for this config
(``features.default_features`` unless a different entry point passes its own); ``run(instance)`` attaches the
connectors and runs the core. ``main()`` is ``run(build())``; ``claude_assistant.main`` adds the process-level
setup around it (logging, ``.envrc``, ``CLAUB_TMPDIR``, old snapshots).
"""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import aiohttp

from claude_assistant import model_catalog
from claude_assistant.access import AppAuth, build_app_auth
from claude_assistant.agent_runtime import AgentRuntime
from claude_assistant.app_connector import AppConnector
from claude_assistant.auth_probe import require_auth
from claude_assistant.claub_core import ClaubCore
from claude_assistant.config import AssistantConfig, discover_skills, load_config
from claude_assistant.discord.connector import DiscordConnector
from claude_assistant.features import Feature, FeatureClash, default_features
from claude_assistant.firing_history import FiringHistory
from claude_assistant.instance_lock import Locked, hold
from claude_assistant.integrity import check_databases, claub_databases
from claude_assistant.layout import Layout, StartupRefused
from claude_assistant.machines import ensure_machines, is_private, reset_run_dir
from claude_assistant.notifications import build_senders
from claude_assistant.reach import ReachStore
from claude_assistant.schedule_store import ScheduleStore
from claude_assistant.store import (
    CryptoError, DB_NAME, SchemaTooNew, SchemaTooOld, Store, load_cipher_from_env,
)

# The bot's own log lines have always been under this name.
log = logging.getLogger("claude_assistant")

# Hold private snapshots for the process lifetime. TemporaryDirectory removes
# them on interpreter exit; neither source config nor agent workspaces is edited.
_config_snapshots: list[tempfile.TemporaryDirectory] = []
# The instance lock (data/.bot.lock), held for the process lifetime: one bot per instance.
_instance_lock: list = []

SNAPSHOT_PREFIX = "claub-config-"


def _runtime_config_dir(source: Path) -> Path:
    neutral = source / "claub.yaml"
    if not neutral.is_file():
        raise FileNotFoundError(f"Required Claub config not found: {neutral}")
    from claude_assistant.claub_config import compile_config
    snapshot = tempfile.TemporaryDirectory(prefix=SNAPSHOT_PREFIX)
    try:
        compile_config(source, Path(snapshot.name))
    except BaseException:
        snapshot.cleanup()
        raise
    _config_snapshots.append(snapshot)
    return Path(snapshot.name)


def _resolve_paths() -> tuple[Path, Path]:
    """The instance's home (CLAUB_HOME, default ~/.claub) and its compiled config directory."""
    claub_home = Path(os.environ.get("CLAUB_HOME", Path.home() / ".claub"))
    return claub_home, _runtime_config_dir(claub_home / "config")


def open_instance(home: Path, *, cipher=None) -> tuple[Store, Layout]:
    """Open (creating and migrating) ``data/claub.sqlite3`` and the instance's layout; ``StartupRefused`` when it cannot."""
    path = home / "data" / DB_NAME
    try:
        store = Store.open(path, cipher=cipher)
    except (sqlite3.Error, SchemaTooNew, SchemaTooOld, CryptoError, ValueError, OSError) as exc:
        raise StartupRefused(
            f"cannot open {path}: {type(exc).__name__}: {exc}. Restore it from a backup (AGENTS.md, Backups)."
        ) from exc
    try:
        return store, Layout.open(home, store)
    except BaseException:
        store.close()
        raise


def _app_port() -> int:
    """The app connector's port (``CLAUB_APP_PORT``)."""
    return int(os.environ.get("CLAUB_APP_PORT", "9420"))


@dataclass
class Instance:
    """What ``build`` made, and what ``run`` needs to attach the connectors."""

    config: AssistantConfig
    config_dir: Path
    home: Path
    store: Store
    layout: Layout
    runtime: AgentRuntime
    core: ClaubCore
    features: list[Feature]
    # The connectors' inputs: Discord's token (empty: no Discord), the app's port (None: no app) and its state.
    discord_token: str
    app_port: int | None
    reach: ReachStore | None


def build(features: Callable[[AssistantConfig], list[Feature]] = default_features) -> Instance:
    """The instance in ``CLAUB_HOME``, with the features *features* chooses for its config.

    Exits (``sys.exit``) when it may not start: no connector (1), another bot holds the instance, the store
    cannot be opened, the harness key is unusable or two features clash (2).
    """
    # The switch for Discord: no token, no Discord (the instance runs on the app alone).
    token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    claub_home, config_dir = _resolve_paths()
    mcp_config = config_dir / "mcp.json"
    config = load_config(config_dir / "agents.yaml")
    # The agents' environment comes from the config (runtime.pass_env), and the probe runs in it.
    require_auth(config)

    mcp_port = int(os.environ.get("CLAUB_MCP_PORT", "9400"))
    # Unset or empty: no backups (``/status`` shows them disabled).
    backup_dir = Path(os.environ["CLAUB_BACKUP_DIR"].strip()) if os.environ.get("CLAUB_BACKUP_DIR", "").strip() else None

    if not token and not config.app_enabled:
        log.error("Not starting: no connector. Set DISCORD_BOT_TOKEN for Discord, app.enabled for the app, or both.")
        sys.exit(1)
    if not token and (config.voice_channel_id or config.allowed_user_ids):
        log.warning("DISCORD_BOT_TOKEN is not set, so there is no Discord: voice_channel_id and allowed_user_ids are unused")
    if token and not config.allowed_user_ids:
        log.error("allowed_user_ids is empty, so nobody may use the Discord bot: list the Discord user IDs allowed in claub.yaml")
    app_port = _app_port() if config.app_enabled else None
    while _instance_lock:  # a build() before this one in the same process (tests) gives its lock up
        _instance_lock.pop().close()
    try:
        _instance_lock.append(hold(claub_home / "data"))
    except Locked as exc:
        log.error("Not starting: %s. Another bot runs on this instance.", exc)
        sys.exit(2)
    # Before any store opens them; the bot starts whatever the result.
    integrity = check_databases(claub_databases(claub_home / "data"))
    for path, result in integrity.items():
        if result == "ok":
            log.info("Integrity check of %s: ok", path.name)
        else:
            log.error("Integrity check of %s failed: %s", path.name, result)
    private_machines = [name for name in config.machines if is_private(config.machines, name)]
    try:
        cipher = load_cipher_from_env()
    except (OSError, ValueError, CryptoError) as exc:
        log.error("Not starting: CLAUB_PRIVATE_KEY could not be loaded: %s", exc)
        sys.exit(2)
    if private_machines and cipher is None:
        log.error(
            "Not starting: private machine(s) configured (%s) but CLAUB_PRIVATE_KEY is not set",
            ", ".join(sorted(private_machines)),
        )
        sys.exit(2)
    try:
        store, layout = open_instance(claub_home, cipher=cipher)
    except StartupRefused as exc:
        log.error("Not starting: %s", exc)
        sys.exit(2)
    # Persist the CLI model catalog in SQLite meta so GET /models is instant across restarts.
    model_catalog.configure_cache(
        read=lambda: store.meta("model_catalog"),
        write=lambda data: store.set_meta("model_catalog", data),
    )
    # Each machine's top-level topic and folders; a machine topic's folder still in the workspace moves out.
    ensure_machines(store, layout, config.machines)
    if private_machines or cipher is not None:
        store.configure_privacy(private_machines, cipher)
        encrypted_rows = store.migrate_private_data()
        if encrypted_rows:
            log.info("Encrypted %d existing private record(s) and vacuumed %s", encrypted_rows, store.path.name)
    # Their run folders, which an earlier run may have left private files (secrets) in, start empty.
    for name in config.machines:
        reset_run_dir(config_dir, name)
    schedules = ScheduleStore(store)
    history_retention = int(os.environ.get("CLAUB_SCHEDULE_HISTORY_RETENTION_DAYS", "30"))
    firing_history = FiringHistory(store, retention_days=history_retention)
    all_skills = discover_skills(config_dir / "skills")

    # The app's reach state; Discord-only instances have none.
    reach = ReachStore(store) if app_port is not None else None
    runtime = AgentRuntime(
        config=config,
        layout=layout,
        store=store,
        config_dir=config_dir,
        mcp_config=mcp_config if mcp_config.exists() else None,
        all_skills=all_skills,
    )
    try:
        runtime.builder.harness_auth  # the instance key every harness token derives from, made at the first start
    except (ValueError, OSError) as exc:
        log.error("Not starting: the harness key: %s", exc)
        sys.exit(2)
    chosen = features(config)
    try:
        core = ClaubCore(
            config=config,
            runtime=runtime,
            schedule_store=schedules,
            firing_history=firing_history,
            mcp_port=mcp_port,
            reach=reach,
            integrity=integrity,
            backup_dir=backup_dir,
            warm_models=True,
            features=chosen,
        )
    except FeatureClash as exc:
        log.error("Not starting: %s", exc)
        sys.exit(2)
    return Instance(config=config, config_dir=config_dir, home=claub_home, store=store, layout=layout,
                    runtime=runtime, core=core, features=chosen, discord_token=token, app_port=app_port, reach=reach)


async def _run_with_app(
    core: ClaubCore, *, port: int, reach: ReachStore, v2_auth: AppAuth, data_dir: Path,
) -> None:
    """Attach the app connector, then run the core.

    The app listens on ``app.bind``. The push senders need an HTTP session,
    which needs the running loop (``notifications.build_senders``).
    """
    async with aiohttp.ClientSession() as http:
        push, webpush = build_senders(http, data_dir, enabled=core.config.app_push, health=core.health)
        core.attach(AppConnector(
            core, port=port, reach=reach, push=push, files_dir=data_dir / "app-files", v2_auth=v2_auth,
            min_clients=core.config.app_min_clients, webpush=webpush, host=core.config.app_bind,
        ))
        await core.run()


def run(instance: Instance) -> None:
    """Attach the instance's connectors (Discord with a token, the app with ``app.enabled``) and run its core."""
    core, token, app_port = instance.core, instance.discord_token, instance.app_port
    if token:
        core.attach(DiscordConnector(core, token))

    log.info("Starting claude-assistant (%s)", " and ".join(
        name for name, on in (("Discord", bool(token)), ("the app", app_port is not None)) if on))
    if app_port is None:
        asyncio.run(core.run())
    else:
        # Protocol v2's auth (app.access, or the local person); the app connector serves on app.bind.
        v2_auth = build_app_auth(instance.config, health=core.health)
        if v2_auth.mode == "access" and instance.config.app_access is None:
            log.warning("app.access is not set: protocol v2 (/app/v2) refuses every request")
        asyncio.run(_run_with_app(core, port=app_port, reach=instance.reach, v2_auth=v2_auth,
                                  data_dir=instance.home / "data"))


def main() -> None:
    """The instance with the built-in features, run until it stops."""
    run(build())
