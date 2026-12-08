// One command to try the app: the v2 fake, seeded, and the web app on localhost.
//   node scripts/demo.mjs          the production build, served as Claub would serve it (installable)
//   node scripts/demo.mjs --dev    the Vite dev server, with hot reload
//   --no-seed leaves the fake's own small tree; --port and --fake-port change the ports.
import { spawn, spawnSync } from "node:child_process";
import { existsSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { Control } from "./control.mjs";
import { startFake } from "./fake.mjs";
import { seed } from "./seed.mjs";
import { startServer } from "./serve.mjs";

const web = fileURLToPath(new URL("..", import.meta.url));
const arg = (name, fallback) => {
  const i = process.argv.indexOf(`--${name}`);
  return i > 0 ? process.argv[i + 1] : fallback;
};
const has = (name) => process.argv.includes(`--${name}`);
const port = Number(arg("port", "5199")), fakePort = Number(arg("fake-port", "9421"));

const fake = await startFake({ port: fakePort });
const stop = () => {
  fake.child.kill();
  process.exit(0);
};
process.on("SIGINT", stop);
process.on("SIGTERM", stop);
if (!has("no-seed")) await seed(new Control(fake.url, fake.token));

if (has("dev")) {
  const vite = spawn("npx", ["vite", "--port", String(port)], { cwd: web, stdio: "inherit", env: { ...process.env, CLAUB_FAKE_URL: fake.url, CLAUB_DEV_TOKEN: fake.token } });
  vite.on("exit", stop);
} else {
  if (has("build") || !existsSync(web + "dist/index.html")) {
    const built = spawnSync("npx", ["vite", "build"], { cwd: web, stdio: "inherit" });
    if (built.status !== 0) stop();
  }
  await startServer({ port, upstream: fake.url, token: fake.token });
}
console.log(`\nClaub web app: http://localhost:${port}\nThe fake:      ${fake.url} (token ${fake.token})\nCtrl-C stops both.`);
