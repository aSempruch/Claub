# Homelab deploy script: the personal submodule

`/mnt/vol2/docker/claub/shared/deploy.sh` lives only on Homelab (it is not tracked here). It builds `claub:latest`
from `/mnt/vol2/docker/claub/source`, a clone of this repo with an HTTPS `origin`, after `git fetch origin main` and
a fast-forward merge. Git authenticates with the `store` credential helper
(`/home/alan/.config/git/github-credentials`), which holds Homelab's own fine-grained GitHub token.

Since `personal/` became a submodule (the private `aSempruch/claub-personal`), the build must also check that
submodule out, or the image has none of the personal servers (`/app/mcps/brokerage`, `hass`, `stats-server`,
`nextcloud`) the `alan` instance's `claub.yaml` runs. [`deploy.sh-submodules.patch`](deploy.sh-submodules.patch)
adds `git submodule sync` and `git submodule update --init --recursive` right after the fast-forward.

## Before the first deploy with the submodule

1. **Token access.** A fine-grained token reaches only the repositories selected for it. On GitHub, add
   `aSempruch/claub-personal` to Homelab's token (Repository access, `Contents: Read`). The submodule URL is HTTPS on
   `github.com`, so the same `store` entry answers for it.
2. **Push claub-personal** (its `main`), then **push Claub `main`** with the `personal` gitlink.
3. Check on Homelab, as `alan`:

   ```bash
   git ls-remote https://github.com/aSempruch/claub-personal.git HEAD   # prints a sha: the token reaches it
   ```

4. **Apply the patch:**

   ```bash
   cd /mnt/vol2/docker/claub/shared
   cp deploy.sh deploy.sh.bak
   patch deploy.sh < /path/to/Claub/scripts/homelab/deploy.sh-submodules.patch   # or apply it by hand: 5 lines
   bash -n deploy.sh && rm deploy.sh.bak
   ```

5. Build without deploying, then check the image has the personal servers:

   ```bash
   ./deploy.sh --check
   docker run --rm --entrypoint ls claub:latest /app/mcps   # brokerage browser file-download git hass stats-server nextcloud sandbox
   ```

6. Deploy as usual: `./deploy.sh`.

No instance config changes: the servers keep their `/app/mcps/<name>` paths.
