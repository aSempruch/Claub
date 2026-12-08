from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from claude_assistant.attachments import (
    KEEP_DAYS,
    _format_size,
    sanitize_filename,
    download_attachments,
    _dedupe_name,
    prune_attachments,
)


# --- Fakes ---

@dataclass
class FakeAttachment:
    filename: str
    size: int
    content_type: str | None = "application/octet-stream"
    payload: bytes = b"data"
    raises: Exception | None = None

    async def save(self, fp: Any) -> int:
        if self.raises is not None:
            raise self.raises
        Path(fp).write_bytes(self.payload)
        return len(self.payload)


@dataclass
class FakeMessage:
    id: int = 1234567890
    attachments: list[FakeAttachment] = field(default_factory=list)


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


# --- download_attachments ---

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


@pytest.mark.asyncio
async def test_download_prunes_expired_attachments_of_every_agent(tmp_path: Path) -> None:
    old = tmp_path / "journalist" / "7"
    old.mkdir(parents=True)
    _age(old, KEEP_DAYS + 1)
    msg = FakeMessage(id=8, attachments=[FakeAttachment(filename="a.txt", size=4)])

    await download_attachments(msg, "main", base_dir=tmp_path)

    assert not old.exists()
    assert (tmp_path / "main" / "8" / "a.txt").is_file()


@pytest.mark.asyncio
async def test_no_attachments_returns_empty(tmp_path: Path) -> None:
    msg = FakeMessage(attachments=[])
    footer = await download_attachments(msg, "main", base_dir=tmp_path)
    assert footer == ""
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_single_attachment_writes_file_and_returns_footer(tmp_path: Path) -> None:
    att = FakeAttachment(filename="photo.png", size=412 * 1024, content_type="image/png", payload=b"PNGDATA")
    msg = FakeMessage(id=42, attachments=[att])

    footer = await download_attachments(msg, "main", base_dir=tmp_path)

    saved = tmp_path / "main" / "42" / "photo.png"
    assert saved.is_file()
    assert saved.read_bytes() == b"PNGDATA"
    assert footer.startswith("\n\n[Attachments")
    assert f"deleted after {KEEP_DAYS} days" in footer
    assert "sandbox sees them read-only at the same paths" in footer
    assert str(saved) in footer
    assert "(image/png, 412.0 KB)" in footer
    assert footer.endswith("]")


@pytest.mark.asyncio
async def test_multiple_attachments_each_listed_in_order(tmp_path: Path) -> None:
    a = FakeAttachment(filename="a.txt", size=10, content_type="text/plain", payload=b"a" * 10)
    b = FakeAttachment(filename="b.pdf", size=2048, content_type="application/pdf", payload=b"b" * 2048)
    msg = FakeMessage(id=99, attachments=[a, b])

    footer = await download_attachments(msg, "journalist", base_dir=tmp_path)

    assert (tmp_path / "journalist" / "99" / "a.txt").read_bytes() == b"a" * 10
    assert (tmp_path / "journalist" / "99" / "b.pdf").read_bytes() == b"b" * 2048
    # Both files appear, a before b
    a_pos = footer.find("a.txt")
    b_pos = footer.find("b.pdf")
    assert 0 < a_pos < b_pos


@pytest.mark.asyncio
async def test_unsafe_filename_sanitized_in_path_and_footer(tmp_path: Path) -> None:
    att = FakeAttachment(filename="my photo (1).png", size=4, payload=b"data")
    msg = FakeMessage(id=7, attachments=[att])

    footer = await download_attachments(msg, "main", base_dir=tmp_path)

    saved = tmp_path / "main" / "7" / "my_photo__1_.png"
    assert saved.is_file()
    assert "my_photo__1_.png" in footer
    # Original unsafe name not used as a real path component
    assert not (tmp_path / "main" / "7" / "my photo (1).png").exists()


