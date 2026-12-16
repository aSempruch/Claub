from __future__ import annotations

import os
import time
from pathlib import Path

from claude_assistant.attachments import (
    KEEP_DAYS,
    _format_size,
    sanitize_filename,
    prune_attachments,
)


# --- sanitize_filename ---

def test_sanitize_passthrough_safe_chars() -> None:
    assert sanitize_filename("photo.png") == "photo.png"
    assert sanitize_filename("my-file_v2.tar.gz") == "my-file_v2.tar.gz"


def test_sanitize_replaces_unsafe_chars() -> None:
    assert sanitize_filename("my photo (1).png") == "my_photo__1_.png"


def test_sanitize_strips_path_components() -> None:
    assert sanitize_filename("../etc/passwd") == "passwd"
    assert sanitize_filename("a/b/c.txt") == "c.txt"
    assert sanitize_filename(r"C:\windows\evil.exe") == "evil.exe"


def test_sanitize_replaces_unicode() -> None:
    # Each non-ASCII char becomes one underscore
    assert sanitize_filename("日本語.txt") == "___.txt"


def test_sanitize_empty_falls_back() -> None:
    assert sanitize_filename("") == "attachment"
    assert sanitize_filename(".") == "attachment"
    assert sanitize_filename("..") == "attachment"
    # All-unsafe stripped to nothing also falls back
    assert sanitize_filename("///") == "attachment"


# --- _format_size ---

def test_format_size_bytes() -> None:
    assert _format_size(0) == "0 B"
    assert _format_size(512) == "512 B"
    assert _format_size(1023) == "1023 B"


def test_format_size_kb() -> None:
    assert _format_size(1024) == "1.0 KB"
    assert _format_size(412 * 1024) == "412.0 KB"


def test_format_size_mb() -> None:
    assert _format_size(1024 * 1024) == "1.0 MB"
    assert _format_size(int(2.5 * 1024 * 1024)) == "2.5 MB"


# --- prune_attachments ---

def _age(path: Path, days: float) -> None:
    t = time.time() - days * 86400
    os.utime(path, (t, t))


def test_prune_removes_only_message_dirs_past_the_keep_window(tmp_path: Path) -> None:
    old = tmp_path / "main" / "1"
    fresh = tmp_path / "tutor" / "2"
    for d in (old, fresh):
        d.mkdir(parents=True)
        (d / "f.pdf").write_bytes(b"x")
    _age(old, KEEP_DAYS + 1)
    _age(fresh, KEEP_DAYS - 1)

    prune_attachments(tmp_path)

    assert not old.exists()
    assert (fresh / "f.pdf").is_file()
    assert (tmp_path / "main").is_dir()  # agent folders stay; the sandbox mounts them


def test_prune_tolerates_missing_base_dir(tmp_path: Path) -> None:
    prune_attachments(tmp_path / "absent")


# --- footer_for ---

def test_footer_for_lists_files_in_order(tmp_path: Path) -> None:
    from claude_assistant.attachments import FailedFile, SavedFile, footer_for

    a = tmp_path / "a.pdf"
    a.write_bytes(b"x" * 2048)
    b = tmp_path / "b.unknownext"
    b.write_bytes(b"yz")
    footer = footer_for([SavedFile(a, "application/pdf"), FailedFile("c.bin", "boom"), SavedFile(b)])
    assert footer == (
        "\n\n[Attachments — deleted after 7 days. The sandbox sees them read-only at the same "
        "paths: convert files Read cannot open there, and copy anything worth keeping into your "
        f"workspace.\n- {a} (application/pdf, 2.0 KB)\n- (failed: c.bin — boom)\n- {b} (2 B)]"
    )
    assert footer_for([]) == ""
