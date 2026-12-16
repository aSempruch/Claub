"""Hosted pages: an agent's HTML page at a link, and a bridge between the open tab and the agent.

Design: ``docs/superpowers/specs/2026-11-15-hosted-pages-design.md``.

An agent publishes a folder with ``index.html`` (or one HTML file) with
``publish_page`` (``pages_server``). ``PageHost.publish`` copies it into
``data/pages/<id>/<version>/`` (a temporary folder renamed into place, so a
viewer never sees a half-copied page) and records it in ``store.pages``;
the same real path always publishes to the same page, and every open
viewer is told to reload.

The user opens ``/app/pages/<id>``, Claub's own wrapper page (behind
Access). The wrapper opens the page socket (``/app/pages/<id>/socket``,
behind Access and v2's Origin check), which makes it a **viewer** and mints
its **view token**, and frames the page in a sandboxed iframe from
``/app/pages/v/<token>/``. That prefix is outside Access (a Bypass
application), so the page's own requests need no cookie: a file is served
only for a live token (404 otherwise), always with the sandbox CSP in
``page_csp``, which gives the page an opaque origin and no network beyond
its own files and a few CDNs. Every HTML file gets ``page_api.js`` injected,
so ``window.claub.state`` and ``window.claub.action`` exist before the
page's scripts run; it talks to the wrapper over a ``MessageChannel``, and
the wrapper to Claub over the socket.

State is pulled, never pushed: each viewer's latest state and actions are
kept in memory, ``page_state`` reads the active viewer's (the one opened,
touched or shown most recently) and ``page_action`` runs an action there.
A token lives while its viewer's socket is open and ``TOKEN_GRACE_S`` after;
a restart forgets them all, and a reconnecting wrapper gets a new one.
"""
from __future__ import annotations

import asyncio
import collections
import contextlib
import html
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import stat
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, Response
from starlette.routing import BaseRoute, Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from claude_assistant.app_v2.request import Refusal
from claude_assistant.app_wire import error
from claude_assistant.file_sender import _confined
from claude_assistant.store import Store
from claude_assistant.store.pages import Page

log = logging.getLogger(__name__)

PAGES = "/app/pages"
VIEW = PAGES + "/v"
STATIC = Path(__file__).resolve().parent / "pages_static"
# Pages may load scripts, styles, fonts and images from these (decks use reveal.js and the like).
CDNS = ("https://cdn.jsdelivr.net", "https://cdnjs.cloudflare.com", "https://unpkg.com")

MAX_PAGE_BYTES = 25 * 1024 * 1024
MAX_TOTAL_BYTES = 1024 ** 3  # every page of the instance together
MAX_PAGE_FILES = 500
MAX_STATE_BYTES = 64 * 1024
MAX_ARGS_BYTES = 16 * 1024
MAX_RESULT_BYTES = 64 * 1024
MAX_ACTIONS = 50
MAX_DESCRIPTION = 500
ACTION_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
MAX_FRAME_BYTES = 128 * 1024
MAX_FRAMES_PER_S = 20
MAX_VIEWERS = 20
TOKEN_GRACE_S = 600.0
ACTION_TIMEOUT_S = 5.0
CLOSE_POLICY = 1008
HTML_SUFFIXES = (".html", ".htm")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_TITLE = re.compile(r"<title[^>]*>(.*?)</title\s*>", re.I | re.S)
# Where the page API goes: after <head>, else after <html>, else after the doctype, else first.
_INJECT_AFTER = (re.compile(r"<head(\s[^>]*)?>", re.I), re.compile(r"<html(\s[^>]*)?>", re.I),
                 re.compile(r"<!doctype[^>]*>", re.I))
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/markdown", ".md")
mimetypes.add_type("font/woff2", ".woff2")


class PageError(ValueError):
    """What an agent's page tool call is told went wrong."""


def page_csp(url: str, token: str) -> str:
    """The policy of every file of a page: sandboxed (an opaque origin), its own files, the CDNs, nothing else."""
    own = f"{url}{VIEW}/{token}/"
    cdns = " ".join(CDNS)
    return "; ".join((
        "sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox",
        "default-src 'none'",
        f"script-src 'unsafe-inline' 'unsafe-eval' {own} {cdns}",
        f"style-src 'unsafe-inline' {own} {cdns} https://fonts.googleapis.com",
        f"font-src data: {own} {cdns} https://fonts.gstatic.com",
        f"img-src data: blob: {own} {cdns}",
        f"media-src data: blob: {own}",
        f"connect-src {own}",
        "frame-src 'none'",
        "form-action 'none'",
        "base-uri 'none'",
        f"frame-ancestors {url}",
    ))


