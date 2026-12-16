from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

import aiohttp
from dotenv import load_dotenv

from claude_assistant.access import AppAuth, build_app_auth
from claude_assistant.agent_runtime import AgentRuntime
from claude_assistant.app_connector import AppConnector
from claude_assistant.auth_probe import require_auth
from claude_assistant.claub_core import ClaubCore
from claude_assistant.config import discover_skills, load_config
from claude_assistant import model_catalog
from claude_assistant.machines import ensure_machines, reset_run_dir
from claude_assistant.discord.connector import DiscordConnector
from claude_assistant.firing_history import FiringHistory
from claude_assistant.integrity import check_databases, claub_databases
from claude_assistant.instance_lock import Locked, hold
from claude_assistant.layout import Layout, StartupRefused
from claude_assistant.push import NoPush, build_sender
from claude_assistant.webpush import WebPushSender, load_or_create_key
from claude_assistant.reach import ReachStore
from claude_assistant.schedule_store import ScheduleStore
from claude_assistant.store import DB_NAME, SchemaTooNew, SchemaTooOld, Store

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
log = logging.getLogger("claude_assistant")
logging.getLogger("claude_assistant.claude_process").setLevel(logging.DEBUG)

# Hold private snapshots for the process lifetime. TemporaryDirectory removes
# them on interpreter exit; neither source config nor agent workspaces is edited.
_config_snapshots: list[tempfile.TemporaryDirectory] = []
# The instance lock (data/.bot.lock), held for the process lifetime: one bot per instance.
_instance_lock: list = []


SNAPSHOT_PREFIX = "claub-config-"


def use_claub_tmpdir() -> None:
    """Make ``CLAUB_TMPDIR``, when set, this process's temporary directory.

    Claub's own temporary files (the config snapshot with its private MCP files, which hold secrets, and the
    one-shot calls' working directory) then stay there (for example a mode-700 folder of their own),
    out of a ``/tmp`` other users can list and systemd-tmpfiles ages out under a long-running service. Only
    this Python process: ``TMPDIR`` is left alone, so every ``claude`` Claub starts keeps the user's.
    """
    tmp = os.environ.get("CLAUB_TMPDIR", "").strip()
    if tmp:
        tempfile.tempdir = tmp


def remove_stale_snapshots(tmp: Path | None = None) -> int:
    """Remove config snapshots (with their private MCP files, which hold secrets) left by earlier runs.

    Only the bot calls this, at its start, before making its own; returns how many it removed.
    """
    import shutil  # noqa: PLC0415

    removed = 0
    for path in Path(tmp or tempfile.gettempdir()).glob(SNAPSHOT_PREFIX + "*"):
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
            removed += 1
    if removed:
        log.info("Removed %d config snapshot(s) left by an earlier run", removed)
    return removed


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


def open_instance(home: Path) -> tuple[Store, Layout]:
    """Open (creating and migrating) ``data/claub.sqlite3`` and the instance's layout; ``StartupRefused`` when it cannot."""
    path = home / "data" / DB_NAME
    try:
        store = Store.open(path)
    except (sqlite3.Error, SchemaTooNew, SchemaTooOld, OSError) as exc:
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


async def _run_with_app(
    core: ClaubCore, *, port: int, reach: ReachStore, v2_auth: AppAuth, data_dir: Path,
) -> None:
    """Attach the app connector, then run the core.

    The app listens on ``app.bind``. The push senders need an HTTP session,
    which needs the running loop. A bad ``CLAUB_FCM_CREDENTIALS`` raises out
    of ``build_sender`` and stops startup: a phone that silently never rings
    is worse than no start. The Web Push key is made under *data_dir* at the
    first start (``webpush``); a key file that cannot be read turns Web Push
    off (health subsystem ``webpush``), and the bot starts. With
    ``app.push: false`` neither is set up: nothing is pushed and no key is made.
    """
    async with aiohttp.ClientSession() as http:
        push, webpush = NoPush(), None
        if core.config.app_push:
            push = build_sender(http)
            try:
                webpush = WebPushSender(load_or_create_key(data_dir), http)
            except (ValueError, OSError) as exc:
                # The bot runs without Web Push and says so (/status, one notice): phones are unaffected.
                log.error("Web Push is off: %s", exc)
                core.health.fail("webpush", f"Web Push is off: {exc}")
        else:
            log.info("Push is off (app.push: false)")
        core.attach(AppConnector(
            core, port=port, reach=reach, push=push, files_dir=data_dir / "app-files", v2_auth=v2_auth,
            min_clients=core.config.app_min_clients, webpush=webpush, host=core.config.app_bind,
        ))
        await core.run()


def main() -> None:
    # Load .envrc from bot/ directory
    bot_dir = Path(__file__).resolve().parents[2]
    load_dotenv(bot_dir / ".envrc")

    # The switch for Discord: no token, no Discord (the instance runs on the app alone).
    token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    use_claub_tmpdir()
    # Before this run makes its own snapshot, which shares the prefix.
    remove_stale_snapshots()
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
    while _instance_lock:  # a main() before this one in the same process (tests) gives its lock up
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
    try:
        store, layout = open_instance(claub_home)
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
    )
    if token:
        core.attach(DiscordConnector(core, token))

    log.info("Starting claude-assistant (%s)", " and ".join(
        name for name, on in (("Discord", bool(token)), ("the app", app_port is not None)) if on))
    if app_port is None:
        asyncio.run(core.run())
    else:
        # Protocol v2's auth (app.access, or the local person); the app connector serves on app.bind.
        v2_auth = build_app_auth(config, health=core.health)
        if v2_auth.mode == "access" and config.app_access is None:
            log.warning("app.access is not set: protocol v2 (/app/v2) refuses every request")
        asyncio.run(_run_with_app(core, port=app_port, reach=reach, v2_auth=v2_auth, data_dir=claub_home / "data"))


if __name__ == "__main__":
    main()
