# Claub project context

This repository owns Claub's implementation, behavior, configuration schema, and development workflow. Use the nearest source document rather than copying that detail into a separate deployment index.

| Need | Source |
| --- | --- |
| Architecture, code map, development and merge workflow | [AGENTS.md](../AGENTS.md) |
| First-time setup and public overview | [README.md](../README.md) |
| Configuration schema and examples | [example-claub/README.md](../example-claub/README.md) |
| Voice architecture and input behavior | [Voice channels](voice.md) |
| Claub app wire protocol (the contract with the web and Android apps) | [Protocol v2](../protocol/v2/README.md) |
| Subsystem procedures | [Project skills](../.claude/skills/) |
| Historical feature decisions and plans | [Design specs](superpowers/specs/) |

Archived plans and specs are historical design records. Their example paths and service labels may differ from the current installation; use the current code and project instructions for live operations.

Live instance settings, credentials, workspaces, and sessions stay outside this repository. The private instance location is identified by the local developer instructions when available; its live `config/claub.yaml` owns current models, channels, and permissions.

A private cross-project inventory can map the source repository, deployment roots, cross-system dependencies, and major operational constraints. Routine Claub changes belong in this repository's code and relevant docs. Update that vault only when one of those cross-project facts materially changes.
