"""An instance's paths: attachments live under its home (``CLAUB_HOME``), not in a shared /tmp."""
from __future__ import annotations

from pathlib import Path

from claude_assistant import browser
from claude_assistant.layout import Layout


def test_attachments_live_under_the_instance_home(tmp_path: Path, store) -> None:
    layout = Layout.open(tmp_path, store)
    assert layout.attachments_dir == tmp_path / "attachments" and layout.attachments_dir.is_dir()
    assert layout.read_roots("main") == [tmp_path / "attachments" / "main", browser.OUTPUT_DIR]
    assert layout.read_roots("main", remote=True) == [tmp_path / "attachments" / "main"]
    assert layout.agent_file_roots("main") == [tmp_path / "workspace", *layout.read_roots("main")]
