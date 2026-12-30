"""Helpers for the browser MCP: path checks, the upload schema rewrite, the
tool list cache and the "saved to file" confirmations. No network."""
from __future__ import annotations

import base64
import errno
import json
import mimetypes
import os
import re
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path

UPLOAD_TOOL = "browser_file_upload"
UPLOAD_DESCRIPTION = ("Pick files in the file chooser that the last click opened. "
                      "Paths are absolute. No paths cancels the chooser.")
# What the agent sees: container paths. The proxy reads them and sends the
# upstream its own `files` payloads.
UPLOAD_SCHEMA = {
    "type": "object",
    "properties": {
        "paths": {
            "anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}],
            "default": None,
            "title": "Paths",
        },
    },
    "title": "browser_file_uploadArguments",
}

NO_REQUESTS = "(no xhr/fetch responses yet)"
_HEAD_RE = re.compile(r"^URL: [^\n]*\nTitle: [^\n]*", re.MULTILINE)


# Folders an agent must never write into or upload from: files there become
# live without a shell (git hooks fire on commit; .claude/ and topic
# skills/subagents/ contents are picked up as config, skills and subagents).
# The same rules as mcps/file-download.
PROTECTED_DIRS = frozenset({".git", ".claude"})
TOPIC_PROTECTED_DIRS = frozenset({"skills", "subagents"})


def _protected_dir(parts: tuple[str, ...]) -> str | None:
    protected = sorted(PROTECTED_DIRS.intersection(parts))
    if protected:
        return protected[0]
    if parts and parts[0] in TOPIC_PROTECTED_DIRS:
        return parts[0]
    if len(parts) >= 3 and parts[0] == "topics" and parts[2] in TOPIC_PROTECTED_DIRS:
        return parts[2]
    if len(parts) >= 5 and parts[0] == "machines" and parts[2] == "topics" and parts[4] in TOPIC_PROTECTED_DIRS:
        return parts[4]
    return None

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


@dataclass(frozen=True)
class Place:
    """A checked path: a root (resolved once) and the components below it.
    Opening it walks the components with directory fds and O_NOFOLLOW, so a
    symlink swapped in after the check is refused, never followed."""
    shown: str  # the caller's own spelling, for messages
    what: str   # "filename" or "upload path"
    root: str
    parts: tuple[str, ...]

    @property
    def path(self) -> str:
        return os.path.join(self.root, *self.parts)


def _place(path, roots, what: str, verb: str) -> Place:
    """Resolve symlinks and `..` once and check the result: inside a root
    and in no protected folder."""
    if not isinstance(path, str) or not path or "\0" in path:
        raise ValueError(f"{what} {path!r} is not a valid path")
    if not os.path.isabs(path):
        raise ValueError(f"{what} {path} must be an absolute path")
    real = os.path.realpath(path)
    for root in roots:
        root_real = os.path.realpath(root)
        if real == root_real or real.startswith(root_real.rstrip("/") + "/"):
            rel = os.path.relpath(real, root_real)
            parts = () if rel == "." else tuple(rel.split(os.sep))
            protected = _protected_dir(parts)
            if protected:
                raise ValueError(f"{what} {path} is inside a protected folder "
                                 f"({protected})")
            return Place(path, what, root_real, parts)
    raise ValueError(f"{what} {path} is outside the folders you may {verb} "
                     f"({', '.join(roots)})")


def _not_followed(place: Place, part: str) -> ValueError:
    return ValueError(f"{place.what} {place.shown}: {part} is a symlink or not a folder "
                      "(symlinks are not followed)")


def _open_parent(place: Place, create: bool) -> int:
    """A directory fd for the place's parent, reached from the root without
    following any symlink; `create` makes missing folders on the way."""
    if create:
        os.makedirs(place.root, exist_ok=True)
    fd = os.open(place.root, _DIR_FLAGS)
    try:
        for part in place.parts[:-1]:
            if create:
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
            try:
                nxt = os.open(part, _DIR_FLAGS, dir_fd=fd)
            except OSError as e:
                if e.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise _not_followed(place, part) from None
                raise
            os.close(fd)
            fd = nxt
        return fd
    except BaseException:
        os.close(fd)
        raise


def output_path(filename, roots) -> Place:
    """Where a `filename` may be written, checked before any upstream call.
    Symlinks and `..` are resolved first, so neither can lead outside the
    roots or into a protected folder."""
    place = _place(filename, roots, "filename", "save to")
    if not place.parts or os.path.isdir(place.path):
        raise ValueError(f"filename {filename} is a directory")
    return place


def write_output(place: Place, data: bytes) -> None:
    """Write `data` to a checked place, following no symlink: the folders
    are walked by fd, the bytes go to a new temp file in the final folder,
    which is then renamed over the name (rename replaces, never follows)."""
    dfd = _open_parent(place, create=True)
    try:
        name = place.parts[-1]
        try:
            st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
        except FileNotFoundError:
            st = None
        if st is not None and not stat.S_ISREG(st.st_mode):
            raise ValueError(f"filename {place.shown} is a symlink or not a regular file "
                             "(symlinks are not followed)")
        tmp = f".{name[:200]}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o666, dir_fd=dfd)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.rename(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
        except BaseException:
            try:
                os.unlink(tmp, dir_fd=dfd)
            except OSError:
                pass
            raise
    finally:
        os.close(dfd)


