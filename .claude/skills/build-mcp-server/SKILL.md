---
name: build-mcp-server
description: Use when building, wiring, or testing a NEW custom MCP server for a Claub agent — covers server structure, FastMCP patterns, config wiring, permissions, and isolated testing
---

# Building Custom MCP Servers

Build a small MCP server when an agent needs access to an external API or capability. This gives least-privilege access — the agent can only call the tools the server exposes. **Prefer an MCP server over granting Bash permissions to run scripts.**

For servers that already exist (git, file-download, Google, Notion, and the personal submodule's), use the `claub-mcp-servers` skill instead.

## Location & Structure

Instance servers live in `/claub/mcps/{server-name}/` inside the container — bind-mounted from the instance's `instance/mcps/{server-name}/` on Homelab (Alan's: `/mnt/vol2/docker/claub/alan/instance/mcps/`, root-owned, so write it through the instance container). This keeps custom MCPs with the instance config, not in the repo.

```
/mnt/vol2/docker/claub/<instance>/instance/mcps/{server-name}/   # host path on Homelab
  pyproject.toml    # dependencies: mcp[cli], plus any needed libs (httpx, etc.)
  server.py         # FastMCP server with @mcp.tool() decorated functions
```

Servers meant to ship with the project instead go in the repo's `mcps/` (Alan's personal ones in the `personal/` submodule's `mcps/`), both baked into the image at `/app/mcps/`.

## Minimal Server Pattern

```python
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("server-name")

@mcp.tool()
async def my_tool(param: str) -> str:
    """Tool description — used by Claude to understand when to call it."""
    # ... implementation ...
    return result

if __name__ == "__main__":
    mcp.run(transport="stdio")
```

## Minimal pyproject.toml

No build-system needed for script-only servers:

```toml
[project]
name = "server-name"
version = "0.1.0"
requires-python = ">=3.10"
dependencies = ["mcp[cli]"]
```

## Wiring It Up

1. Create the server in the instance's `mcps/{server-name}/` (`/claub/mcps/` in its container).
2. Define it under `mcp_servers` in `/claub/config/claub.yaml`:
   ```yaml
   mcp_servers:
     server-name:
       transport: stdio
       command: uv
       args: [--directory, /claub/mcps/server-name, run, server.py]
   ```
   Paths here are **container** paths (`/claub/...`), not host paths.
3. Allow its tools in `claub.yaml` (`tools.mcp.allow.server-name: ["*"]`) and grant it to each topic that should have it (`python -m claude_assistant.topics /claub/data grant <topic> server-name '*'`). **The allow list and the grants are the hard ceiling** — a tool missing from them is silently unavailable.
4. Update the agent's `TOPIC.md` to reference the MCP tool instead of scripts.
5. On Homelab: `/mnt/vol2/docker/claub/shared/deploy.sh --no-build <instance>` — the entrypoint runs `uv sync` for every `/claub/mcps/*` dir with a `pyproject.toml` on each start, so dependencies install automatically.
6. Test (below).

## Key Rules

- **No `print()`** in MCP servers — it corrupts the stdio JSON-RPC stream. Use `logging` or `print(..., file=sys.stderr)`. Stderr is visible in `docker logs claub-<instance>-claub-1`.
- Tools can be sync or async. `@mcp.tool()` auto-generates JSON schema from type hints and docstrings.
- Need the calling agent's identity? Read `CLAUB_AGENT_NAME` from the environment — the bot sets it per process (with `CLAUB_CONVERSATION_ID`, `CLAUB_TOPIC_ID`, `CLAUB_BROWSER_PROFILE`, and the paths `CLAUB_WORKSPACE`, `CLAUB_TOPIC_DIR` and `CLAUB_TOP_DIR`). Root file paths at `CLAUB_TOP_DIR` (the conversation's top-level topic folder) and keep them inside `CLAUB_WORKSPACE`.
- Need a secret or any other container variable? Name it in the server's `env` block in `claub.yaml` (`MY_TOKEN: ${MY_TOKEN}`): the process environment is an allowlist, Claub fills the reference into that one server's entry only, and a topic without the server's grant never sees it. After adding the server, grant it to the topics that should have it (`python -m claude_assistant.topics /claub/data grant <topic> <server> '*'`).

## Testing

Test in isolation first, with a config file holding only the new server (agent prompts and other MCPs can mask failures):

```bash
docker exec -i claub-alan-claub-1 sh -c 'cat > /tmp/one-mcp.json' <<'EOF'
{"mcpServers": {"server-name": {"command": "uv", "args": ["--directory", "/claub/mcps/server-name", "run", "server.py"]}}}
EOF
docker exec claub-alan-claub-1 claude -p \
  --permission-mode acceptEdits \
  --mcp-config /tmp/one-mcp.json \
  --no-session-persistence --output-format json \
  -- "Call mcp__server-name__{tool} and show the raw result"
```

Then the full agent test, which loads the real prompt, the topic's granted servers, and the allow list:

```bash
docker exec claub-alan-claub-1 uv run --project /app/bot \
  python -m claude_assistant.debug_agent {agent} -p "test prompt"
```

The debug CLI runs with `--no-session-persistence`. See the `claub-logs` skill for more on it.
