// Starts the v2 test fake (protocol/v2/fake) and waits until it answers.
import { spawn } from "node:child_process";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const repo = fileURLToPath(new URL("../..", import.meta.url));

export async function startFake({ port = 9421, token = "dev-token", quiet = true } = {}) {
  const child = spawn("uv", ["run", "--project", join(repo, "protocol/v2/fake"), "python", join(repo, "protocol/v2/fake/fake_claub.py"), "--port", String(port), "--token", token],
    { stdio: quiet ? ["ignore", "ignore", "inherit"] : "inherit" });
  const url = `http://127.0.0.1:${port}`;
  let exited = false;
  child.on("exit", () => (exited = true));
  for (let i = 0; i < 150; i++) {
    if (exited) throw new Error("the fake did not start (is the port taken?)");
    try {
      if ((await fetch(`${url}/_test/features`)).ok) return { child, url, token };
    } catch {
      // not up yet
    }
    await new Promise((r) => setTimeout(r, 100));
  }
  child.kill();
  throw new Error("the fake did not answer in 15 s");
}
