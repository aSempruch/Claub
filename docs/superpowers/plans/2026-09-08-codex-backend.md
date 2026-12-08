# Codex backend implementation plan

Goal: Select Claude Code or Codex using agents.yaml and a server restart, with Codex restricted to ChatGPT subscription authentication.

Architecture: A persistent Codex app-server adapter implements the existing process contract. Keep Claude as the default; namespace Codex session/model state separately. Translate the instance MCP configuration and enforce its allowlist. Disable native shell execution; preserve scoped filesystem work and configured MCP execution. No active instance workspace may be modified during development or testing.

## Deliverables

- [x] Backend configuration and routing: validate backend, select process, separate persisted sessions/models, use selected backend for heartbeat triage and debug runs; regression tests.
- [x] Codex process: JSON-RPC initialization, ChatGPT auth gate, thread start/resume, serialized turns, final text, context usage, compaction, bounded timeouts, stop/cancellation, hooks; protocol and live tests.
- [x] Codex configuration: explicit provider/auth, isolated runtime config, MCP transport/environment translation and tool permissions, instruction/skill loading; security regression and empirical tests.
- [x] Deployment: pinned CLI, persistent auth volume, login and switching documentation, isolated container smoke tests.
- [x] Full regression suite, independent code review, adversarial and live integration tests; commit reviewable branch and record evidence and limitations.

## Test approach

Baseline: `cd bot && uv run --extra dev pytest tests/ -q --ignore=tests/test_integration.py` (477 passed, 16 skipped).
Write failing tests before each deliverable. Use deterministic fake app-server subprocesses to test protocol races/errors and real authenticated Codex in temporary workspaces to verify auth, memory, resume, compaction, tools, and cancellations. Use an isolated Docker instance without the production bind mounts or Discord connection. Never send external messages while testing. Never read or log credential values.

Verification: 640 default tests passed; 8 explicit live-backend tests passed; isolated Docker build and live smoke passed; new Codex modules passed Pyright. Active agent workspaces were not modified.
