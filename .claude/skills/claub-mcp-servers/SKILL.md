---
name: claub-mcp-servers
description: Use when working on an MCP server that already ships with Claub — git, file-download, Notion, Google Gmail/Calendar (invalid_grant, scope filtering, multi-account tokens) — or on one of the personal submodule's (brokerage, hass, stats-server, nextcloud); covers where each lives, its env vars, and its failure modes
---

# Claub's Existing MCP Servers

For building a **new** server, use the `build-mcp-server` skill instead. This is the catalog of what already exists.

## Where Servers Live

| Location | Meaning |
|---|---|
| `/app/mcps/{name}/` | **Baked into the image** — source in the repo's `mcps/`, or the optional `personal/` submodule's `mcps/` (copied to the same place by the Dockerfile) |
| `/claub/mcps/{name}/` | **Instance servers** — bind-mounted from the instance's `instance/mcps/` on Homelab (root-owned), not in the repo |

The entrypoint runs `uv sync` for any `/claub/mcps/*` subdirectory containing a `pyproject.toml` on every container start, so Python instance MCPs are always ready.

Definitions are the `mcp_servers` of `claub.yaml` (and its shared base). **Which ones a process gets is its topic's `grants`** (AGENTS.md, "Topics" and "MCP Servers"): only granted servers are in its private `--mcp-config` file, with their `${VAR}` references filled in by Claub, and **`tools.mcp.allow` (kept only for granted and harness servers) plus the grant's tool rules are the hard ceiling** for what it can call. A new server reaches no topic until it is granted: `python -m claude_assistant.topics /claub/data grant <topic> <server> '*'`.

**Secrets go in the server's `env` block.** The CLI's environment is an allowlist (no `HASS_TOKEN`, `NEXTCLOUD_*`, `BROKERAGE_*`, `NOTION_TOKEN`, `STEAM_API_KEY`…), and a stdio server inherits only that plus its `env` block. So every server that reads a variable from the environment names it there, e.g. `env: {HASS_URL: "${HASS_URL}", HASS_TOKEN: "${HASS_TOKEN}"}`. For an instance server that cannot be given an `env` block, `runtime.pass_env: [NAME, …]` in `claub.yaml` passes a name through to every process.

## Catalog

| Server | Where | Tools | Notes |
|---|---|---|---|
| `git` | baked | 15 | Workspace-scoped, path-containment validated; hardened `-c` flags, refuses repos whose local config names a program (`helpers.py`) and refs/names starting with `-` (`server.py`) |
| `brokerage`, `hass`, `stats-server`, `nextcloud` | baked from `personal/` | varies | Alan's personal servers, in the private claub-personal submodule; documented in `personal/AGENTS.md` |
| `file-download` | baked | 1 | Least-privilege URL → workspace fetch |
| `google_{label}` | instance | varies | Gmail + Calendar, read-only, one per account |
| `notion` | npm-global | many | Third-party `@notionhq/notion-mcp-server`, pinned in the Dockerfile |
| `playwright` | `/app/mcps/browser/` (calls the host's browser bridge) | many | See the `claub-playwright` skill |

## Personal servers (`personal/`)

`brokerage`, `hass`, `stats-server` and `nextcloud` live in the private claub-personal repo, an optional submodule at `personal/` (`git submodule update --init` to get it). Their setup, tools, extension rules and tests are in `personal/AGENTS.md`. They run at `/app/mcps/<name>/` in the image like the repo's own servers. A checkout without the submodule has none of them.

## file-download

Subprocess server at `/app/mcps/file-download/`. Least-privilege alternative to giving an agent a shell with `curl`.

- **Tool:** `download_file(url, dest_path, max_mb=50)`.
- Writes only inside the workspace, relative paths from the top-level topic's folder (requires `CLAUB_WORKSPACE` and `CLAUB_TOP_DIR`). Cannot read local files, execute, or reach internal services (SSRF-blocked: every resolved address must be globally routable, `helpers.is_blocked_ip`; an IPv4-mapped, 6to4 or NAT64 address is judged by the IPv4 address it embeds). Hard cap 100 MB. Follows up to 5 redirects, **re-validating the host on every hop**. Each request connects to the address that was checked (`server._pinned`: the URL's host replaced by it, the name in `Host` and, for https, as the SNI and certificate name), so a second lookup that rebinds the name is never made.

## Notion

Third-party server, not ours. Installed globally into the image by the Dockerfile:

```dockerfile
RUN npm install -g @notionhq/notion-mcp-server@2.4.1
```

**Pinned on purpose** — bump the version deliberately, merge, push `main`, then deploy with `/mnt/vol2/docker/claub/shared/deploy.sh` on Homelab. `NOTION_TOKEN` is passed through in the instance's compose file; an agent uses it through a `notion` entry in `mcp_servers` (with `NOTION_TOKEN: ${NOTION_TOKEN}` in its `env`), its `tools.mcp.allow` and a grant to each topic that uses it.

## Google (Gmail + Calendar, read-only, multi-account)

An **instance** server at `/claub/mcps/google/server.py`. Exposes Gmail search/fetch and Calendar list/fetch against **one account at a time**. Multiple accounts = multiple MCP instances, each with its own token file.

**Account layout.** Each account gets `/claub/mcps/google/accounts/{label}/token.json` in the container (mode 0600; on Homelab under the instance's `instance/mcps/`). The label identifies the *account being read*, **not** the GCP project owning the OAuth client — a refresh token from project A can authorize calls against account B. Token files are gitignored via `**/token.json` in the instance repo.

**Wiring:** one `mcp_servers` entry per account in `claub.yaml`, conventionally named `google_{label}`:

```yaml
google_rhs:
  transport: stdio
  command: uv
  args: [--directory, /claub/mcps/google, run, server.py]
  env:
    GOOGLE_MCP_TOKEN: /claub/mcps/google/accounts/work/token.json
```

Each process spawns one subprocess per granted `google_*` entry, so per-account isolation is automatic and one agent can hold several accounts at once (each under its own `mcp__google_{label}__*` prefix). Each also needs `google_{label}: ["*"]` in `tools.mcp.allow` and a grant to the topics that read that account.

**Scope-based tool filtering.** At startup the server reads `token.json`'s `scopes` and registers only matching tool groups: `gmail_*` needs `gmail.readonly`, `calendar_*` needs `calendar.readonly`. A single-scope token exposes only half the catalog — agents never see tools they can't use. Startup writes one line to stderr (visible in `docker compose logs`):

```
google MCP: token=token.json, scopes=[...], registered=['gmail', 'calendar']
```

**Token replacement is hot for refresh-only swaps, cold for scope changes.** `token.json` is re-read on every `_creds()` call, so re-minting with the *same* scopes takes effect on the agent's next tool call. But the scope filter runs **once at startup** — adding or removing scopes requires recreating the instance (`deploy-all.sh --no-build <instance>`) before the tool catalog updates.

**Failure mode — `invalid_grant` / persistent 401:** the refresh token was revoked (user pulled access at <https://myaccount.google.com/permissions>, or the OAuth client/project changed upstream). Notify the user — re-minting needs a consent flow on the source machine.