def wrapper_csp(url: str) -> str:
    """The wrapper's own policy: its files only, framing only page files, never framed itself."""
    socket = ("wss://" if url.startswith("https://") else "ws://") + url.split("://", 1)[1]
    return "; ".join((
        "default-src 'self'",
        f"connect-src 'self' {socket}",
        f"frame-src {url}{VIEW}/",
        "img-src 'self' data:",
        "base-uri 'none'",
        "form-action 'none'",
        "frame-ancestors 'none'",
    ))


def _json_size(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode())


def _title(text: str, fallback: str) -> str:
    match = _TITLE.search(text)
    title = " ".join(html.unescape(match.group(1)).split()) if match else ""
    return (title or fallback)[:200]


def inject(text: str, script: str) -> str:
    """*text* (an HTML file) with *script* (a ``<script>`` element) where it runs before the page's own."""
    for pattern in _INJECT_AFTER:
        match = pattern.search(text)
        if match:
            return text[:match.end()] + script + text[match.end():]
    return script + text


@dataclass
class Viewer:
    """One open wrapper tab: its socket, its token, and what its page last said."""

    page_id: str
    token: str
    send: Callable[[dict], Awaitable[None]]
    opened_at: float
    last_active: float
    visible: bool = True
    state: Any = None
    state_at: float | None = None
    state_too_large: bool = False
    actions: list[dict] = field(default_factory=list)
    calls: dict[str, asyncio.Future] = field(default_factory=dict)
    frames: collections.deque = field(default_factory=collections.deque)
    closed: bool = False
    # Older tokens this viewer's iframe still loads from, bound to it again after a reconnect (``rebind``).
    kept: list[str] = field(default_factory=list)


@dataclass
class _Token:
    page_id: str
    expires_at: float | None  # None while its viewer's socket is open


@dataclass
class _Seen:
    """What a page's last viewer showed, kept after it closed."""

    state: Any
    state_at: float | None
    state_too_large: bool
    actions: list[dict]
    closed_at: float


class TooManyFrames(Exception):
    """The viewer broke the socket's limits: it is closed with 1008."""


@dataclass(frozen=True)
class FilePolicy:
    """What agents may read, as the file tools see it (claub.yaml ``files``): ``read``, and the ``deny``
    patterns, which apply inside each topic's folder (as ``ClaudeProcess._managed_settings`` roots them)."""

    read: bool = True
    deny: tuple[str, ...] = ()

    @classmethod
    def of(cls, config_dir: Path | None) -> FilePolicy:
        """The policy compiled into *config_dir* (``settings.json``, ``workspace-policy.json``); none without one."""
        if config_dir is None:
            return cls()
        settings = json.loads((config_dir / "settings.json").read_text())
        policy = config_dir / "workspace-policy.json"
        deny = tuple(json.loads(policy.read_text())["deny"]) if policy.exists() else ()
        return cls(read="Read" not in settings["permissions"].get("deny", []), deny=deny)

    def denies(self, inside_topic: str) -> bool:
        """Whether a path inside a topic folder (``a/b.html``), or a folder above it, matches a deny pattern."""
        parts = inside_topic.split("/")
        candidates = ["/".join(parts[:i]) for i in range(1, len(parts) + 1)]
        # ``private/**`` denies the folder itself too: everything in it is denied.
        patterns = [p for pattern in self.deny for p in (pattern, pattern.removesuffix("/**")) if p]
        return any(_glob(pattern).fullmatch(c) for pattern in patterns for c in candidates)


def _glob(pattern: str) -> re.Pattern:
    """A ``files.deny`` glob as a regex: ``**`` any depth, ``*`` and ``?`` within one name."""
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.compile(out.rstrip("/") or out)


