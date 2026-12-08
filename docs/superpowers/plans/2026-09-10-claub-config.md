# Claub Config Implementation Plan

> Use superpowers:subagent-driven-development for independent implementation and review.

**Goal:** Users configure Claub concepts and adapters receive generated backend configuration.
**Architecture:** A strict versioned compiler produces private temporary runtime artifacts; startup and debug share resolution; legacy instances retain current behavior.
**Tech Stack:** Python, PyYAML, pytest, Docker, Codex app-server.
**Spec:** docs/superpowers/specs/2026-09-10-claub-config-design.md

## Global Constraints

- Never modify production config or workspaces or mount them in tests.
- Keep legacy mode working; invalid new config never silently falls back.
- New configuration has no native permission strings or backend settings files.
- Global denies prevail over agent allows. Native shell/delegation stays disabled.

## Task 1: Strict compiler

Create `bot/src/claude_assistant/claub_config.py` and `bot/tests/test_claub_config.py`.
Expose `compile_config(source_dir: Path, output_dir: Path) -> Path`, returning
generated agents.yaml. Validate versioned fields from spec and use load_config
for legacy runtime invariants. Emit settings.json, mcp.json, CLAUDE.md,
agents/*.md, optional agents/*.mcp.json, copied skills, and .claub-generated marker.
First write failing tests exercising deny precedence, field errors, path
containment, no source modifications, and successful runtime loading. Then implement
and run `bot/.venv/bin/python -m pytest bot/tests/test_claub_config.py -q`.

## Task 2: Runtime integration

Modify main path resolution to compile new-mode config into private temporary
storage and preserve real data/workspace paths. Both normal and debug process
builders pass generated config to Claude and Codex. Claude uses explicit settings,
setting sources disabled, explicit built-in tools, strict MCP, and global/skill
instructions from generated configuration. Codex retains policy translation.
Support workspace INSTRUCTIONS.md. Tests must prove native configuration is not
required, malformed new configs stop startup, legacy paths remain unchanged,
and no generated file goes into an agent workspace.

## Task 3: Example, live test, review

Add a self-contained neutral example and usage documentation. Extend the isolated
Docker smoke runner to build its test agent from a synthetic claub.yaml via the
shared builder. Assert subscription MCP call, write/read, denied paths, compaction,
and resume. Run full default suite and live Sol Docker check. Review all changes,
fix findings, commit the experiment on feature/claub-config, keep production on
the validated Sol image, and report configuration example and test results.
