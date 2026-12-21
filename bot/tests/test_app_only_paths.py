"""``scripts/homelab/app-only-paths``: what deploy.sh may skip on instances without the app.

Every line must still match a file, so a rename cannot quietly shrink the list. A module the list
names must be imported only by other listed modules or by the startup code that builds the app
when it is enabled; anything else would mean shared code runs it, and a change to it would reach
instances that deploy.sh skips.
"""
from __future__ import annotations

import ast
import subprocess
from pathlib import Path, PurePosixPath

REPO = Path(__file__).resolve().parents[2]
LIST = REPO / "scripts" / "homelab" / "app-only-paths"
PACKAGE = REPO / "bot" / "src" / "claude_assistant"
# These import listed modules but construct them only with app.enabled (``features``: the Reach and Pages features,
# which ``default_features`` chooses only with the app).
GATED = {"instance", "claub_core", "features"}


def _patterns() -> list[str]:
    lines = (line.strip() for line in LIST.read_text().splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def _git_selects(pattern: str) -> list[str]:
    """The tracked files a line matches, as deploy.sh's ``git diff`` reads it (glob magic)."""
    out = subprocess.run(["git", "-C", str(REPO), "ls-files", "--", f":(glob){pattern}"],
                         check=True, capture_output=True, text=True)
    return out.stdout.splitlines()


def test_every_line_matches_a_tracked_file() -> None:
    empty = [p for p in _patterns() if not _git_selects(p)]
    assert not empty, f"lines that match no file (renamed or removed?): {empty}"


def test_the_root_markdown_line_spares_the_prompts_in_the_image() -> None:
    # `*` stays in one directory, so bot/src's Markdown (copied into the image) is not listed.
    assert all("/" not in path for path in _git_selects("*.md"))


def _listed_modules() -> set[str]:
    listed = {path for pattern in _patterns() for path in _git_selects(pattern)}
    return {PurePosixPath(p).relative_to("bot/src/claude_assistant").with_suffix("").parts[0]
            for p in listed if p.startswith("bot/src/claude_assistant/") and p.endswith(".py")}


def _imports(source: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(source.read_text())):
        if isinstance(node, ast.ImportFrom) and node.module:
            parts = node.module.split(".")
            if parts[0] == "claude_assistant" and len(parts) > 1:
                names.add(parts[1])
            elif node.module == "claude_assistant" or (node.level and not node.module):
                names.update(alias.name for alias in node.names)
            elif node.level:
                names.add(parts[0])
        elif isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if parts[0] == "claude_assistant" and len(parts) > 1:
                    names.add(parts[1])
    return names


def test_shared_modules_do_not_import_app_only_ones() -> None:
    listed = _listed_modules()
    assert {"app_v2", "app_connector", "dictation"} <= listed
    offenders = {}
    for source in PACKAGE.rglob("*.py"):
        module = source.relative_to(PACKAGE).with_suffix("").parts[0]
        if module in listed or module in GATED:
            continue
        used = _imports(source) & listed
        if used:
            offenders[str(source.relative_to(REPO))] = sorted(used)
    assert not offenders, f"shared modules import app-only ones; drop those from the list or the import: {offenders}"
