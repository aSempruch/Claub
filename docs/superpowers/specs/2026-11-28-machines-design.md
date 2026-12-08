# Machines: playground containers as their own kind, apart from agents

Date: 2026-11-28, revised 2026-11-29 after a review against `main` at `0c9f6fc` (section 9). Status: built on branch `machines` 2026-11-29 (not deployed); section 10 lists where the build differs. References are to `main` at `ba716e7`, relative to
`bot/src/claude_assistant/` unless a path says otherwise. **Decided** means agreed with Alan, **Proposal** means the
author's suggestion, and **Builder's call** means a minor point settled here that the builder may revisit.

## 1. Intent

Alan's instance has two kinds of work. **Agents** are the usual Claub: topics whose `claude` runs in the bot's
container on generated config, with grants, a sandbox and the browser bridge. The **playground** is a full Linux
machine (the `playground` LXD container on Homelab) where Claude Code runs as root on its own config, with SSH to
Homelab, Komodo, Cloudflare, adb to his phone and more.

Today the playground is just a topic with `system: true` (protocol 2.8, AGENTS.md "System mode"), and its subtree sets
`remote: playground` (AGENTS.md "Remote topics"). Its folders sit in `workspace/topics/` beside every agent's. That has a
concrete security hole (found 2026-11-28): every agent's working directory is the whole workspace, so Claude Code's
own Write/Edit and the exec sandbox (which mounts the whole workspace writable) can change the playground's `TOPIC.md`
and notes. Those load as instructions into the next root session on the playground. A web-reading agent that is
prompt-injected could plant instructions there.

**Decided:** a playground container is a first-class **machine**, not a topic setting.

