# claub-exec — agent execution sandbox image

Throwaway container image for `mcp__sandbox__run` / `install`. Built by hand,
never in `docker-compose.yml` — only ever `docker run --rm` from the exec bridge.

## Build

    docker build -t claub-exec docker/exec-sandbox/

Rebuild after editing the Dockerfile or bumping a pin. On aarch64 the first
build compiles `pycairo`, `manimpango`, and `moderngl` from source (no wheels
exist) — expect a few minutes. The build toolchain stays in the final image
because `install` also needs a compiler at runtime for sdist-only packages.

Result is roughly 2.2 GB.

No container outlives a job, so `docker image prune -a` treats the image as
unused and deletes it. Every sandbox call then fails with exit 125 (`Unable to
find image 'claub-exec:latest'`), while the bridge still logs HTTP 200. The
image carries `LABEL claub.prune=keep`; host prune jobs must pass
`--filter label!=claub.prune=keep`. A prune that ignores labels (Komodo's
`auto_prune` on a Linux host) deletes it anyway: there, keep an idle container
referencing the image (for example `image: claub-exec`, `network_mode: none`,
`entrypoint: ["sleep", "infinity"]`), and rebuild it with every deploy.

## Smoke test

    docker run --rm claub-exec python -c "import manim; print(manim.__version__)"   # 0.20.1

A full render with read-only root and tmpfs, inside a LAN-blocked network
namespace (a throwaway firewall container, as the bridge starts for each job):

    NET=$(docker run -d --rm --cap-drop ALL --cap-add NET_ADMIN --read-only \
      --tmpfs /run:size=1m --sysctl net.ipv6.conf.all.disable_ipv6=1 \
      --dns 1.1.1.1 claub-sandbox-network)

    SM=/Users/you/.claub-exec-smoke; mkdir -p $SM/.claude
    printf 'from manim import Scene, Text, Write\nclass T(Scene):\n    def construct(self):\n        self.play(Write(Text("ok")))\n' > $SM/t.py
    docker run --rm --network container:$NET --read-only \
      --tmpfs /tmp:size=256m,exec --cap-drop ALL --security-opt no-new-privileges \
      --memory 1g --cpus 1.5 --pids-limit 256 \
      -e HOME=/tmp -e MPLCONFIGDIR=/tmp/mpl \
      -v $SM:/claub/workspace -w /claub/workspace \
      claub-exec bash -c "manim -ql t.py T && ls media/videos/t/480p15/T.mp4"
    docker rm -f $NET

**On macOS, the mount source must be a host path Colima shares into the VM** — by
default only `/Users/you` (rw). A `-v /tmp/...` source silently
mounts an *empty* directory instead of failing, which looks like "my file
disappeared". The real `workspace_root` lives under `/Users/you`, so this
only bites ad-hoc testing.

**On a Linux host (bridge in a container)** there is no VM: any host path
works as a mount source, because the daemon reads host paths directly. Build
this image and `claub-sandbox-network` on that host (`amd64` there; the Mac's
are `arm64`), run the smoke test above with a smoke folder such as
`/tmp/claub-exec-smoke`, and run the bridge itself from
`docker/exec-bridge/Dockerfile` (see `scripts/exec-bridge/README.md`, "Linux
host, bridge in a container").

## Pins

- `manim==0.20.1` (phase-2 example scenes target this API)
- `uv` 0.11.32
- No LaTeX (MathTex/Tex excluded to save ~1 GB — the skill uses Text/MarkupText)