def _open_upload(place: Place) -> int:
    dfd = _open_parent(place, create=False)
    try:
        # O_NONBLOCK: a FIFO must not hang the open; reads of a regular
        # file ignore it.
        return os.open(place.parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                       | os.O_CLOEXEC, dir_fd=dfd)
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise _not_followed(place, place.parts[-1]) from None
        raise ValueError(f"upload path {place.shown} is not a file") from None
    finally:
        os.close(dfd)


def upload_files(paths, roots, cap: int) -> list[dict]:
    """Check every path, then read them into `files` payloads. Each file is
    opened without following symlinks and read from that fd, no more than
    the size it had when opened. Nothing is read until all paths pass and
    the total size fits under `cap`."""
    if not isinstance(paths, list):
        raise ValueError("paths must be a list of absolute paths")
    checked = []
    for path in paths:
        place = _place(path, roots, "upload path", "upload from")
        if not place.parts or not os.path.isfile(place.path):
            raise ValueError(f"upload path {path} is not a file")
        checked.append(place)
    opened: list[tuple[Place, int, int]] = []
    try:
        total = 0
        for place in checked:
            fd = _open_upload(place)
            opened.append((place, fd, 0))
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"upload path {place.shown} is not a file")
            opened[-1] = (place, fd, st.st_size)
            total += st.st_size
        if total > cap:
            raise ValueError(f"the files add up to {total / 2**20:.1f} MiB; uploads are "
                             f"limited to {cap // 2**20} MiB in total")
        files = []
        for place, fd, size in opened:
            with os.fdopen(fd, "rb", closefd=False) as f:
                data = f.read(size)
            name = os.path.basename(place.shown)
            files.append({
                "name": name,
                "mime_type": mimetypes.guess_type(name)[0] or "application/octet-stream",
                "data_b64": base64.b64encode(data).decode("ascii"),
            })
        return files
    finally:
        for _, fd, _ in opened:
            os.close(fd)


def rewrite_tools(tools: list[dict]) -> list[dict]:
    """The agent-facing tool list: upstream's, with the upload tool taking
    container paths instead of payloads."""
    out = []
    for tool in tools:
        if tool.get("name") == UPLOAD_TOOL:
            tool = {**tool, "description": UPLOAD_DESCRIPTION,
                    "inputSchema": UPLOAD_SCHEMA}
        out.append(tool)
    return out


def valid_tools(data) -> list[dict] | None:
    if not isinstance(data, list):
        return None
    for tool in data:
        if not (isinstance(tool, dict) and isinstance(tool.get("name"), str)
                and isinstance(tool.get("inputSchema"), dict)):
            return None
    return data


def load_cache(path: Path) -> list[dict] | None:
    try:
        return valid_tools(json.loads(Path(path).read_text()))
    except (OSError, ValueError):
        return None


def save_cache(path: Path, tools: list[dict]) -> bool:
    """Replace the cache atomically when it differs. True when it changed."""
    path = Path(path)
    if load_cache(path) == tools:
        return False
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(tools, indent=1) + "\n")
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    return True


def _ending(text: str) -> bytes:
    return (text if text.endswith("\n") else text + "\n").encode()


def _text(content: list[dict]) -> str:
    return "".join(c.get("text", "") for c in content if c.get("type") == "text")


def saved_output(tool: str, filename: str, content: list[dict]) -> tuple[bytes, str]:
    """What to write for a `filename` call and what to tell the agent.

    `content` is the upstream result's content list (wire format). The
    confirmations match the wording agents saw when sleight-mcp wrote the
    files itself; `filename` is the agent's own spelling.
    """
    if tool == "browser_take_screenshot":
        image = next((c for c in content if c.get("type") == "image"), None)
        if image is None:
            raise ValueError("the browser returned no image")
        return base64.b64decode(image["data"]), f"Saved the screenshot to {filename}"
    text = _text(content)
    if tool == "browser_snapshot":
        head = _HEAD_RE.search(text)
        if head is None:
            return _ending(text), f"Saved the snapshot ({len(text)} chars) to {filename}"
        # Page events (dialogs, new tabs) come before the head; they are
        # news for the agent, not part of the snapshot.
        notes = text[:head.start()].rstrip("\n")
        body = text[head.end():].removeprefix("\n\n")
        message = f"Saved the snapshot ({len(body)} chars) to {filename}\n{head.group()}"
        data = text[head.start():]
        return _ending(data), f"{notes}\n\n{message}" if notes else message
    if tool == "browser_network_requests":
        lines = [line for line in text.splitlines() if line.strip() and line != NO_REQUESTS]
        return ("\n".join(lines) + "\n").encode(), f"Saved {len(lines)} requests to {filename}"
    return text.encode(), f"Saved the result ({len(text)} chars) to {filename}"
