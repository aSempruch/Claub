import { spawnSync } from "node:child_process";
import { existsSync } from "node:fs";
import { fileURLToPath } from "node:url";
// @ts-expect-error plain JavaScript, shared with the demo
import { startFake } from "../scripts/fake.mjs";
// @ts-expect-error plain JavaScript, shared with the demo
import { startServer } from "../scripts/serve.mjs";

import { APP_PORT, FAKE_PORT } from "./ports.ts";

export default async function setup() {
  const web = fileURLToPath(new URL("..", import.meta.url));
  if (!process.env.CLAUB_NO_BUILD || !existsSync(web + "dist/index.html")) {
    const built = spawnSync("npx", ["vite", "build"], { cwd: web, stdio: "inherit" });
    if (built.status !== 0) throw new Error("the build failed");
  }
  const fake = await startFake({ port: FAKE_PORT });
  const server = await startServer({ port: APP_PORT, upstream: fake.url, token: fake.token });
  return async () => {
    server.close();
    fake.child.kill();
  };
}
