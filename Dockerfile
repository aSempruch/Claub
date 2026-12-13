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

# Install Antigravity CLI (agy, pinned with SHA-512 — bump deliberately from the release manifest)
ARG AGY_VERSION=1.5.27-6126849739325440
ARG AGY_SHA512_AMD64=10e4b681c388e020d56f25e07c1838d5dee2a23a57b2cd36bc354c02a58d212b6cbc3b0b7e713c8acd697ac1e74317abbd60aeebb6351ae21c3a158c7ecef8be
ARG AGY_SHA512_ARM64=a3fd0c0844122e9c49471dca97064a34767291243466465be87ade0a258c2f3f36b206b3d0b3c4d281464a8541f56f8675c179952bb258b75d018b95e4d2bf23
RUN arch="$(dpkg --print-architecture)" && \
    case "$arch" in \
        amd64) subdir="linux-x64"; tarball="cli_linux_x64.tar.gz"; sha="$AGY_SHA512_AMD64" ;; \
        arm64) subdir="linux-arm"; tarball="cli_linux_arm64.tar.gz"; sha="$AGY_SHA512_ARM64" ;; \
        *) echo "Unsupported architecture for agy: $arch" >&2; exit 1 ;; \
    esac && \
    curl -fsSL "https://storage.googleapis.com/antigravity-public/antigravity-cli/${AGY_VERSION}/${subdir}/${tarball}" -o /tmp/agy.tar.gz && \
    echo "${sha}  /tmp/agy.tar.gz" | sha512sum -c - && \
    tar -xzf /tmp/agy.tar.gz -C /tmp antigravity && \
    install -m 0755 /tmp/antigravity /usr/local/bin/agy && \
    rm -f /tmp/agy.tar.gz /tmp/antigravity

# Codex's ACP adapter (pinned; it bundles a matching Codex CLI). Lists Codex models for the pickers;
# conversations on Codex run it on their machine, which signs in with its own `codex login`.
RUN npm install -g @agentclientprotocol/codex-acp@2.14.1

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
