"""The daily backup of the instance's data, and after each one the nightly commit of its notes.

``DailyBackup`` backs up once at start unless a recent backup is there, then
daily at ``BACKUP_HOUR`` plus a random delay (``run_backup`` in ``backup``),
and after each run prunes ``workspace/tmp/`` and commits the notes to the
instance repository where that is opted in (``instance_repo``). Outcomes go to
``Health``. The core owns one, as ``ClaubCore.daily_backup``.
"""
from __future__ import annotations

import asyncio
import logging
import random
from datetime import datetime, timedelta
from pathlib import Path

from claude_assistant.attachments import prune_tmp
from claude_assistant.backup import BackupBusy, dated_directories, run_backup
from claude_assistant.config import AssistantConfig
from claude_assistant.health import Health
from claude_assistant.instance_repo import commit_notes
from claude_assistant.layout import Layout
from claude_assistant.machines import is_private

log = logging.getLogger(__name__)

# The daily backup runs at this hour, instance time, plus a random delay of up to BACKUP_JITTER_S.
BACKUP_HOUR = 4
BACKUP_JITTER_S = 1800


def next_backup_delay(now: datetime, rng: random.Random = random, *, done_today: bool = False) -> float:
    """Seconds from *now* to the next ``BACKUP_HOUR`` o'clock plus a random delay of up to ``BACKUP_JITTER_S``.

    With a backup for today already there (*done_today*), that is tomorrow's,
    so a fresh jitter later than now cannot bring a second run the same morning.
    """
    at = now.replace(hour=BACKUP_HOUR, minute=0, second=0, microsecond=0)
    at += timedelta(seconds=rng.uniform(0, BACKUP_JITTER_S))
    if done_today or at <= now:
        at += timedelta(days=1)
    return (at - now).total_seconds()


class DailyBackup:
    """Backs up the instance's data daily and commits its notes after each run; never raises."""

    def __init__(self, *, layout: Layout, config: AssistantConfig, health: Health, backup_dir: Path | None) -> None:
        self.layout = layout
        self.config = config
        self.health = health
        # Where daily backups go (CLAUB_BACKUP_DIR); None turns them off.
        self.backup_dir = backup_dir
        # Date of the newest complete backup, as its directory is named.
        self.last_backup: str | None = None
        # One backup at a time.
        self._backup_lock = asyncio.Lock()

    @property
    def data_dir(self) -> Path:
        return self.layout.data_dir

    async def back_up_daily(self) -> None:
        """Back up once at start unless there is a backup from today or yesterday, then daily.

        The daily run is at ``BACKUP_HOUR`` instance time plus up to
        ``BACKUP_JITTER_S``. Each run is reported to ``backup``.
        """
        try:
            now = datetime.now().astimezone()
            backups = await asyncio.to_thread(dated_directories, self.backup_dir)
            self.last_backup = backups[0][1].name if backups else None
            recent = {(now - timedelta(days=n)).date() for n in (0, 1)}
            if not any(day in recent for day, _ in backups):
                await self.back_up()
                await self.commit_instance()
            while True:
                now = datetime.now().astimezone()
                backups = await asyncio.to_thread(dated_directories, self.backup_dir)
                done_today = any(day == now.date() for day, _ in backups)
                await asyncio.sleep(next_backup_delay(now, done_today=done_today))
                await self.back_up()
                await self.commit_instance()
        except asyncio.CancelledError:
            return

    async def back_up(self) -> None:
        """Run one backup in a thread; never raises, the outcome goes to ``backup``."""
        backup_dir = self.backup_dir
        if backup_dir is None:
            return
        try:
            async with self._backup_lock:
                result = await asyncio.to_thread(
                    run_backup, self.data_dir, backup_dir, now=datetime.now().astimezone(),
                )
        except BackupBusy as exc:
            # A backup by hand is running; not a failure, the next slot tries again.
            log.info("Backup skipped: %s", exc)
            return
        except Exception as exc:
            log.exception("Backup to %s failed", backup_dir)
            self.health.fail("backup", f"{type(exc).__name__}: {exc}")
            return
        if "." not in result.path.name:  # a dated backup, not one kept aside as .suspect
            self.last_backup = result.path.name
        if result.warning:
            self.health.fail("backup", result.warning)
        elif result.unchecked:
            self.health.fail("backup", "copied without a check (quick_check failed): " + ", ".join(result.unchecked))
        else:
            log.info("Backed up %s to %s", self.data_dir, result.path)
            self.health.ok("backup")

    async def commit_instance(self) -> None:
        """Commit the notes to the instance repository and prune ``workspace/tmp/``; never raises.

        The commit runs only on an instance that opted in (``nightly_commit: true``
        in claub.yaml); its outcome goes to ``repo_commit``. Elsewhere nothing
        is committed, refused or reported.
        """
        layout = self.layout
        try:
            await asyncio.to_thread(prune_tmp, layout.tmp_path)
        except Exception:
            log.exception("Could not prune %s", layout.tmp_path)
        if self.config.nightly_commit is not True or not (layout.home / ".git").is_dir():
            return
        private = [name for name in self.config.machines if is_private(self.config.machines, name)]
        try:
            await asyncio.to_thread(
                commit_notes, layout.home, layout, datetime.now().astimezone(), private_machines=private,
            )
        except Exception as exc:
            log.exception("The nightly commit of %s failed", layout.home)
            self.health.fail("repo_commit", f"{type(exc).__name__}: {exc}")
            return
        self.health.ok("repo_commit")
