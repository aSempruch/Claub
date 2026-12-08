"""The Android app's release, served by protocol v2 (2.9) so the app updates itself.

``tools/publish-release.sh`` in the Android repository builds the signed release
APK and ``PUT``s it to ``/app/v2/android/release``; the app reads
``GET /android/release`` and fetches ``GET /android/release/apk`` when its
``version_code`` is above its own. Android itself refuses an update signed by
another key, so the server checks only that a release is newer and not empty.

One release is kept, in ``<data>/android/``: ``claub.apk`` and ``release.json``
(the ``AndroidRelease``). A publish streams the body to a temporary file in that
folder, hashing it, and renames both into place, the APK first; a reader that
races it may get the new APK with the old record, whose ``sha256`` then fails
the app's check, and the app tries again later.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from collections.abc import AsyncIterator
from pathlib import Path

APK_NAME = "claub.apk"
RECORD_NAME = "release.json"
APK_MIME = "application/vnd.android.package-archive"
# A release APK is about 35 MB; Cloudflare refuses bodies over 100 MB anyway.
MAX_APK_BYTES = 200 * 1024 * 1024
MAX_VERSION_NAME = 64


class ReleaseError(Exception):
    """A publish refused: status, code and a sentence, as protocol v2's error body."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class AndroidReleases:
    """The one Android release this instance holds."""

    def __init__(self, directory: Path) -> None:
        self.dir = directory

    @property
    def apk(self) -> Path:
        return self.dir / APK_NAME

    def current(self) -> dict | None:
        """The ``AndroidRelease``, or None when none was published (or its files are gone)."""
        try:
            record = json.loads((self.dir / RECORD_NAME).read_text())
        except (OSError, ValueError):
            return None
        return record if isinstance(record, dict) and self.apk.is_file() else None

    async def publish(self, body: AsyncIterator[bytes], *, length: int, version_code: int,
                      version_name: str, actor: str) -> dict:
        """Store a release from *body* (exactly *length* bytes) and return its ``AndroidRelease``."""
        if length <= 0:
            raise ReleaseError(400, "bad_request", "The release is empty.")
        if length > MAX_APK_BYTES:
            raise ReleaseError(413, "too_large", f"A release may be at most {MAX_APK_BYTES // (1024 * 1024)} MiB.")
        if version_code <= 0 or not version_name or len(version_name) > MAX_VERSION_NAME:
            raise ReleaseError(400, "bad_request", "A release needs a positive version_code and a version_name.")
        self._check_newer(version_code)
        self.dir.mkdir(parents=True, exist_ok=True)
        digest, size = hashlib.sha256(), 0
        fd, tmp_name = tempfile.mkstemp(dir=self.dir, prefix=".upload-", suffix=".apk")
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
            self._check_newer(version_code)
            record = {
                "version_code": version_code, "version_name": version_name, "sha256": digest.hexdigest(),
                "size": size, "published_at": time.time(), "published_by": actor,
            }
            os.replace(tmp, self.apk)
            record_tmp = self.dir / f".{RECORD_NAME}.tmp"
            record_tmp.write_text(json.dumps(record))
            os.replace(record_tmp, self.dir / RECORD_NAME)
            return record
        finally:
            tmp.unlink(missing_ok=True)

    def _check_newer(self, version_code: int) -> None:
        held = self.current()
        if held is not None and version_code <= held["version_code"]:
            raise ReleaseError(409, "stale_release",
                               f"This server already holds version {held['version_code']}; publish a higher one.")