class PageHost:
    """The instance's pages: publishing, the view tokens, the viewers and their state."""

    def __init__(self, store: Store, root: Path, url: str, *, workspace: Path,
                 roots: Callable[[str], Sequence[Path]], policy: FilePolicy = FilePolicy(),
                 clock: Callable[[], float] = time.time) -> None:
        self.store, self.root, self.url = store, root, url.rstrip("/")
        self.workspace = workspace
        self._roots = roots  # an agent's label -> where it may publish from (Layout.agent_file_roots)
        self.policy = policy
        self._clock = clock
        self._tokens: dict[str, _Token] = {}
        self._viewers: dict[str, list[Viewer]] = {}
        self._seen: dict[str, _Seen] = {}
        self._publishing = asyncio.Lock()
        self._api = (STATIC / "page_api.js").read_text().replace("__CLAUB_ORIGIN__", json.dumps(self.url))

    # --- Pages ---

    def link(self, page_id: str) -> str:
        return f"{self.url}{PAGES}/{page_id}"

    def _agent_id(self, agent: str) -> str:
        return self.store.topics.id_of(agent)

    def page(self, agent: str, ref: str) -> Page:
        """*agent*'s page *ref* names (its id or its link); ``PageError`` for any other, another agent's included."""
        match = _UUID.search(str(ref).lower())
        page = self.store.pages.get(match.group(0)) if match else None
        if page is None or page.agent != self._agent_id(agent):
            raise PageError(f"There is no page {ref!r}.")
        return page

    async def publish(self, agent: str, conversation: str, path: str) -> dict:
        """Publish *path* (a folder with ``index.html``, or one HTML file) as *agent*'s page; tell its viewers."""
        agent_id = self._agent_id(agent)
        source = self._source(agent, path)
        async with self._publishing:
            files, title, size, skipped = await asyncio.to_thread(self._files, source)
            existing = self.store.pages.by_source(agent_id, str(source))
            page_id = existing.id if existing else str(uuid.uuid4())
            others = self.store.pages.total_bytes(excluding=page_id)
            if others + size > MAX_TOTAL_BYTES:
                raise PageError(f"This instance keeps at most {MAX_TOTAL_BYTES // 1024 ** 3} GB of pages, and the "
                                f"others take {others / 1024 ** 2:.0f} MB; this page ({size / 1024 ** 2:.1f} MB) "
                                "does not fit.")
            version = existing.version + 1 if existing else 1
            await asyncio.to_thread(self._copy, files, self.root / page_id, version, self.page_api())
            page = self.store.pages.put(page_id, agent_id, str(source), title=title, conversation=conversation,
                                        size=size)
            current = self.store.pages.versions()
            await asyncio.to_thread(self._prune, current)
        updated = existing is not None
        # The page is pinned at the top of the conversation that published it, so the user finds it again.
        with contextlib.suppress(LookupError, ValueError):
            self.store.conversations.pin_link(conversation, self.link(page.id), page.title)
        viewers = list(self._viewers.get(page.id, ()))
        for viewer in viewers:
            with contextlib.suppress(Exception):
                await viewer.send({"type": "reload"})
        log.info("%s published page %s (%s, version %d, %d bytes)", agent, page.id, page.title, page.version,
                 page.bytes)
        out = {"id": page.id, "url": self.link(page.id), "title": page.title, "updated": updated,
               "viewers": len(viewers)}
        if skipped:
            out["skipped"] = skipped[:50] + ([f"... and {len(skipped) - 50} more"] if len(skipped) > 50 else [])
            out["skipped_why"] = "hidden (a leading dot) or denied to agents (files.deny); not published"
        return out

    def _source(self, agent: str, path: str) -> Path:
        given = Path(os.path.expanduser(str(path).strip()))
        if not str(path).strip():
            raise PageError("Give the path of a folder with index.html, or of one HTML file.")
        if not given.is_absolute():
            given = self.workspace / given
        given = Path(os.path.abspath(given))
        if given.is_symlink():
            raise PageError(f"{path} is a symbolic link; publish the folder or file itself.")
        if not self.policy.read:
            raise PageError("This instance gives agents no file reads (files.read), so nothing can be published.")
        roots = list(self._roots(agent))
        real = _confined(given, roots)
        if real is None:
            raise PageError(f"{path} is outside your folders (or in .git or .claude*), so it cannot be published.")
        if not real.exists():
            raise PageError(f"There is no {path}.")
        inside = next(real.relative_to(r) for r in map(lambda p: Path(os.path.realpath(p)), roots)
                      if real.is_relative_to(r))
        if any(part.startswith(".") for part in inside.parts):
            raise PageError(f"{path} is hidden (a name starting with a dot), so it cannot be published.")
        if self._denied(real):
            raise PageError(f"{path} is denied to agents (files.deny), so it cannot be published.")
        return real

    def _denied(self, real: Path) -> bool:
        """Whether *real* (a real path) is in a topic folder at a path ``files.deny`` denies."""
        if not self.policy.deny:
            return False
        machines = Path(os.path.realpath(self.workspace.parent / "machines"))
        roots = [Path(os.path.realpath(self.workspace / "topics"))]
        if machines.is_dir():  # each machine's topics/ (``Layout.topics_dirs``)
            roots += [p / "topics" for p in machines.iterdir()]
        for topics in roots:
            if real.is_relative_to(topics):
                parts = real.relative_to(topics).parts
                return len(parts) > 1 and self.policy.denies("/".join(parts[1:]))
        return False

    def _files(self, source: Path) -> tuple[list[tuple[Path, str]], str, int, list[str]]:
        """(file, its path in the page) for every file of *source*, checked against the limits; its title, its
        size, and what was left out: hidden names (a leading dot) and what ``files.deny`` denies."""
        skipped: list[str] = []
        if source.is_file():
            if source.suffix.lower() not in HTML_SUFFIXES:
                raise PageError("A single file must be an HTML file; publish a folder with index.html for more.")
            files = [(source, "index.html")]
        else:
            files = []
            for folder, dirs, names in os.walk(source):
                here = Path(folder)
                for name in list(dirs):
                    if name.startswith(".") or self._denied(here / name):
                        dirs.remove(name)
                        skipped.append((here / name).relative_to(source).as_posix() + "/")
                    elif (here / name).is_symlink():
                        raise PageError(f"{here / name} is a symbolic link; pages cannot contain links.")
                for name in names:
                    file = here / name
                    if name.startswith(".") or self._denied(file):
                        skipped.append(file.relative_to(source).as_posix())
                        continue
                    if file.is_symlink():
                        raise PageError(f"{file} is a symbolic link; pages cannot contain links.")
                    if file.is_file():
                        files.append((file, file.relative_to(source).as_posix()))
                        if len(files) > MAX_PAGE_FILES:
                            raise PageError(f"A page has at most {MAX_PAGE_FILES} files.")
            if not any(name == "index.html" for _, name in files):
                raise PageError(f"{source} has no index.html (or it is denied to agents).")
        size = sum(file.stat().st_size for file, _ in files)
        if size > MAX_PAGE_BYTES:
            raise PageError(f"A page has at most {MAX_PAGE_BYTES // (1024 * 1024)} MB; this is "
                            f"{size / (1024 * 1024):.1f} MB.")
        for file, name in files:
            if name.lower().endswith(HTML_SUFFIXES):
                try:
                    with os.fdopen(_open_regular(file), "rb") as f:
                        f.read(MAX_PAGE_BYTES + 1).decode("utf-8")
                except UnicodeDecodeError:
                    raise PageError(f"{name} is not UTF-8; save it as UTF-8 and publish again.") from None
        index = next(file for file, name in files if name == "index.html")
        with os.fdopen(_open_regular(index), "rb") as f:
            text = f.read(MAX_PAGE_BYTES).decode("utf-8", "replace")
        title = _title(text, source.stem if source.is_file() else source.name)
        return sorted(files, key=lambda f: f[1]), title, size, sorted(skipped)

    @staticmethod
    def _copy(files: list[tuple[Path, str]], folder: Path, version: int, api: str) -> None:
        """Copy *files* into ``folder/<version>``: into a staging folder first, renamed into place when complete.
        Every HTML file gets the page API (*api*) injected here, once, so serving is a plain file stream.

        Each file is opened component by component without following a link (``_open_regular``), so a
        file or folder swapped for a link after the checks cannot bring anything else in, and the size
        limit is held while copying.
        """
        folder.mkdir(parents=True, exist_ok=True)
        staging = folder / f".staging-{secrets.token_hex(4)}"
        copied = 0
        try:
            for file, name in files:
                target = staging / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with os.fdopen(_open_regular(file), "rb") as src, open(target, "wb") as dst:
                    if name.lower().endswith(HTML_SUFFIXES):
                        data = src.read(MAX_PAGE_BYTES + 1)
                        copied += len(data)
                        if copied > MAX_PAGE_BYTES:
                            raise PageError(f"A page has at most {MAX_PAGE_BYTES // (1024 * 1024)} MB.")
                        dst.write(inject(data.decode("utf-8", "replace"), api).encode())
                        continue
                    while chunk := src.read(1 << 20):
                        copied += len(chunk)
                        if copied > MAX_PAGE_BYTES:
                            raise PageError(f"A page has at most {MAX_PAGE_BYTES // (1024 * 1024)} MB.")
                        dst.write(chunk)
            final = folder / str(version)
            if final.exists():  # a publish that stopped before it was recorded
                shutil.rmtree(final)
            staging.rename(final)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise

    def _prune(self, current: dict[str, int]) -> None:
        """Keep only each page's current version under the root: older versions, staging folders left by a
        stopped publish and folders of no page go (*current*: page id -> version)."""
        for folder in self.root.iterdir():
            if folder.name not in current:
                shutil.rmtree(folder, ignore_errors=True)
                continue
            for old in folder.iterdir():
                if old.name != str(current[folder.name]):
                    shutil.rmtree(old, ignore_errors=True)

    # --- Tokens and files ---

    def _live(self, token: str) -> _Token | None:
        entry = self._tokens.get(token)
        if entry is None:
            return None
        if entry.expires_at is not None and entry.expires_at <= self._clock():
            del self._tokens[token]
            return None
        return entry

    def _sweep_tokens(self) -> None:
        now = self._clock()
        for token in [t for t, e in self._tokens.items() if e.expires_at is not None and e.expires_at <= now]:
            del self._tokens[token]

    def file(self, token: str, path: str) -> tuple[Path, Page] | None:
        """The file *path* of the page *token* is live for, or None (no live token, no such file, outside it)."""
        entry = self._live(token)
        if entry is None:
            return None
        page = self.store.pages.get(entry.page_id)
        if page is None or "\x00" in path:
            return None
        base = (self.root / page.id / str(page.version)).resolve()
        try:
            target = (base / (path.lstrip("/") or "index.html")).resolve()
        except (OSError, ValueError):
            return None
        if not target.is_relative_to(base) or not target.is_file():
            return None
        return target, page

    def page_api(self) -> str:
        return f"<script>{self._api}</script>"

    # --- Viewers ---

    def viewers(self, page_id: str) -> list[Viewer]:
        return list(self._viewers.get(page_id, ()))

    def open_viewer(self, page_id: str, send: Callable[[dict], Awaitable[None]]) -> Viewer:
        """A new viewer of *page_id* with a fresh token; ``PageError`` past ``MAX_VIEWERS``."""
        self._sweep_tokens()
        viewers = self._viewers.setdefault(page_id, [])
        if len(viewers) >= MAX_VIEWERS:
            raise PageError(f"A page has at most {MAX_VIEWERS} viewers open.")
        token = secrets.token_urlsafe(32)
        now = self._clock()
        viewer = Viewer(page_id, token, send, opened_at=now, last_active=now)
        self._tokens[token] = _Token(page_id, None)
        viewers.append(viewer)
        return viewer

    def close_viewer(self, viewer: Viewer) -> None:
        """The viewer's socket closed: its token lives ``TOKEN_GRACE_S`` more, its state is kept as the last seen."""
        if viewer.closed:
            return
        viewer.closed = True
        now = self._clock()
        for token in (viewer.token, *viewer.kept):
            entry = self._tokens.get(token)
            if entry is not None and entry.page_id == viewer.page_id:
                entry.expires_at = now + TOKEN_GRACE_S
        viewers = self._viewers.get(viewer.page_id, [])
        if viewer in viewers:
            viewers.remove(viewer)
        if not viewers:
            self._viewers.pop(viewer.page_id, None)
        self._seen[viewer.page_id] = _Seen(viewer.state, viewer.state_at, viewer.state_too_large,
                                           list(viewer.actions), now)
        for future in viewer.calls.values():
            if not future.done():
                future.set_exception(PageError("The page was closed before it answered."))

    def receive(self, viewer: Viewer, text: str) -> None:
        """One frame from *viewer*'s wrapper; ``TooManyFrames`` when it broke the socket's limits."""
        now = self._clock()
        viewer.frames.append(now)
        while viewer.frames and viewer.frames[0] <= now - 1.0:
            viewer.frames.popleft()
        if len(viewer.frames) > MAX_FRAMES_PER_S:
            raise TooManyFrames(f"more than {MAX_FRAMES_PER_S} frames a second")
        if len(text.encode()) > MAX_FRAME_BYTES:
            raise TooManyFrames(f"a frame over {MAX_FRAME_BYTES} bytes")
        try:
            frame = json.loads(text)
        except ValueError:
            return
        if not isinstance(frame, dict):
            return
        kind = frame.get("type")
        if kind == "state":
            if frame.get("too_large") or _json_size(frame.get("state")) > MAX_STATE_BYTES:
                viewer.state_too_large = True
            else:
                viewer.state, viewer.state_too_large = frame.get("state"), False
            viewer.state_at = now
        elif kind == "actions":
            viewer.actions = _checked_actions(frame.get("list"))
        elif kind == "rebind":
            self.rebind(viewer, frame.get("token"))
        elif kind == "active":
            viewer.visible = frame.get("visible") is not False
            if viewer.visible:
                viewer.last_active = now
        elif kind == "result":
            future = viewer.calls.get(str(frame.get("call_id")))
            if future is None or future.done():
                return
            if frame.get("ok") is True:
                value = frame.get("value")
                if _json_size(value) > MAX_RESULT_BYTES:
                    future.set_exception(PageError(f"The action's result was over {MAX_RESULT_BYTES // 1024} KB."))
                else:
                    future.set_result(value)
            else:
                future.set_exception(PageError(f"The action failed in the page: {str(frame.get('error'))[:500]}"))

    def rebind(self, viewer: Viewer, token: Any) -> None:
        """After a reconnect (a restart, a long sleep) the wrapper names the token its iframe was loaded with, so
        the page's later fetches keep working: an unknown or expired one is bound to *viewer* again, as is a
        live one of the same page; another page's is ignored. The socket is Access-verified, and the token
        must look like one Claub makes (``secrets.token_urlsafe(32)``), so none weaker can be chosen."""
        if not isinstance(token, str) or not _TOKEN.fullmatch(token) or token == viewer.token:
            return
        entry = self._live(token)
        if entry is not None and entry.page_id != viewer.page_id:
            return
        self._tokens[token] = _Token(viewer.page_id, None)
        if token not in viewer.kept and len(viewer.kept) < 8:
            viewer.kept.append(token)

    def _active(self, page_id: str) -> Viewer | None:
        """The viewer the user is looking at: the most recently active visible one, else the most recent."""
        viewers = self._viewers.get(page_id)
        return max(viewers, key=lambda v: (v.visible, v.last_active)) if viewers else None

    def _default(self, agent: str) -> Page:
        """The page the user looked at most recently among *agent*'s with a viewer open."""
        agent_id = self._agent_id(agent)
        open_pages = [(viewer.last_active, page_id) for page_id in self._viewers
                      if (viewer := self._active(page_id)) is not None]
        for _, page_id in sorted(open_pages, reverse=True):
            page = self.store.pages.get(page_id)
            if page is not None and page.agent == agent_id:
                return page
        raise PageError("None of your pages is open now; name one with page (its id or link).")

    def state(self, agent: str, ref: str | None = None) -> dict:
        """``page_state``: the page, its active viewer, and that viewer's state and actions."""
        page = self.page(agent, ref) if ref else self._default(agent)
        body: dict[str, Any] = {"id": page.id, "title": page.title, "url": self.link(page.id)}
        viewer = self._active(page.id)
        if viewer is not None:
            body["viewer"] = {"open": True, "since": _iso(viewer.opened_at), "viewers": len(self._viewers[page.id]),
                              "visible": viewer.visible, "last_active": _iso(viewer.last_active)}
            state, state_at, too_large, actions = viewer.state, viewer.state_at, viewer.state_too_large, viewer.actions
        else:
            seen = self._seen.get(page.id)
            body["viewer"] = {"open": False, "closed_at": _iso(seen.closed_at) if seen else None}
            state, state_at, too_large, actions = ((seen.state, seen.state_at, seen.state_too_large, seen.actions)
                                                   if seen else (None, None, False, []))
        body.update(state=state, state_at=_iso(state_at) if state_at else None, actions=actions)
        if too_large:
            body["note"] = f"The page's last state was over {MAX_STATE_BYTES // 1024} KB, so it was dropped."
        return body

    async def act(self, agent: str, name: str, args: Any = None, ref: str | None = None) -> dict:
        """``page_action``: run *name* in the active viewer; its value and the state after it."""
        page = self.page(agent, ref) if ref else self._default(agent)
        viewer = self._active(page.id)
        if viewer is None:
            seen = self._seen.get(page.id)
            when = f"; it was closed at {datetime.fromtimestamp(seen.closed_at).strftime('%H:%M')}" if seen else ""
            raise PageError(f"No one has {page.title!r} open{when}.")
        names = [a["name"] for a in viewer.actions]
        if name not in names:
            have = f"it has {', '.join(names)}" if names else "it has none"
            raise PageError(f"{page.title!r} has no action {name!r}; {have}.")
        if _json_size(args) > MAX_ARGS_BYTES:
            raise PageError(f"An action's args are at most {MAX_ARGS_BYTES // 1024} KB.")
        call_id = secrets.token_hex(8)
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        viewer.calls[call_id] = future
        try:
            await viewer.send({"type": "action", "call_id": call_id, "name": name, "args": args})
            value = await asyncio.wait_for(future, ACTION_TIMEOUT_S)
        except asyncio.TimeoutError:
            raise PageError(f"{page.title!r} did not answer {name!r} within {ACTION_TIMEOUT_S:.0f} s.") from None
        finally:
            viewer.calls.pop(call_id, None)
        return {"value": value, "state": viewer.state}

    def open_now(self, agent: str) -> str:
        """The "Pages open now" section of *agent*'s voice prompt; empty when none of its pages is open."""
        try:
            agent_id = self._agent_id(agent)
        except KeyError:
            return ""
        lines = []
        for page_id in list(self._viewers):
            viewer = self._active(page_id)
            page = self.store.pages.get(page_id)
            if viewer is None or page is None or page.agent != agent_id:
                continue
            actions = ", ".join(a["name"] for a in viewer.actions) or "none"
            lines.append(f"- {page.title} (id {page.id}); actions: {actions}")
        if not lines:
            return ""
        return "\n".join(["## Pages open now", *lines, "",
                          "Use page_state and page_action to see and steer them; the user sees the page, not "
                          "your words about it."])

    # --- HTTP ---

    def routes(self, authorize: Callable[[Any], Awaitable[Any]]) -> list[BaseRoute]:
        """The wrapper and its files and socket (behind Access and *authorize*), and the page files (by token)."""
        async def checked(request: Request, handler: Callable[[Request], Awaitable[Response]]) -> Response:
            try:
                await authorize(request.headers)
            except Refusal as r:
                return r.response()
            return await handler(request)

        async def wrapper_file(request: Request) -> Response:
            return await checked(request, self._wrapper_file)

        async def wrapper(request: Request) -> Response:
            return await checked(request, self._wrapper)

        return [
            Route(f"{VIEW}/{{token}}/{{path:path}}", self._page_file, methods=["GET", "HEAD"]),
            Route(PAGES + "/wrapper.{ext:str}", wrapper_file, methods=["GET", "HEAD"]),
            WebSocketRoute(PAGES + "/{id}/socket", lambda ws: self._socket(ws, authorize)),
            Route(PAGES + "/{id}", wrapper, methods=["GET", "HEAD"]),
        ]

    @staticmethod
    def _not_found() -> Response:
        response = error(404, "not_found", "There is no such page.")
        response.headers.update({"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                                 "Referrer-Policy": "no-referrer"})
        return response

    async def _page_file(self, request: Request) -> Response:
        token = request.path_params["token"]
        found = self.file(token, request.path_params.get("path", ""))
        if found is None:
            return self._not_found()
        target, _ = found
        # The page's origin is opaque, so its own fetches, module scripts and fonts are cross-origin: they
        # need CORS. Never credentialed, and the token in the path is the only key either way.
        headers = {"Content-Security-Policy": page_csp(self.url, token), "X-Content-Type-Options": "nosniff",
                   "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "Access-Control-Allow-Origin": "*"}
        # HTML files had the page API injected at publish (``_copy``): every file is streamed as it is.
        media = ("text/html; charset=utf-8" if target.suffix.lower() in HTML_SUFFIXES
                 else mimetypes.guess_type(target.name)[0] or "application/octet-stream")
        return FileResponse(target, media_type=media, headers=headers)

    async def _wrapper_file(self, request: Request) -> Response:
        ext = request.path_params["ext"]
        if ext not in ("js", "css"):
            return self._not_found()
        return FileResponse(STATIC / f"wrapper.{ext}", media_type="text/javascript" if ext == "js" else "text/css",
                            headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"})

    async def _wrapper(self, request: Request) -> Response:
        page_id = request.path_params["id"]
        page = self.store.pages.get(page_id) if _UUID.fullmatch(page_id) else None
        if page is None:
            return self._not_found()
        body = (STATIC / "wrapper.html").read_text().replace("__TITLE__", html.escape(page.title))
        # COOP: a popup the page opens (allow-popups-to-escape-sandbox) gets no opener, so it cannot
        # navigate this tab (reverse tabnabbing).
        return HTMLResponse(body, headers={
            "Content-Security-Policy": wrapper_csp(self.url), "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
            "Cross-Origin-Opener-Policy": "same-origin"})

    async def _socket(self, websocket: WebSocket, authorize: Callable[[Any], Awaitable[Any]]) -> None:
        """``WS /app/pages/{id}/socket``: one viewer. Down: ``hello {token}``, ``action``, ``reload``.
        Up: ``state``, ``actions``, ``active``, ``result``. Past the limits it is closed with 1008."""
        try:
            await authorize(websocket.headers)
        except Refusal as r:
            await websocket.send_denial_response(r.response())
            return
        page_id = websocket.path_params["id"]
        if not _UUID.fullmatch(page_id) or self.store.pages.get(page_id) is None:
            await websocket.send_denial_response(error(404, "not_found", "There is no such page."))
            return
        lock = asyncio.Lock()

        async def send(frame: dict) -> None:
            async with lock:
                await websocket.send_text(json.dumps(frame))

        try:
            viewer = self.open_viewer(page_id, send)
        except PageError as exc:
            await websocket.send_denial_response(error(429, "too_many_viewers", str(exc)))
            return
        try:
            await websocket.accept()
            await send({"type": "hello", "token": viewer.token})
            while True:
                message = await websocket.receive()
                if message["type"] == "websocket.disconnect":
                    break
                text = message.get("text")
                if text is None:
                    text = (message.get("bytes") or b"").decode("utf-8", "replace")
                try:
                    self.receive(viewer, text)
                except TooManyFrames as exc:
                    log.info("Closing a viewer of page %s: %s", page_id, exc)
                    await websocket.close(code=CLOSE_POLICY)
                    break
        except (WebSocketDisconnect, RuntimeError, OSError):
            pass
        finally:
            self.close_viewer(viewer)


def _open_regular(path: Path) -> int:
    """A read descriptor of the regular file *path* (a real path), opened from ``/`` one component at a time
    without following links; ``PageError`` when any component is now a link or it is not a regular file."""
    parts = path.parts[1:]
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts[:-1]:
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        # O_NONBLOCK: a FIFO swapped in does not hang the publish (a regular file ignores it).
        file_fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except OSError:
        raise PageError(f"{path} changed while it was published (a link?); publish it again.") from None
    finally:
        os.close(fd)
    if not stat.S_ISREG(os.fstat(file_fd).st_mode):
        os.close(file_fd)
        raise PageError(f"{path} is not a regular file.")
    return file_fd


def _checked_actions(raw: Any) -> list[dict]:
    """The page's action list, as far as it is valid: at most ``MAX_ACTIONS``, names by ``ACTION_NAME``."""
    out: list[dict] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            continue
        if not ACTION_NAME.fullmatch(item["name"]) or any(a["name"] == item["name"] for a in out):
            continue
        action = {"name": item["name"]}
        if isinstance(item.get("description"), str) and item["description"].strip():
            action["description"] = item["description"].strip()[:MAX_DESCRIPTION]
        out.append(action)
        if len(out) == MAX_ACTIONS:
            break
    return out


def _iso(at: float) -> str:
    return datetime.fromtimestamp(at).astimezone().isoformat(timespec="seconds")
