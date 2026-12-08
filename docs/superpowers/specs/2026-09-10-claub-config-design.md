# Claub configuration layer

Users edit `config/claub.yaml` (version 1), `config/INSTRUCTIONS.md`, plain
`config/agents/<name>.md` instruction files, and `config/skills/`. Neither backend's
native settings syntax is part of that interface. The existing `agents.yaml`
configuration remains a separate legacy mode; presence of `claub.yaml` selects
new mode and errors never fall back to legacy mode.

A strict compiler validates YAML and produces internal settings, MCP definitions,
and agent definitions in a private temporary directory outside all workspaces.
The existing backend adapters consume these generated artifacts. No source config
or workspace is rewritten. Generated artifacts are discarded on process exit.

Version 1 retains backend, model, effort, compact_pct, allowed_user_ids,
heartbeat, agent_groups, and agent channel/display/avatar options. `skills` lists
replace allowed_skills. `hooks` has start, stop, can_stop lists. `tools` has boolean
web_search/web_fetch and mcp allow/deny maps from server name to lists of exact
tool names or `*`. `files` has read/write booleans (default true) and workspace-
relative deny globs. `mcp_servers` defines named stdio/http connections using
transport, command/args/env/cwd or url/headers and positive timeout fields.
Agent tools are additive allows; global denies always win. Per-agent MCP server
connections override global connections. Native shell/delegation are unavailable
in managed mode. Web fetch on Codex is rejected because there is no equivalent.

Global instructions default to INSTRUCTIONS.md; per-agent instructions default to
agents/<name>.md. Explicit instruction paths must remain inside config. Instructions
are plain Markdown. Workspace INSTRUCTIONS.md is supported by both adapters;
existing legacy workspace files remain readable. Models/effort validate through
backend checks. Unknown keys, malformed values and unsupported settings fail with
field-specific messages. Credentials remain environment references where possible.

Test only synthetic instances with temporary workspaces and disposable Docker
containers. No production config, workspace, browser lifecycle hook, MCP service,
Discord token, or production volume is supplied to these tests. The live image
remains the committed Sol release. Test both adapter command translation and a
real Sol turn/MCP/files/compaction/resume using the new configuration.

## Adapter decisions verified during implementation

Claude resolves file permission patterns relative to native settings, so its
adapter generates absolute workspace-root rules from a normalized private policy
sidecar. It never treats the temporary settings directory as the workspace.
Workspace prefixes containing native permission glob metacharacters are rejected.
Codex consumes workspace-root-relative rules through its existing scoped tools.
Claude rejects MCP cwd and per-server timeout options that its CLI cannot honor.
