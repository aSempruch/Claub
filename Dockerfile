# The web app (web/, a Preact + Vite PWA): built here, and only its dist/ reaches the image below.
# The Node image is pinned exactly; bump it deliberately. `npm run build` typechecks first, and the
# app imports the generated protocol types from ../protocol/v2/generated.
FROM node:22.23.5-bookworm-slim AS web
WORKDIR /src/web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY protocol/v2/generated/protocol.ts /src/protocol/v2/generated/protocol.ts
COPY web/ ./
RUN npm run build

# The optional personal submodule (personal/, the private claub-personal repo): its MCP servers join the
# repo's in /app/mcps/ below. A checkout without the submodule has an empty personal/, and this stage then
# leaves an empty mcps/, so the image has only the repo's own servers.
FROM python:3.12-slim AS personal
COPY personal/ /src/
RUN mkdir -p /src/mcps

FROM python:3.12-slim

# Install Node.js (for the Claude CLI and npm MCP servers) and uv. poppler-utils: Claude Code's Read
# renders PDF pages with pdftoppm, and needs pages for any PDF over 10 pages. openssh-client and socat: remote
# topics' ssh (remote/ssh_config may reach its host through a socket with a socat ProxyCommand).
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl ca-certificates git libopus0 poppler-utils openssh-client socat \
    texlive-latex-base texlive-latex-recommended texlive-fonts-recommended && \
    curl -fsSL https://deb.nodesource.com/setup_22.x | bash - && \
    apt-get install -y --no-install-recommends nodejs && \
    curl -LsSf https://astral.sh/uv/install.sh | sh && \
    apt-get clean && rm -rf /var/lib/apt/lists/*

ENV PATH="/root/.local/bin:$PATH"

# Install Claude CLI (pinned — bump deliberately, not via floating "latest")
RUN npm install -g @anthropic-ai/claude-code@2.1.283

# Notion MCP server (pinned) — used by agents via per-agent .mcp.json
RUN npm install -g @notionhq/notion-mcp-server@2.4.1

# Install Python deps (deps layer cached separately from source)
WORKDIR /app/bot
COPY bot/pyproject.toml bot/uv.lock ./
COPY bot/src/ ./src/
RUN uv sync --no-dev --frozen
# Every later `uv run` / `uv sync` here (the entrypoint, `docker exec ... uv run`) leaves out bot's dev group
# (pytest), which uv would otherwise install by default.
ENV UV_NO_DEV=1

# Container layout
ENV CLAUB_HOME=/claub
RUN mkdir -p /claub/config /claub/data /claub/workspaces /claub/mcps

# Bake repo MCP servers into image, then the personal submodule's (same /app/mcps/<name> layout)
COPY mcps/ /app/mcps/
COPY --from=personal /src/mcps/ /app/mcps/
# Their dependencies too, from each server's lock: installed at every start instead, they took ~2 minutes
# (PyPI downloads), past the healthcheck's grace, and deploys were rolled back (2026-12-06).
RUN for dir in /app/mcps/*/; do \
        if [ -f "$dir/pyproject.toml" ]; then uv sync --frozen --directory "$dir" || exit 1; fi; \
    done

# Tool guards for claub.yaml hooks.pre_tool_use (see hooks/*.py)
COPY hooks/ /app/hooks/
# Topic pictures, served to the app by GET /app/v2/topics/{id}/avatar.
COPY assets/avatars/ /app/assets/avatars/
# The web app's built files; an instance serves them at / when its claub.yaml sets `app.web: /app/web`.
COPY --from=web /src/web/dist/ /app/web/

# Lock down git: neutralize hooks and block network protocols so agents can use
# git for local versioning without code-execution or network escape hatches.
# A repository's own .git/config overrides this file, so the git MCP adds its
# own -c overrides and refuses repositories whose config names a program
# (mcps/git/helpers.py).
RUN printf '%s\n' \
    '[core]' \
    '    hooksPath = /dev/null' \
    '[protocol]' \
    '    allow = never' \
    '[safe]' \
    '    directory = *' \
    '[user]' \
    '    name = Claub Agent' \
    '    email = agent@claub.local' \
    > /etc/gitconfig

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENTRYPOINT ["/entrypoint.sh"]
