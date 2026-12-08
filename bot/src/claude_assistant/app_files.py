"""The app's attachment files: uploads and the files agents attach to replies.

Each file is copied to ``app-files/<id>/<name>`` in the data directory and
registered in the store's ``attachments`` table, unclaimed until a message
claims it.
"""
from __future__ import annotations

import logging
import shutil
import time
import uuid
from pathlib import Path

from claude_assistant.store import Store
from claude_assistant.store.messages import Attachment

log = logging.getLogger(__name__)


class AppFiles:
    def __init__(self, store: Store, files_dir: Path) -> None:
        self.store = store
        self._files = files_dir

    @property
    def dir(self) -> Path:
        """Where the files are (``<data>/app-files``)."""
        return self._files

    def add(self, name: str, mime: str, path: Path) -> Attachment:
        """Copy a file into the app's file store and register it, unattached until a message claims it."""
        safe = Path(name).name
        if safe in ("", ".", ".."):
            raise ValueError(f"bad attachment name {name!r}")
        att_id = "f_" + uuid.uuid4().hex[:12]
        dest_dir = self._files / att_id
        dest = dest_dir / safe
        dest_dir.mkdir(parents=True)
        try:
            shutil.copyfile(path, dest)
            return self.store.messages.add_attachment(att_id, safe, mime, dest.stat().st_size, str(dest))
        except BaseException:
            shutil.rmtree(dest_dir, ignore_errors=True)
            raise

    def get(self, attachment_id: str, *, unclaimed: bool = False) -> tuple[Attachment, Path] | None:
        """An attachment and its file; with *unclaimed*, only while no message has it yet."""
        row = self.store.messages.attachment(attachment_id, unclaimed=unclaimed)
        return (row, Path(row.path)) if row else None

    def sweep_orphans(self, max_age_s: float) -> int:
        """Delete uploads no message claimed within *max_age_s*, and their files; returns how many.

        An upload is claimed when the message it was sent with is stored, so
        one still unclaimed after a day was abandoned (the client gave up, or
        crashed between upload and send). File directories with no row at all
        (a crash between copying the file and registering it) go too, once as
        old.
        """
        cutoff = time.time() - max_age_s
        rows = self.store.messages.unclaimed_before(cutoff)
        self.store.messages.delete_attachments([r.id for r in rows])
        known = self.store.messages.attachment_ids()
        removed = 0
        for row in rows:
            shutil.rmtree(self._files / row.id, ignore_errors=True)
            removed += 1
        try:
            bare = [d for d in self._files.iterdir() if d.is_dir() and d.name not in known]
        except FileNotFoundError:
            bare = []
        for d in bare:
            try:
                if d.stat().st_mtime < cutoff:
                    shutil.rmtree(d)
                    removed += 1
            except OSError:
                log.warning("Could not remove orphaned attachment directory %s", d, exc_info=True)
        if removed:
            log.info("Swept %d orphaned app upload(s)", removed)
        return removed
