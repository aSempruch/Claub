# Exec Bridge

Host-side daemon that spawns a throwaway `claub-exec` container per
`mcp__sandbox__run` / `install` call, mounting only the calling instance's
workspace (one folder per topic, `topics/<folder>`) and, read-only, its Discord
attachments. Each topic folder's existing `.claude/` and `.git/` are mounted
read-only: a job could otherwise rewrite `.git/config`, whose keys
(core.fsmonitor, filters, aliases) name programs that the git MCP's git would
run as root in the bot container. Missing ones are not mounted (Docker would
create an empty directory for each in every topic folder); a job may then make
a `.git` where there is none, which the git MCP's config check covers. The
bridge refuses a request when the workspace, `topics/`, a topic folder or its
`.git` or `.claude` is a symlink, and so does the sandbox MCP. A nested
repository's `.git` (for example `topics/<folder>/project/.git`) stays
writable from jobs; the git MCP's own config check is what protects those.
The sandbox image has no git, so no job workflow needs a writable `.git`. The
Docker socket never
enters the bot container — this daemon holds that authority on the host.
Mirrors `scripts/playwright-bridge/`.

One bridge serves **every Claub instance on the host**; sandboxes are a standard
feature of each instance, for all of its agents. The `X-Exec-Secret` a request
carries selects the instance, and with it the workspace root, so instances
can never reach each other's workspaces. The path segment after `/exec/` and
`/install/` is the caller's agent label, checked by pattern only (topics are
made while the bot runs) and used in the job name.

**This deployment (since 2026-11-14):** the live bridge is the
`claub-link-execbridge` container in Homelab's Komodo stack `claub-link`
(config `/mnt/vol2/docker/claub/link/exec-bridge/config.json`), set up as in
[Linux host, bridge in a container](#linux-host-bridge-in-a-container). The
Mac Mini's launchd job `com.asempruch.exec-bridge` is disabled; the macOS
sections below describe that layout for a Mac that runs instances itself.
On Homelab, "restart the bridge" means redeploying `claub-link` as a whole
stack through Komodo, and an instance is recreated with
`/mnt/vol2/docker/claub/shared/deploy.sh --no-build <instance>`, never
`docker compose up`.

## Endpoints

| Method | Path | Body | Network |
|---|---|---|---|
| POST | `/exec/{agent}` | `{"top", "command", "timeout", "cwd"?, "env"?, "path_prepend"?}` | LAN-blocked internet |
| POST | `/install/{agent}` | `{"top", "packages": [str]}` — no command field | LAN-blocked internet |
| GET | `/status` | — | — |

Every endpoint needs the instance's `X-Exec-Secret` (401 otherwise).
`/status` returns `{"running": {agent: count}}` for the caller's instance only.

Every request carries `top` (`topics/<folder>`, the conversation's top-level
topic): it must be an existing topic folder on the host (400 otherwise). A job
mounts the whole workspace at `/claub/workspace` and the attachments root
read-only at `/claub/attachments`, and uses `top`'s `.venv` and
`.uv-cache`; `/install` installs into that `.venv`.

`/exec` starts in `cwd` (relative to the workspace; `top` when empty), adds `env` as
`docker run -e` flags (PATH, HOME, MPLCONFIGDIR, UV_CACHE_DIR and
UV_PYTHON_DOWNLOADS are reserved) and puts `path_prepend` ahead of the default
PATH. Invalid values return 400, as does a `timeout` that is not an integer
(seconds; absent or null means the default) and a body that is not a JSON
object. Each of stdout and stderr keeps its first 1 MiB (`stdout_truncated`,
`stderr_truncated`); the rest is read and discarded, so a job that prints more
still ends on its own. Its result adds `pwd`, the shell's final
directory, or `null` when unknown; the wrapper reports it through a per-call
marker frame on stderr that the bridge strips. `/install` ignores all three.

Each job gets its own firewall. Requests cannot choose a network or bypass
its rules. Package installation still accepts names only, validated by the
bridge before it builds the installer command.

## Per-job firewall

For every `/exec` and `/install` call the bridge starts a throwaway container
from the `claub-sandbox-network` image (`claub-exec-net-*`), polls until
`lanblock check` confirms its rules are in place, and runs the job with
`--network container:ID`. A trusted shell guard checks the network namespace
identity before user code starts. The firewall container is removed when the
job ends, on success, failure or timeout. If its rules do not come up within
`network_ready_timeout` (default 15 s) the call returns 503; there is no
unrestricted fallback. Setup adds about a second per call.

The firewall gives public IPv4 TCP/UDP access without a VPN. Private, host,
link-local, CGNAT, multicast and reserved destinations are blocked before
Docker DNS DNAT. IPv6 is disabled and its firewall policies drop traffic. DNS
uses public resolvers (1.1.1.1 and 9.9.9.9), not Docker's embedded resolver.
Localhost 127.0.0.1 is available for local test servers and is private to the
job. Inbound connections are limited to replies and localhost. The job
containers have no NET_ADMIN/NET_RAW capabilities and cannot change the
firewall. Never publish ports on a firewall container.

Because jobs never share a network namespace, they run concurrently up to
`max_concurrent` (1-4; default 1). Each job may use up to 1 GiB, so size it to
the Colima VM's memory: 2 on this host's 3 GiB VM.

Build the image (it carries `LABEL claub.prune=keep`, because nothing uses it
between jobs and the weekly `docker image prune -a` would otherwise delete it):

```bash
docker build -t claub-sandbox-network docker/sandbox-network/
```

### Validation

Run the real-Docker suite against the live bridge for **each instance**, with
that instance's secret and one of its top-level topic folders (one with a
`.claude/` directory):

