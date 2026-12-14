"""Android app releases, served by protocol v2 (2.9; one per app since 2.30) so the app updates itself
and the other apps it installs.

A publisher (the Android repository's ``tools/publish-release.sh``, or any app's
build) ``PUT``s a signed release APK to ``/app/v2/android/release?app_id=…``; the
app reads ``GET /android/releases`` (or one with ``GET /android/release?app_id=``)
and fetches ``GET /android/release/apk?app_id=…`` when a ``version_code`` is above
the installed one. Without ``app_id`` each means the Claub app itself
(``CLAUB_APP_ID``). Android itself refuses an update signed by another key, so
the server checks only that a release is newer and not empty.

One release per app is kept, in ``<data>/android/<app_id>/``: ``app.apk`` and
``release.json`` (the ``AndroidRelease``). A publish streams the body to a
temporary file in that folder, hashing it, and renames both into place, the APK
first; a reader that races it may get the new APK with the old record, whose
``sha256`` then fails the app's check, and the app tries again later.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from collections.abc import AsyncIterator
from pathlib import Path

APK_NAME = "app.apk"
RECORD_NAME = "release.json"
APK_MIME = "application/vnd.android.package-archive"
# A release APK is about 35 MB; Cloudflare refuses bodies over 100 MB anyway.
MAX_APK_BYTES = 200 * 1024 * 1024
MAX_VERSION_NAME = 64
MAX_LABEL = 100
CLAUB_APP_ID = "com.asempruch.claub"
# Android's package name rule: two or more dot-separated segments, each a letter then letters, digits or _.
_APP_ID = re.compile(r"[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+")


class ReleaseError(Exception):
    """A publish refused: status, code and a sentence, as protocol v2's error body."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class AndroidReleases:
    """The Android releases this instance holds, one per app."""

    def __init__(self, directory: Path) -> None:
        self.dir = directory

    @staticmethod
    def app_id(raw: str | None) -> str:
        """*raw* (a request's ``app_id``) checked; absent or empty is the Claub app."""
        if not raw:
            return CLAUB_APP_ID
        if len(raw) > 255 or not _APP_ID.fullmatch(raw):
            raise ReleaseError(400, "bad_request", "app_id must be an Android package name.")
        return raw

    def apk(self, app_id: str) -> Path:
        return self.dir / app_id / APK_NAME

    def current(self, app_id: str = CLAUB_APP_ID) -> dict | None:
        """The app's ``AndroidRelease``, or None when none was published (or its files are gone)."""
        try:
            record = json.loads((self.dir / app_id / RECORD_NAME).read_text())
        except (OSError, ValueError):
            return None
        if not isinstance(record, dict) or not self.apk(app_id).is_file():
            return None
        return {**record, "app_id": app_id}

    def all(self) -> list[dict]:
        """Every app's release, ordered by ``app_id``."""
        try:
            names = sorted(p.name for p in self.dir.iterdir() if p.is_dir() and _APP_ID.fullmatch(p.name))
        except OSError:
            return []
        return [r for r in map(self.current, names) if r is not None]

    async def publish(self, body: AsyncIterator[bytes], *, length: int, version_code: int,
                      version_name: str, actor: str, app_id: str = CLAUB_APP_ID, label: str = "") -> dict:
        """Store *app_id*'s release from *body* (exactly *length* bytes) and return its ``AndroidRelease``."""
        if length <= 0:
            raise ReleaseError(400, "bad_request", "The release is empty.")
        if length > MAX_APK_BYTES:
            raise ReleaseError(413, "too_large", f"A release may be at most {MAX_APK_BYTES // (1024 * 1024)} MiB.")
        if version_code <= 0 or not version_name or len(version_name) > MAX_VERSION_NAME:
            raise ReleaseError(400, "bad_request", "A release needs a positive version_code and a version_name.")
        if len(label) > MAX_LABEL:
            raise ReleaseError(400, "bad_request", f"A label may be at most {MAX_LABEL} characters.")
        self._check_newer(app_id, version_code)
        folder = self.dir / app_id
        folder.mkdir(parents=True, exist_ok=True)
        digest, size = hashlib.sha256(), 0
        fd, tmp_name = tempfile.mkstemp(dir=folder, prefix=".upload-", suffix=".apk")
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as out:
                async for chunk in body:
                    size += len(chunk)
                    if size > length:
                        raise ReleaseError(400, "bad_request", "The body is longer than its Content-Length.")
                    digest.update(chunk)
                    out.write(chunk)
            if size != length:
                raise ReleaseError(400, "bad_request", "The body is shorter than its Content-Length.")
            # Checked again: another publish may have finished while this one was uploading.
            self._check_newer(app_id, version_code)
            record = {
                "version_code": version_code, "version_name": version_name, "sha256": digest.hexdigest(),
                "size": size, "published_at": time.time(), "published_by": actor,
            }
            if label:
                record["label"] = label
            os.replace(tmp, self.apk(app_id))
            record_tmp = folder / f".{RECORD_NAME}.tmp"
            record_tmp.write_text(json.dumps(record))
            os.replace(record_tmp, folder / RECORD_NAME)
            return {**record, "app_id": app_id}
        finally:
            tmp.unlink(missing_ok=True)

    def _check_newer(self, app_id: str, version_code: int) -> None:
        held = self.current(app_id)
        if held is not None and version_code <= held["version_code"]:
            raise ReleaseError(409, "stale_release",
                               f"This server already holds version {held['version_code']} of {app_id}; publish a higher one.")
