"""Harness reads of agent-writable files must stay inside the approved roots."""
import base64

import pytest

from claude_assistant.workspace_files import list_directory, read_text_file, read_workspace_image


def test_reads_and_lists_workspace_files(tmp_path):
    (tmp_path / ".claude-skills/demo").mkdir(parents=True)
    (tmp_path / ".claude-skills/demo/SKILL.md").write_text("hello")
    (tmp_path / "notes.md").write_text("notes")
    assert read_text_file(tmp_path, ".claude-skills/demo/SKILL.md") == "hello"
    assert read_text_file(tmp_path, tmp_path / "notes.md") == "notes"
    assert list_directory(tmp_path, ".") == [".claude-skills/", "notes.md"]


@pytest.mark.parametrize("path", ["../outside", ".codex/auth.json", ".claude/settings.json", ".agents/a", "auth.json", "config.toml", ".env", ".env.local"])
def test_read_rejects_escape_and_protected_paths(tmp_path, path):
    root = tmp_path / "workspace"
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("secret")
    with pytest.raises(ValueError):
        read_text_file(root, path)


def test_symlink_escape_rejected(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    (tmp_path / "secret").write_text("secret")
    (root / "escape").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError):
        read_text_file(root, "escape/secret")
    assert list_directory(root, ".") == []


def test_protected_file_alias_rejected(tmp_path):
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex/auth.json").write_text("secret")
    (tmp_path / "innocent").symlink_to(tmp_path / ".codex/auth.json")
    (tmp_path / "alias").symlink_to(tmp_path / ".codex", target_is_directory=True)
    for path in ["innocent", "alias/auth.json", ".codex/../ordinary"]:
        with pytest.raises(ValueError):
            read_text_file(tmp_path, path)
    assert list_directory(tmp_path, ".") == []


def test_binary_and_oversize_files_rejected(tmp_path):
    (tmp_path / "binary").write_bytes(b"hi\x00there")
    (tmp_path / "invalid").write_bytes(b"\xff")
    (tmp_path / "large").write_bytes(b"a" * (1024 * 1024 + 1))
    for path in ["binary", "invalid", "large"]:
        with pytest.raises(ValueError):
            read_text_file(tmp_path, path)


def test_list_has_bounded_results(tmp_path):
    for i in range(1001):
        (tmp_path / str(i)).touch()
    with pytest.raises(ValueError, match="1000"):
        list_directory(tmp_path, ".")


def test_internal_symlink_and_absolute_paths_work(tmp_path):
    (tmp_path / "real").write_text("text")
    (tmp_path / "alias").symlink_to(tmp_path / "real")
    assert read_text_file(tmp_path, str(tmp_path / "alias")) == "text"


def test_hard_links_cannot_expose_external_files(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    secret = tmp_path / "secret"
    secret.write_text("secret")
    (root / "alias").hardlink_to(secret)
    with pytest.raises(ValueError):
        read_text_file(root, "alias")


def test_read_workspace_image_returns_original_png_bytes(tmp_path):
    png = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Wl6ZAAAAABJRU5ErkJggg==')
    (tmp_path / 'photo.bin').write_bytes(png)
    assert read_workspace_image(tmp_path, 'photo.bin', read_roots=[tmp_path / 'missing']) == ('image/png', png)


@pytest.mark.parametrize('data,mime', [
    (b'\xff\xd8\xff\xe0jpeg', 'image/jpeg'),
    (b'GIF87aimage', 'image/gif'),
    (b'GIF89aimage', 'image/gif'),
    (b'RIFF\x10\x00\x00\x00WEBPVP8 image', 'image/webp'),
])
def test_read_workspace_image_identifies_magic_bytes(tmp_path, data, mime):
    (tmp_path / 'image').write_bytes(data)
    assert read_workspace_image(tmp_path, 'image') == (mime, data)


def test_read_workspace_image_supports_only_approved_attachments(tmp_path):
    workspace = tmp_path / 'workspace'
    downloads = tmp_path / 'downloads'
    workspace.mkdir()
    downloads.mkdir()
    image = downloads / 'image.gif'
    image.write_bytes(b'GIF89aimage')
    assert read_workspace_image(workspace, str(image), read_roots=[downloads]) == ('image/gif', b'GIF89aimage')
    with pytest.raises(ValueError, match='outside'):
        read_workspace_image(workspace, str(image))
    (workspace / 'alias').symlink_to(image)
    with pytest.raises(ValueError, match='outside'):
        read_workspace_image(workspace, 'alias')
    (workspace / 'hardlink').hardlink_to(image)
    with pytest.raises(ValueError, match='single link'):
        read_workspace_image(workspace, 'hardlink')


def test_read_workspace_image_missing_read_root_grants_nothing(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    missing = tmp_path / "attachments" / "main"
    with pytest.raises(ValueError, match="outside"):
        read_workspace_image(root, str(missing / "image.png"), read_roots=[missing])
    assert not missing.exists()


def test_read_workspace_image_rejects_protected_alias(tmp_path):
    (tmp_path / '.codex').mkdir()
    (tmp_path / '.codex/secret').write_bytes(b'GIF89asecret')
    (tmp_path / 'alias').symlink_to(tmp_path / '.codex/secret')
    with pytest.raises(ValueError, match='Protected'):
        read_workspace_image(tmp_path, 'alias')


def test_read_workspace_image_rejects_oversize_and_fake_image(tmp_path):
    (tmp_path / 'fake.png').write_text('not actually an image')
    with pytest.raises(ValueError, match='image'):
        read_workspace_image(tmp_path, 'fake.png')
    with (tmp_path / 'large').open('wb') as stream:
        stream.write(b'GIF89a')
        stream.truncate(20 * 1024 * 1024 + 1)
    with pytest.raises(ValueError, match='20 MiB'):
        read_workspace_image(tmp_path, 'large')