@pytest.mark.asyncio
async def test_one_failure_does_not_block_others(tmp_path: Path) -> None:
    good = FakeAttachment(filename="good.txt", size=4, payload=b"good")
    bad = FakeAttachment(filename="bad.bin", size=8, raises=RuntimeError("network down"))
    msg = FakeMessage(id=5, attachments=[good, bad])

    footer = await download_attachments(msg, "main", base_dir=tmp_path)

    assert (tmp_path / "main" / "5" / "good.txt").read_bytes() == b"good"
    assert "good.txt" in footer
    assert "(failed: bad.bin" in footer
    assert "network down" in footer


@pytest.mark.asyncio
async def test_missing_content_type_omitted_gracefully(tmp_path: Path) -> None:
    att = FakeAttachment(filename="thing", size=3, content_type=None, payload=b"abc")
    msg = FakeMessage(id=1, attachments=[att])

    footer = await download_attachments(msg, "main", base_dir=tmp_path)

    # Footer should not contain the literal string "None"
    assert "None" not in footer
    assert "thing" in footer
    assert "3 B" in footer


@pytest.mark.asyncio
async def test_within_message_collision_deduplicated(tmp_path: Path) -> None:
    # Two filenames that sanitize to the same string
    a = FakeAttachment(filename="日本語.txt", size=3, payload=b"AAA")
    b = FakeAttachment(filename="한국어.txt", size=3, payload=b"BBB")
    msg = FakeMessage(id=11, attachments=[a, b])

    footer = await download_attachments(msg, "main", base_dir=tmp_path)

    first = tmp_path / "main" / "11" / "___.txt"
    second = tmp_path / "main" / "11" / "____2.txt"
    assert first.read_bytes() == b"AAA"
    assert second.read_bytes() == b"BBB"
    assert str(first) in footer
    assert str(second) in footer


@pytest.mark.asyncio
async def test_voice_attachments_accept_image_and_text_without_persistence_prompt(tmp_path: Path) -> None:
    message = FakeMessage(id=31, attachments=[
        FakeAttachment("screen.png", 8, "image/png", b"\x89PNG\r\n\x1a\n"),
        FakeAttachment("notes.txt", 5, "text/plain", b"notes"),
    ])
    footer = await download_attachments(message, "main", base_dir=tmp_path, voice=True)
    assert (tmp_path / "main" / "31" / "screen.png").exists()
    assert (tmp_path / "main" / "31" / "notes.txt").read_bytes() == b"notes"
    assert "image/png" in footer and "text/plain" in footer
    assert "available for this turn only" in footer
    assert "Move to your workspace" not in footer


@pytest.mark.asyncio
async def test_voice_attachment_over_size_is_not_saved(tmp_path: Path) -> None:
    message = FakeMessage(id=32, attachments=[FakeAttachment(
        "large.bin", 21 * 1024 * 1024, "application/octet-stream", b"x",
    )])
    footer = await download_attachments(message, "main", base_dir=tmp_path, voice=True)
    assert "failed: large.bin" in footer
    assert not (tmp_path / "main" / "32" / "large.bin").exists()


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


@pytest.mark.asyncio
async def test_discord_footer_keeps_failures_in_place(tmp_path: Path) -> None:
    message = FakeMessage(id=77, attachments=[
        FakeAttachment("one.png", 4, "image/png"),
        FakeAttachment("two.bin", 9, raises=OSError("disk full")),
        FakeAttachment("three.txt", 2048, None),
    ])
    footer = await download_attachments(message, "main", base_dir=tmp_path)
    d = tmp_path / "main" / "77"
    assert footer == (
        "\n\n[Attachments — deleted after 7 days. The sandbox sees them read-only at the same "
        "paths: convert files Read cannot open there, and copy anything worth keeping into your "
        f"workspace.\n- {d / 'one.png'} (image/png, 4 B)\n- (failed: two.bin — disk full)\n"
        f"- {d / 'three.txt'} (2.0 KB)]"
    )
