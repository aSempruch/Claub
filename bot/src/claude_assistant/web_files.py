"""The web app's built files, served at ``/`` beside ``/app/v2`` (claub.yaml ``app.web``).

Same origin and port as the API, so the page needs no CORS and the
Access cookie covers both. ``/assets/*`` (hashed names) is cached for
ever; every other file, ``index.html``, ``sw.js`` and
``manifest.webmanifest`` among them, is ``no-cache``. ``sw.js`` may
control the whole origin. There is no fallback to ``index.html``: a path
that names no file under the root is 404, and so is anything that
resolves outside it (``..``, an encoded ``..``, a link). With Access a
request needs the same verified sign-in as v2; in token mode (the
conformance server) the files are public.
"""
from __future__ import annotations

import logging
import mimetypes
from pathlib import Path
from typing import Any

from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

from claude_assistant.access import ForeignHost, KeysUnavailable, Unauthorized

log = logging.getLogger(__name__)

FOREVER = "public, max-age=31536000, immutable"
mimetypes.add_type("application/manifest+json", ".webmanifest")
mimetypes.add_type("text/javascript", ".js")


def _not_found() -> Response:
    return JSONResponse({"error": "not_found", "message": "There is no such file."}, status_code=404)


class WebFiles:
    def __init__(self, root: Path, auth: Any) -> None:
        self.root = root.resolve()
        self._auth = auth  # a callable returning the connector's current AppAuth

    def file(self, path: str) -> Path | None:
        """The file *path* names under the root, or None (missing, a directory, or outside the root)."""
        relative = path.lstrip("/") or "index.html"
        if "\x00" in relative:
            return None
        try:
            target = (self.root / relative).resolve()
        except (OSError, ValueError):
            return None
        if not target.is_relative_to(self.root) or not target.is_file():
            return None
        return target

    async def serve(self, request: Request) -> Response:
        if request.url.path.startswith("/app/v2/"):  # the API's own 404, as without app.web
            return _not_found()
        auth = self._auth()
        if auth.mode != "token":
            try:
                actor = await auth.actor(request.headers)
            except ForeignHost:
                return JSONResponse({"error": "forbidden_host",
                                     "message": "This server answers only on this machine's own names."},
                                    status_code=403)
            except Unauthorized:
                return JSONResponse({"error": "unauthorized", "message": "Sign in to use this server."},
                                    status_code=401)
            except KeysUnavailable as exc:
                return JSONResponse({"error": "unavailable", "message": "The sign-in cannot be checked right now.",
                                     "retry_after_s": exc.retry_after_s}, status_code=503,
                                    headers={"Retry-After": str(int(exc.retry_after_s))})
            if actor.embed is not None:
                return JSONResponse({"error": "forbidden", "message": "This sign-in is for one embed only."},
                                    status_code=403)
        target = self.file(request.url.path)
        if target is None:
            return _not_found()
        relative = target.relative_to(self.root).as_posix()
        headers = {"Cache-Control": FOREVER if relative.startswith("assets/") else "no-cache",
                   "X-Content-Type-Options": "nosniff"}
        if relative == "sw.js":
            headers["Service-Worker-Allowed"] = "/"
        return FileResponse(target, headers=headers)

    def route(self) -> Route:
        """The catch-all, listed after every API route so those come first."""
        return Route("/{path:path}", self.serve, methods=["GET", "HEAD"])
