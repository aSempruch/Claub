# sleight-mcp (sleight, pinned)

No code lives here. This uv project installs `sleight-mcp`, the browser server the
Playwright bridge spawns, from **sleight** (private repo
[`aSempruch/sleight`](https://github.com/aSempruch/sleight)) at the tag in
`pyproject.toml`; `uv.lock` pins everything else.

```bash
uv sync --frozen --no-dev        # .venv/bin/sleight-mcp, the path sleight_mcp_command names
uv run patchright install chromium   # only for the bundled Chromium; the bridge uses installed Chrome
```

Taking a new release, and why Claub's own settings (`blocked_hostnames`) live in
the bridge's config rather than in sleight: [`../README.md`](../README.md#claubs-use-of-sleight).
Server docs, design and roadmap: sleight's `README.md` and `docs/`.
