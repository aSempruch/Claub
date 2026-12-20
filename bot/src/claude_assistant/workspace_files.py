"""Confined, checked reads of workspace files for the harness itself.

Claub reads agent-writable files (workspace instructions, self-authored
skills, image attachments) before handing them to Claude. All paths are
checked before opening, and descriptor-relative, no-follow opens keep
concurrent symlink changes from redirecting a read outside the approved roots.
"""
from __future__ import annotations

import os
from pathlib import Path
import stat

MAX_FILE_BYTES = 1024 * 1024
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_LIST_ENTRIES = 1000
_PROTECTED = {
    ".codex", ".claude", ".agents", ".opencode", ".git", ".ssh",
    "auth.json", "config.toml", ".credentials.json", ".mcp.json",
    "settings.json", "settings.local.json", ".env",
}


def _protected(path: Path) -> bool:
    return any(part.lower() in _PROTECTED or part.lower().startswith(".env.") for part in path.parts)


def _checked_path(workspace: Path, path: str, read_roots: list[Path]) -> tuple[Path, Path]:
    if not isinstance(path, str) or not path or "\x00" in path:
        raise ValueError("path must be a nonempty string")
    requested = Path(path)
    if _protected(requested):
        raise ValueError("Protected configuration path")
    candidate = requested if requested.is_absolute() else workspace / requested
    try:
        resolved = candidate.resolve()
    except (RuntimeError, OSError) as exc:
        raise ValueError("Cannot resolve path") from exc
    if _protected(resolved):
        raise ValueError("Protected configuration path")
    for root in [workspace, *read_roots]:
        if resolved.is_relative_to(root):
            return root, resolved.relative_to(root)
    raise ValueError("Path is outside the approved workspace or read roots")


def _directory_fd(root: Path, parts: tuple[str, ...]) -> int:
    """Walk only real directories; never follow links after path validation."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for part in parts:
            next_fd = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def _read_bytes(root: Path, relative: Path, limit: int) -> bytes:
    parent_fd = _directory_fd(root, relative.parts[:-1])
    try:
        fd = os.open(relative.name or ".", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("Only regular files with a single link are supported")
            if info.st_size > limit:
                raise ValueError(f"File exceeds the {limit // (1024 * 1024)} MiB limit")
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError(f"File exceeds the {limit // (1024 * 1024)} MiB limit")
        return data
    finally:
        os.close(parent_fd)


def _resolve_read_roots(read_roots: list[Path] | None) -> list[Path]:
    roots = []
    for read_root in read_roots or []:
        try:
            roots.append(Path(read_root).resolve(strict=True))
        except FileNotFoundError:
            # Downloads are created lazily; absence grants no additional access.
            continue
    return roots


def read_text_file(root: Path, path: str | Path) -> str:
    """Read a UTF-8 text file (up to 1 MiB) confined to ``root``.

    The file must be a regular file with a single link; symlinks out of the
    root and protected configuration paths are refused.
    """
    root = Path(root).resolve(strict=True)
    base, relative = _checked_path(root, str(path), [])
    data = _read_bytes(base, relative, MAX_FILE_BYTES)
    try:
        content = data.decode("utf-8")
    except UnicodeError as exc:
        raise ValueError("Only UTF-8 text files are supported") from exc
    if "\x00" in content:
        raise ValueError("Binary files are not supported")
    return content


def list_directory(root: Path, path: str | Path) -> list[str]:
    """List one directory confined to ``root``, sorted, directories with a ``/``.

    Entries that resolve outside the root or onto protected paths are left out.
    """
    root = Path(root).resolve(strict=True)
    base, relative = _checked_path(root, str(path), [])
    directory_fd = _directory_fd(base, relative.parts)
    try:
        results = []
        with os.scandir(directory_fd) as entries:
            for count, entry in enumerate(entries, 1):
                if count > MAX_LIST_ENTRIES:
                    raise ValueError("Directory exceeds the 1000-entry limit")
                try:
                    _checked_path(root, str(base / relative / entry.name), [])
                except ValueError:
                    continue
                results.append(entry.name + ("/" if entry.is_dir(follow_symlinks=False) else ""))
        return sorted(results)
    finally:
        os.close(directory_fd)


def read_workspace_image(
    workspace: Path, path: str, *, read_roots: list[Path] | None = None,
) -> tuple[str, bytes]:
    """Read an approved image up to 20 MiB and identify its MIME by signature.

    This identifies PNG/JPEG/GIF/WebP headers; image decoding is left to the model.
    """
    workspace = Path(workspace).resolve(strict=True)
    root, relative = _checked_path(workspace, path, _resolve_read_roots(read_roots))
    data = _read_bytes(root, relative, MAX_IMAGE_BYTES)
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif data.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif data.startswith((b"GIF87a", b"GIF89a")):
        mime = "image/gif"
    elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        mime = "image/webp"
    else:
        raise ValueError("Unsupported image: expected PNG, JPEG, GIF, or WebP magic bytes")
    return mime, data
