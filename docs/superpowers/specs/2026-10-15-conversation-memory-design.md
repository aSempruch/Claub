# Conversation memory: a searchable archive and heartbeat tidy-ups

Date: 2026-10-15. Status: built.

## Problem

An agent remembered only what it chose to write into `memory/` during a turn.
Whatever it forgot to write was gone for practical purposes, although Claude
Code's transcripts still held it. In a controlled LongMemEval study (MemDelta,
2026), agent-written memory alone scored 42%, below plain retrieval over the
conversation (47%).

## What the research said

- Retrieval over the verbatim history is a strong baseline that specialized
  memory products barely beat; the embedding model alone moves results by
  about 6 points (MemDelta). Letta's agent with grep/open over the raw
  conversation beat Mem0's graph variant on LoCoMo (74.0% vs 68.5%).
- Store turns verbatim; summaries or extracted facts in their place lose
  information (LongMemEval paper). Facts help as extra index keys.
- The best scores add background consolidation: Mastra's observer and
  reflector (84.2% vs 80.1% for its RAG, gpt-4o), Hindsight's reflect, and
  Claude Code's reported Auto Dream.
- Hermes (FTS5 `session_search` over every session, tool output excluded by
  default, cron demoted, current session skipped) and OpenClaw (Markdown notes
  as source of truth, a SQLite index over notes and transcripts) converge on
  notes plus a searchable archive. Knowledge graphs (Zep, 71.2%) mostly buy
  handling of changing facts, which dated notes and tidy-ups cover here.

## Design

Three layers:

1. **Notes**, unchanged: `memory/index.md` read at startup, agent-curated files.
2. **Archive**: Claub records every turn as it runs into
   `/claub/data/archive/{agent}.sqlite3`: what was said (without Claub's prompt
   framing) and what the agent wrote, never tool calls or output. Claub, not
   Claude's transcript files, is the source: it knows each turn's thread, kind
   and clean text, it works for Codex too, and it survives a reset Claude home.
   One file per agent makes cross-agent reads impossible by construction.
3. **Tidy-ups**: a heartbeat check, so they share the heartbeat's random
   beats, skips and quiet hours (no static schedule, no nightly run). Due after
   2,000+ characters of talk with people since the last one, 12+ hours apart,
   and 45 minutes of quiet. The agent gets a hidden turn listing its
   conversations since the last tidy-up and updates its notes under its own
   memory rules.

The `memory` MCP mirrors Hermes's shapes: `search` (notes and conversations,
best conversation with its neighbours, the rest as snippets), `read` (around a
message, or head and tail), `recent`. Keyword search with Porter stemming,
every word first and any word as a fallback; the agent reformulates rather
than relying on embeddings. Embeddings, extracted-fact keys and time-aware
query expansion are later options if recall falls short.

## Not done

- No knowledge graph or external memory service.
- No cross-agent search; agent groups could get it later.
- History before the archive was imported once from Claude's transcripts
  (`archive_import.py`, deleted after it ran on all three instances).
