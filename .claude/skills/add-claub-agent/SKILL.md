---
name: add-claub-agent
description: Use when adding a new agent to a Claub instance, editing an existing agent's prompt or behavior, deciding where a piece of behavior belongs (instance INSTRUCTIONS.md vs a topic's TOPIC.md vs the agent's memory), or changing agent memory guidelines
---

# Configuring Claub Agents

An agent is a top-level topic in the instance's database (AGENTS.md, "Topics"). It has no entry in `claub.yaml`. Its folder is `/claub/workspace/topics/<label>-<id6>/`, where `<label>` is the name its processes answer to (made from its title); child topics below it get folders of their own beside it.

## Where Behavior Belongs

Getting this split wrong produces either rigid agents that can't adapt, or unstable agents that lose their identity.

**Instance** (`/claub/config/INSTRUCTIONS.md`): rules for **all** agents — safety, Discord behavior, workspace usage, memory protocol.

**Agent identity** (the top-level topic's `TOPIC.md`): the agent's **stable core** — personality, communication style, role, capabilities, memory structure. This is *who the agent is*; it should rarely change. Does **NOT** include:
- Targets, criteria, or parameters the user might adjust → the agent's notes (`memory/`)
- Scheduled task instructions → the schedule's `prompt`
- A focus area the user works on separately → a child topic, with its own `TOPIC.md`

**Fluid details** (the agent's `memory/` notes): current targets, search criteria, topic lists, thresholds. The agent **self-modifies** these when the user shifts focus ("stop covering crypto", "raise my comp target to $180k"). The `TOPIC.md` must say where they live so the agent keeps them there.

> **Rule of thumb:** if you'd change it by editing the agent's personality, it's `TOPIC.md`. If you'd change it by telling the agent "from now on focus on X instead of Y", it's memory.

**Prompt size.** Claub assembles the prompt itself (AGENTS.md, Key Design Decisions): the instance file (cut at 16 KB), a skills index (name, description, path, so give every `SKILL.md` a `description` in its frontmatter), then each topic of the chain with its `TOPIC.md` (cut at 4 KB) and its `memory/index.md` (cut at 4 KB), all the topics sharing 16 KB. A `CLAUDE.md`, `AGENTS.md` or `INSTRUCTIONS.md` in a topic folder is not loaded. The start log line `Prompt of <agent> (…)` shows each part's size.

## Adding an Agent

Inside the instance's running container (`docker exec claub-<instance>-claub-1 /app/bot/.venv/bin/python -m claude_assistant.topics /claub/data …`), or from the app:

1. `create root "<Title>"` — the title is the name replies carry; the output shows the label and folder.
2. `link <label> discord <channel id>` — its Discord channel.
3. `grant <label> <server> '*'` for each `mcp_servers` connection it needs (`sandbox`, `playwright`, …): a new agent copies the Inbox grants at creation (empty by default). Check `show <label>` first. Use `grant root <server> '*'` only to change the defaults for future agents. The built-in servers (`schedules`, `memory`, `voice`, `topics`, `reach`) need no grant. A server's secrets go in its `env` block in `claub.yaml` (`${VAR}`), since the process environment is an allowlist.
4. `set <label> model=… effort=… avatar=… 'heartbeat={"enabled": true}' 'skills=["…"]'` as needed (`show <label>` lists its own and resolved settings).
5. `instructions <label> <file>` — its `TOPIC.md`, **stable identity only**, plain Markdown, at most 4 KB.
6. Browser: every agent has one through the shared base's `playwright` server once granted; nothing to add to the bridge config. Run `scripts/playwright-bridge/apply-zoom-prefs.py <instance>/<label>` on the host before its first browser call — see the `claub-playwright` skill.
7. Sandbox: granting `sandbox` is enough; the exec bridge needs no change (`scripts/exec-bridge/README.md`).

The bot answers in the new channel at once. The agent's heartbeat starts at the bot's next start (`deploy.sh --no-build <instance>` on Homelab).

## Agent Memory

Agents are long-running assistants that may operate for months, not dev tools. Memory has two parts: curated notes in each topic folder's `memory/`, which the agent writes, and the conversation record in the store (`/claub/data/claub.sqlite3`), which the agent searches with the `memory` MCP (AGENTS.md, "Conversation Memory"). Search covers every topic of the instance, the calling conversation's first; nothing to configure per agent.

Memory rules follow the same split: **instance** rules enforce mechanical discipline; the agent's `TOPIC.md` defines *what* to remember and *how long* to keep it. Preserve that split when editing.

**Design principles to enforce:**
- **Mandatory startup read** — every agent reads `memory/index.md` before any work, every session. No conditional checks.
- **Write-time pruning** — every memory write includes an index review: remove outdated entries, merge overlapping ones. This is the primary defense against bloat.
- **Compaction awareness** — context compaction silently drops history. Important things get written promptly, never deferred to end-of-session.
- **Current state wins** — when memory conflicts with observed reality, trust reality and update the memory. Stale entries compound errors.
- **Bounded growth** — index stays under ~50 entries (it is cut at 4 KB in the prompt). Agent-specific rules define retention (e.g. journalist keeps 7 days of briefs). Memory without a pruning policy degrades performance over time.
- **Notes summarize, the archive remembers** — notes hold what the agent needs at a glance; verbatim history stays in the archive, so retention rules can prune notes without losing what was said. Heartbeat tidy-ups ask the agent to follow its own memory rules, so state them in its `TOPIC.md`.

## Common Mistakes

| Mistake | Why it hurts |
|---|---|
| Putting adjustable targets in `TOPIC.md` | User can't shift focus without you editing the agent's identity |
| Putting personality in the agent's notes | Agent can self-modify its own identity and drift |
| Putting task instructions in `TOPIC.md` | Belongs in the schedule `prompt`; bloats every session |
| Adding an MCP without `tools.mcp.allow` in `claub.yaml` | Tools silently unavailable — allow list is the hard ceiling |
| Adding an MCP without a `grant` | A topic has only the servers it is granted; the new server reaches no process |
| Adding an `agents:` section to `claub.yaml` | Startup fails (`config.agents: unknown field`) |
| Rebuilding the image for a prompt change | `TOPIC.md` is read at each process start; `INSTRUCTIONS.md` needs only `deploy.sh --no-build <instance>` |
