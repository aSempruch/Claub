# claub-stt: Whisper speech recognition for Claub's dictation (scripts/stt/README.md).
# Build from the repo root:
#   docker build -f docker/stt/Dockerfile -t claub-stt:latest .
# Run it on the claub network only (alias stt, port 10302, no published port), with
# a volume at /models for the downloaded model (about 1.6 GB, fetched on first start).
FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_PROJECT_ENVIRONMENT=/app/.venv UV_NO_DEV=1 HF_HOME=/models HF_HUB_DISABLE_TELEMETRY=1 PYTHONUNBUFFERED=1
COPY scripts/stt/pyproject.toml scripts/stt/uv.lock /app/
RUN uv sync --frozen --no-dev --no-install-project
COPY scripts/stt/server.py /app/
# Komodo/host image prunes must not remove it between deploys.
LABEL claub.prune=keep
EXPOSE 10302
HEALTHCHECK --interval=30s --timeout=5s --start-period=600s --retries=3 \
  CMD ["/app/.venv/bin/python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:10302/healthz', timeout=4)"]
CMD ["/app/.venv/bin/python", "/app/server.py"]