- A machine is one record per container (name, SSH host), with its own topic tree, shown as its own tab ("Agents |
  Machines"). There is one machine today, `playground`; adding another later is adding a record.
- Its folders live **outside** `/claub/workspace`. Agents can **read** them (context is useful) but not write them.
  Machines can **read** agent workspaces but not write them. Read-only both ways, enforced by mounts, not only rules.
- The memory archive stays shared: `memory` search, read and recent keep covering machine conversations from agents
  and the reverse.
- The name is **Machines** (Decided 2026-11-28). Not "sandbox" (the exec sandboxes are the opposite: locked down;
  the word is in `mcp__sandbox__*`, the `claub-sandbox` skill and every prompt) and not "environment" (environment
  variables, `pass_env`, virtualenvs).

## 2. Goals, non-goals

- **Goals:** no agent process, sandbox job or `[FILE:]` marker can write a machine's folders; no machine session can
  write `/claub/workspace`; both can read the other; the system/remote settings and `SystemRule` are gone, replaced by
  one simpler concept; the apps show machines from the record, not from `resolved.system`.
- **Non-goals:** a second machine now; machines that are not Linux over SSH; hiding the archive; changing how a remote
  `claude` is started (`claude_process.remote_command`, `setpriv`, the reverse port, `REMOTE_PORTS` all stay);
  per-machine attachments or `/claub/run` permissions (both stay as they are).

## 3. The model

### 3.1 The record (Proposal)

Machines are infrastructure, which Claub keeps in config, so they are declared in `claub.yaml` only (**Decided** 2026-11-29: the apps cannot create or edit machines, for now):

```yaml
machines:
  playground:
    host: playground        # an alias in CLAUB_HOME/remote/ssh_config
    title: Playground       # its top-level topic's title when Claub creates it
```

The topic tree stays in the store. A top-level topic gets a `machine` column (schema 14; 13 is `schedules.resumes`): the machine's name, `NULL`
for agents. At most one top-level topic per machine (unique index). Every topic below it belongs to that machine; there
is no setting to inherit and nothing to keep consistent. `Topics.machine_of(topic_id)` walks to the top level.

- At start Claub makes the top-level topic of each configured machine that has none (as `create_agent` does today,
  label from the name). A topic whose machine is no longer configured keeps its tree, and each turn there fails with a
  notice naming the missing machine (Builder's call: as a missing `start_dir` does today).
- Moving a topic between a machine's tree and anywhere else is refused (`MachineRule`, a `TopicError`; v2 answers 400).
  A move inside one machine's tree is fine.
- A machine's top-level topic cannot be moved below another topic.

### 3.2 What goes away

- Settings keys `system` and `remote` (`store/topics.py` `SETTING_KEYS`, `check_setting`, `ResolvedSettings`),
  `SystemRule`, `_in_system_mode`, `_remote_at_or_below`, the system checks in `move`, and the write ordering in
  `app_v2.py` (~437-498) that exists only for them.
- `AgentRuntime` reads the host from the topic's machine (`config.machines[name].host`) where it reads
  `settings.remote` today (`agent_runtime.py` 406, 508, 754; `app_v2.py` 1217). The fingerprint keeps restarting a
  process whose host changed.
- The router (`AppV2._candidates`, `app_v2.py` 1247) skips topics with a machine, as it skips system topics today.

One path, no compatibility layer (AGENTS.md): the old keys are removed by the migration, not kept as aliases.

## 4. Folders and access

### 4.1 Layout

A machine's topic folders move from `workspace/topics/<folder>` to `machines/<name>/topics/<folder>` in the instance
home (`CLAUB_HOME`, `/claub` in the bot's container, `alan/instance/` on Homelab). The folder names don't change.
`Layout.topic_path` (`layout.py` 68) and `ChainTopic.dir` (`instructions.py` 54) take the topic's root, not always
`workspace / "topics"`. Everything that globs `workspace/topics` learns the second root: `instance_repo.py` 49,
`pages.py` 338 (pages published from a machine folder), the archive's notes index, `Layout.ensure` (110).

### 4.2 Who sees what

The bot's container has `/claub` read-write as today, so the bot itself (the app editing a `TOPIC.md`, creating
folders, publishing pages) writes both trees.

| Who | `/claub/workspace` | `/claub/machines/<own>` | `/claub/machines/<other>` |
|---|---|---|---|
| Agent process (generated config) | rw (cwd) | n/a | read |
| Agent's sandbox job | rw | n/a | read (ro mount) |
| Machine session on its container | read (ro mount) | rw | read (ro mount) |

- **Agent processes:** the machines root is outside their cwd, so Claude Code already refuses writes. Claub adds
  `Read(//claub/machines/**)` to the generated allow rules (`claude_process._managed_settings`, where the read roots go)
  and, as a second guard, `Write`/`Edit` deny rules for the same path. The `[FILE:]` marker path check refuses it too.
- **Sandbox jobs:** the exec bridge mounts the instance's machines root read-only at the same path
  (`scripts/exec-bridge/bridge.py`, a `machines_root` beside `workspace_root` in each instance's bridge config).
- **Machine sessions:** they run on the container's own config (root, auto mode), so no permission rule can be
  trusted; the mounts enforce it. On the LXD container: `claub-workspace` becomes `readonly=true`, and a new disk device
  `claub-machines` mounts `alan/instance/machines/playground` read-write at `/claub/machines/playground`. Other machines'
  folders (none yet) would be read-only mounts of their own. `alan` is in the `lxd` group on Homelab, so the deploying
  session can do this (`lxc config device add|set playground …`).
- The prompt line that says "you can read and edit the folders of this conversation's topics" stays true in both halves;
  the machine's prompt adds that `/claub/workspace` is read-only there.

### 4.3 What a machine session writes to (review findings 4, 5, 6)

- `Layout.folder_path` (`layout.py` 61-68; the spec's `topic_path`) is the one place a topic's folder is computed;
  `env()`, `archive.py` 311/322, `topic_files.py` 36, `app_v2.py` 467/617, the heartbeat (`claub_core.py` 374) and
  voice debriefs (`claub_core.py` 1287) all follow from it.
- `[FILE:]` and page roots (`layout.py` 97-99, `app_connector.py` 187) add the machine's root for a machine's label.
- Scratch: a machine gets `machines/<name>/tmp` (pruned like `workspace/tmp`), since `workspace/tmp` is read-only there.
- A machine session's default cwd is its topic's folder under `machines/`, not the workspace (`agent_runtime.py` 423).
- Workspace-policy denies (`files.deny`) are rooted at `machines/*/topics/*` too (`claude_process.py` 720, `pages.py`
  338-341), so the new Read rule exposes nothing the policy hides elsewhere.
- Prompt text "under topics/ there" (`claude_process.py` 171-176) and `topics.py` 95's `folder topics/…` print the real root.
- The bridge's symlink and protected-folder checks (`scripts/exec-bridge/bridge.py` 155-182) apply to `machines_root`.
- `mcps/sandbox/server.py` 67 refuses a `CLAUB_TOP_DIR` outside the workspace; harmless, as machine topics never get the
  sandbox, but it stays that way on purpose.

## 5. Protocol and apps (2.15)

- `Topic.machine` (the name, or absent) on every topic of a machine's tree, replacing `resolved.system`. `GET /machines`
  is not needed while machines are config (Builder's call: add it if the apps need titles before any topic loads).
- Web and Android: the tab is "Machines" and its tree is the topics with a `machine`; "Agents" shows the rest, as the
  system tab does today. Create-topic inside the Machines tab creates under that machine; the "System mode" switch
  and the `remote` field in topic settings are removed.
- The server answers 400 `bad_setting` if an old app sends `system` or `remote`.

## 6. Migration and rollout

Schema 14 (in `store/schema.py` `MIGRATIONS`, pure SQL: `json_remove` and `INSERT … SELECT` into `topic_log`): add `topics.machine`; set it to `'playground'` on the top-level topic
with `settings.system = true` (Builder's call: the migration may take the name from that topic's agent label instead);
remove `system` and `remote` from every topic's settings, logging each in `topic_log` as `actor` `migration`.

Before migrating Alan's store, list the system tree's topics that do **not** set `remote` (`topics … list`): after the
migration the whole tree runs on the machine, which changes those topics (review 7).

At start, after migrating, Claub moves each machine topic's folder still under `workspace/topics/` to
`machines/<name>/topics/` (one `rename` on the same filesystem; idempotent; logged), and
clears `sessions.cwd` under a moved folder so the next turn starts fresh with a recap instead of failing the remote `cd`
(review 3; the deploying session's own cwd may be in one). The deploy waits for no running
turn on the instance, so no session has a folder vanish under it.

Order on Homelab, by the session that deploys (all four instances get the code; only Alan's has a machine):

Config keys come **after** the code that accepts them: `claub.yaml` and the bridge config reject unknown fields
(`claub_config.py` 38-53, `scripts/exec-bridge/helpers.py` 14, 75), so a key added early breaks any restart or rollback,
and the bridge serves all four instances (review 1).

1. Merge and push code that accepts `machines` and `machines_root` (both optional).
2. Rebuild and redeploy the exec bridge (`claub-link`, `scripts/exec-bridge/README.md` 34, 230), then add
   `machines_root` to Alan's entry and restart it (review 2).
3. `sudo mkdir` `alan/instance/machines/playground` (`instance/` is root-owned); `lxc config device add playground
   claub-machines disk source=…/alan/instance/machines/playground path=/claub/machines/playground shift=true`.
4. Add `machines: {playground: {host: playground, title: Playground}}` to `alan/instance/config/claub.yaml`, then
   self-deploy. On `RESULT: ok`, check the folders moved and `topics … list` shows the machine.
5. `lxc config device set playground claub-workspace readonly=true`. From the playground: writing
   `/claub/workspace/x` fails, writing a machine folder works. From an agent's sandbox: writing a machine folder fails,
   reading works.
6. Publish the Android app.
7. Update absolute paths outside the repo: `/root/.claude/CLAUDE.md` on the playground (its "Where knowledge goes" and
   "This machine" mention `/claub/workspace`), the `claub-dev` skill, the vault's Claub note, and notes in the moved
   topics that name `/claub/workspace/topics/…` (search and fix; pinned links to pages keep their URLs).

Between steps 4 and 5 the playground can still write the workspace; that window is minutes.

## 7. Tests

- `test_system_topic.py` and the setting cases of `test_remote_topics.py` become `test_machines.py`: config makes the
  top-level topic; moves in and out are refused; a machine topic runs remote with the machine's host; the router skips
  it; protocol `Topic.machine`.
- Migration: a store at schema 13 with a system topic and `remote` children comes out with `machine` set, no `system`
  or `remote` keys, and the folders moved.
- Generated settings: an agent's settings allow Read and deny Write/Edit under the machines root.
- Exec bridge: a job's mounts include the machines root read-only.
- Web e2e and Android fake tests for the Machines tab.

## 8. Risks

- **Absolute paths in notes and skills** break when folders move (step 7). The header and prompt give each session its
  folder, so a session can find it; stale paths in prose are fixed by hand once.
- **Sessions with `sessions.cwd` in a moved folder** fail `--resume` once and continue fresh with a recap, as a moved
  topic does today. Playground sessions mostly start in `/root/play`, so few are affected.
- **The instance repo** (`/claub/.git`) commits topic folders; `machines/` is added to what it tracks (Builder's call:
  same rules as `workspace/topics/`).

## 9. Review (2026-11-29)

One Fable review against `main` at `0c9f6fc` found: the schema number (14), config keys before the code that accepts
them, the bridge restart after its test, the deploying session's moved cwd, the machine session's write targets
(`[FILE:]`, pages, tmp, cwd), `files.deny` not rooted at machine folders, helpers missed in 4.1, and topics in the
system tree without `remote`. All are folded in above. Confirmed fine: the `Read(/…/**)` rule syntax, `--add-dir` paths
on both sides, and that host-config agents are outside this protection (they have `/claub` read-write in the bot).

## 10. As built (2026-11-29)

- **Exec bridge:** no code change. Its instance entries already take `extra_mounts` (docker `-v` specs), so Alan's
  entry gets `/mnt/vol2/docker/claub/alan/instance/machines:/claub/machines:ro`, then the bridge restarts. Rollout step 2
  is that config change; nothing is rebuilt.
- **No machine `tmp/`:** a machine has its own disk (`/tmp`, `/root/play`); `workspace/tmp` stays the agents'.
- **The apps** keep their internal "system" mode names; only where the tab's topic comes from changed
  (`Topic.machine`). The tab still shows the machine's title ("Playground").
- **The admin command** cannot set a machine either: `claub.yaml` is the only place.
