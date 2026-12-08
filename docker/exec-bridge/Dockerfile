# The exec bridge as a container, for a native Linux Docker host (Homelab).
# Build from the repo root:
#   docker build -f docker/exec-bridge/Dockerfile -t claub-exec-bridge:latest .
# It runs the same stdlib-only bridge.py the Mac's launchd job runs, plus the
# Docker CLI, and drives the host daemon through the mounted socket. Run it on
# a private Docker network only (alias exec-bridge, no published port), with
# its config at /config/config.json and every instance's attachments root
# mounted at its host path. See scripts/exec-bridge/README.md, "Linux host,
# bridge in a container".
FROM docker:27-cli AS cli

FROM python:3.12-alpine
COPY --from=cli /usr/local/bin/docker /usr/local/bin/docker
COPY scripts/exec-bridge/bridge.py scripts/exec-bridge/helpers.py /app/
# Komodo/host image prunes must not remove it between deploys.
LABEL claub.prune=keep
ENTRYPOINT ["python3", "-u", "/app/bridge.py"]
CMD ["--config", "/config/config.json"]