```bash
cd bot && CLAUB_SANDBOX_INTEGRATION=1 EXEC_BRIDGE_URL=http://127.0.0.1:9501 \
  EXEC_BRIDGE_SECRET=... CLAUB_SANDBOX_AGENT=main CLAUB_SANDBOX_TOP=topics/<folder> \
  uv run pytest tests/test_sandbox_adversarial.py -v < /dev/null
```

It checks host/LAN blocking through the bridge, public internet, the
read-only `.claude/`, and that the command text cannot change the network.
`EXEC_BRIDGE_URL` and `CLAUB_SANDBOX_TOP` are required (the suite skips
without them).
`CLAUB_SANDBOX_BLOCKED_TARGETS` is the comma list of `host:port` (`[v6]:port`)
that a job must not reach; the probe asserts every one is blocked. Its default
is this Mac under Colima (`host.docker.internal` and Lima's `192.168.5.2` on
9500 and 9501, plus `169.254.169.254:80`). On a Linux host, list that host;
see [Linux host, bridge in a container](#linux-host-bridge-in-a-container).
For the firewall alone, `docker/sandbox-network/probe.py` runs in a job
container attached to a firewall container started by hand
(see `docker/exec-sandbox/README.md`); it takes the same variable.

## Prerequisites

- Build the image first: `docker build -t claub-exec docker/exec-sandbox/`
  (see `docker/exec-sandbox/README.md`).
- macOS: Colima running with `--cpu 4 --memory 4`. Linux: see below.

## Install (macOS, launchd)

1. Copy `config.example.json` host-local (e.g.
   `~/Library/Application Support/claub-exec-bridge/config.json`, mode 600) and
   give it one `instances` entry per Claub instance:
   - `secret`: at least 24 characters, unique per instance, equal to that
     instance's `EXEC_BRIDGE_SECRET` (see "Secret" below). The bridge refuses to
     start on a short or shared secret.
   - `workspace_root`: the HOST path bind-mounted into that instance's bot at
     `/claub/workspace`. **It must live under a path Colima shares into the VM**
     — on this host that is `/Users/you` (`colima ssh -- mount` lists the
     shares). A source outside those shares mounts an *empty* directory rather
     than failing, so the sandbox silently sees nothing.
   - `attachments_root`: the HOST path of that instance's attachments,
     `{data path}/attachments` (the bot sees it at `/claub/attachments`, inside
     its `/claub` mount). Each job gets it read-only at `/claub/attachments`, the same
     paths the bot gives the agent, so it can convert attachments `Read`
     cannot open and copy them into the workspace. The bridge creates the
     root before the job. Same Colima share rule as `workspace_root`.
   - `extra_mounts` (optional): `docker -v` specs replicating any compose
     submount whose host source differs from `{workspace}/...`, with container
     paths under the topic folder (for example
     `/Users/you/repos/shared/data:/claub/workspace/topics/<folder>/shared-data`).
     Without one the sandbox silently sees an empty directory there. Any
     FUTURE compose submount must be added in BOTH places.

   An entry has exactly these keys; any other stops the bridge at start.

2. Copy the plist template to
   `~/Library/LaunchAgents/com.asempruch.exec-bridge.plist`, replace the
   `/ABSOLUTE/PATH/TO/...` placeholders and `YOURNAME`. The plist pins
   `DOCKER_HOST` to the colima socket — required, launchd envs are minimal.

3. Load:
   ```
   mkdir -p ~/Library/Logs/claub-exec-bridge
   launchctl load ~/Library/LaunchAgents/com.asempruch.exec-bridge.plist
   curl -H "X-Exec-Secret: $SECRET" http://127.0.0.1:9501/status   # expect {"running": {}}
   ```

## Linux host, bridge in a container

On a native Docker host (Homelab) the bridge runs as a container beside the
daemon that holds the workspaces, with the Docker socket mounted. No launchd,
systemd unit or sudo is involved.

1. Build the images on that host, from the repo root:
   ```bash
   docker build -t claub-exec docker/exec-sandbox/
   docker build -t claub-sandbox-network docker/sandbox-network/
   docker build -f docker/exec-bridge/Dockerfile -t claub-exec-bridge:latest .
   ```
   `claub-exec-bridge` is `python:3.12-alpine` with the Docker CLI from
   `docker:27-cli` and this directory's `bridge.py` and `helpers.py`; its
   entrypoint is `python3 -u /app/bridge.py --config /config/config.json`.
   If the host prunes unused images regardless of labels (Komodo's
   `auto_prune`), keep `claub-exec` and `claub-sandbox-network` referenced by
   idle containers, or every call fails until they are rebuilt.
2. Write the config (mode 600) as in step 1 above, with these differences:
   - `listen_host` is `"0.0.0.0"`. That is safe only here: the container's
     own network namespace listens, it publishes **no** port, and it sits on
     one private Docker network that the bot containers share, under the
     alias `exec-bridge` (`EXEC_BRIDGE_URL=http://exec-bridge:9501`). Never
     use `0.0.0.0` for the launchd bridge on a Mac, and never add `ports:`.
   - `workspace_root` and `attachments_root` are the instances' host paths.
     There is no VM share rule: the daemon reads host paths directly.
   - `max_concurrent` up to 4, as the host's memory allows (1 GiB per job).
3. Run it, for example as a Compose service:
   ```yaml
   exec-bridge:
     image: claub-exec-bridge:latest
     pull_policy: never
     restart: unless-stopped
     read_only: true
     tmpfs: [/tmp]
     security_opt: [no-new-privileges:true]
     networks:
       claub: { aliases: [exec-bridge] }
     volumes:
       - /var/run/docker.sock:/var/run/docker.sock
       - ./exec-bridge/config.json:/config/config.json:ro
       # each instance's attachments_root, at its host path
       - /srv/claub/alan/instance/attachments:/srv/claub/alan/instance/attachments
   ```
   Only the attachments roots are mounted, at the same paths as on the host:
   the bridge creates `{attachments_root}` before each job. Workspaces
   need no mount; only the daemon reads them. The container runs as root,
   which the socket makes host-root anyway.
4. Startup removes leftover job and firewall containers by their
   `claub.sandbox` label (`job` or `network`), never by name, so other
   containers on the host, the bridge's own included, are left alone.
5. Check it from a container on the same network:
   `curl -H "X-Exec-Secret: $SECRET" http://exec-bridge:9501/status`.
6. Run the adversarial suite from a container on that network with
   `EXEC_BRIDGE_URL=http://exec-bridge:9501` and
   `CLAUB_SANDBOX_BLOCKED_TARGETS` listing the host: its LAN address and
   SSH, its Docker gateways (`172.17.0.1:22`, the bot network's gateway),
   the `exec-bridge` and other services' addresses on the bot network, the
   LAN router and any tunnel or VPN subnets. Jobs run on Docker's default
   `bridge`, and their firewall drops every private, link-local, CGNAT and
   reserved range, so all of these must show as blocked.
7. After a bridge code change, rebuild `claub-exec-bridge` and recreate the
   container when `/status` shows `{"running": {}}` for every instance; a
   restart removes running jobs.

## Adding an instance

Every instance gets the sandbox for all of its agents:

1. Generate a secret (`python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`)
   and add the instance to the bridge config: secret, `workspace_root`,
   `attachments_root` (`{data path}/attachments`) and any `extra_mounts`.
2. Restart the bridge: `launchctl kickstart -k gui/$(id -u)/com.asempruch.exec-bridge`.
3. In the instance's deploy directory, `export EXEC_BRIDGE_SECRET=...` and
   `export EXEC_BRIDGE_URL=...` (where its container reaches the bridge; see
   "Network binding") in `.envrc`, and pass both in its compose
   `environment`. There is no default address.
4. In its `claub.yaml`, then grant `sandbox` to its top-level topics:
   ```yaml
   tools:
     mcp:
       allow:
         sandbox: ["*"]
   mcp_servers:
     sandbox:
       transport: stdio
       command: uv
       args: [--directory, /app/mcps/sandbox, run, server.py]
       env:
         CLAUB_AGENT_NAME: ${CLAUB_AGENT_NAME}
         EXEC_BRIDGE_SECRET: ${EXEC_BRIDGE_SECRET}
         EXEC_BRIDGE_URL: ${EXEC_BRIDGE_URL}
   ```
   The MCP refuses to start without `EXEC_BRIDGE_URL`.
5. Recreate the instance's container (`docker compose up -d`) so it gets the
   new environment, then run the validation suite above with its secret.

Adding an agent or a topic to an existing instance needs no bridge change.

## Secret

The MCP sends `X-Exec-Secret`; the bridge compares it, in constant time, with
every instance's `secret` and serves the instance it matches. Each instance's
value must be threaded end to end: host `.envrc` (`export
EXEC_BRIDGE_SECRET=...`) → `docker-compose.yml` `environment` → the bot
container → the sandbox MCP's `env` block in `claub.yaml`. The
secret is NEVER forwarded into the sandbox container (Docker gives a container
only the image ENV plus explicit `-e` flags). The firewall also blocks sandbox
connections to the bridge, including by its raw host IP.

## Network binding

On a Mac, `listen_host` is `127.0.0.1` (loopback). Containers on the same Mac reach host
loopback through Colima's host gateway: the compose override names it
`exec-bridge` (`extra_hosts: ["exec-bridge:host-gateway"]`, see
`docker-compose.override.example.yml`), and `EXEC_BRIDGE_URL` is
`http://exec-bridge:9501`. Do NOT set `0.0.0.0` there. (In a container on a
Linux host it is `0.0.0.0` with no published port; see above.)

## Housekeeping

`topics/<folder>/.venv` and `topics/<folder>/.uv-cache` accumulate per
top-level topic. Prune manually or let the bot's startup sweep cover them.

## Ops

The sandbox MCP requires MCP SDK 1.x (`mcp[cli]>=1.2,<2`): its server
imports `mcp.server.fastmcp.FastMCP`, which MCP 2 removed. An unbounded
SDK upgrade prevents the server from starting and hides its tools even when
agent permissions and the exec bridge are healthy. Keep this bound until the
server is migrated; rebuild the bot image after changing its dependency file.

- Logs: `~/Library/Logs/claub-exec-bridge/stderr.log`
- Status: `curl -H "X-Exec-Secret: $SECRET" http://127.0.0.1:9501/status`
  (that instance's running jobs; 401 without a valid secret)
- Restart: `launchctl kickstart -k gui/$(id -u)/com.asempruch.exec-bridge`
