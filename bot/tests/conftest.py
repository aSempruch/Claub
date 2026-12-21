import sys
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from claude_assistant.store import Store


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    """The instance database, in a temporary file, migrated and empty."""
    store = Store.open(tmp_path / "data" / "claub.sqlite3")
    yield store
    store.close()


@pytest.fixture(autouse=True)
def _fresh_mcp_helpers() -> None:
    """Each MCP server in ``mcps/`` imports its own ``helpers`` module by that bare name (``from helpers import``).

    Loaded by path in one process, the first server's ``helpers`` would stay in ``sys.modules`` and the next
    server would import the wrong one, so each test starts without it.
    """
    sys.modules.pop("helpers", None)


@pytest.fixture(autouse=True)
def _auth_accepted() -> Iterator[MagicMock]:
    """main() probes ``claude auth status`` at startup; tests that run main() must not run the real CLI."""
    with patch("claude_assistant.instance.require_auth") as probe:
        yield probe
