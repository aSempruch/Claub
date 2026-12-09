#!/bin/bash
set -e

# Persist Claude login in its named volume. Claub compiles claub.yaml into
# private settings and instructions at startup; it never copies instance config
# into the shared Claude home.
mkdir -p ~/.claude
touch -a ~/.claude/claude-symlink.json
ln -sf ~/.claude/claude-symlink.json ~/.claude.json

# Persist Antigravity CLI (agy) login in its named volume and register Claub's
# PreToolUse policy guard (a no-op unless CLAUB_AGY_POLICY_FILE is set).
mkdir -p ~/.gemini/antigravity-cli ~/.gemini/config
if [ -f /app/hooks/agy-policy-hook.py ]; then
    python3 -c '
import json
from pathlib import Path
p = Path.home() / ".gemini" / "config" / "hooks.json"
try:
    data = json.loads(p.read_text()) if p.is_file() else {}
    if not isinstance(data, dict):
        data = {}
except ValueError:
    data = {}
data["claub-policy"] = {
    "PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": "/app/hooks/agy-policy-hook.py"}]}]
}
p.write_text(json.dumps(data, indent=2) + "\n")
'
fi

# --- directories ---
# The old layout's parent of the agents' workspaces, unless the instance was
# moved to the topics layout (workspace/): beside a moved instance it would
# stop the bot, which refuses to start with both trees.
[ -e "${CLAUB_HOME:-/claub}/workspace" ] || mkdir -p "${CLAUB_HOME:-/claub}/workspaces"
# Browser output (snapshots, screenshots) the playwright MCP saves for agents
# to read; an ordinary directory in this container, not shared with the host.
mkdir -p /tmp/playwright
# --- end of directories ---

# The baked-in MCP servers' dependencies are installed in the image (Dockerfile).

# Install dependencies for instance MCP servers (user-provided)
for dir in "$CLAUB_HOME/mcps"/*/; do
    if [ -f "$dir/pyproject.toml" ]; then
        uv sync --directory "$dir" 2>&1 | tail -1
    fi
done

exec uv run claude-assistant
