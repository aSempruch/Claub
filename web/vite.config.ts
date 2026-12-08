import { defineConfig } from "vitest/config";
import type { Plugin } from "vite";
import preact from "@preact/preset-vite";
import { createHash } from "node:crypto";
import { readdirSync, readFileSync, statSync, writeFileSync } from "node:fs";
import { join, relative } from "node:path";
import { fileURLToPath } from "node:url";

const here = fileURLToPath(new URL(".", import.meta.url));
const fake = process.env.CLAUB_FAKE_URL ?? "http://127.0.0.1:9421";
const token = process.env.CLAUB_DEV_TOKEN ?? "dev-token";
const version: string = JSON.parse(readFileSync(join(here, "package.json"), "utf8")).version;

/** Writes the list of built files into dist/sw.js, so the worker can cache the app shell. */
function shellManifest(): Plugin {
  return {
    name: "claub-shell-manifest",
    apply: "build",
    closeBundle() {
      const dist = join(here, "dist");
      const files: string[] = [];
      const walk = (dir: string) => {
        for (const name of readdirSync(dir)) {
          const path = join(dir, name);
          if (statSync(path).isDirectory()) walk(path);
          else if (name !== "sw.js" && !name.endsWith(".map")) files.push("/" + relative(dist, path).split("\\").join("/"));
        }
      };
      walk(dist);
      files.sort();
      const hash = createHash("sha256");
      for (const f of files) hash.update(f).update(readFileSync(join(dist, f)));
      const shell = ["/", ...files.filter((f) => f !== "/index.html")];
      const sw = readFileSync(join(dist, "sw.js"), "utf8")
        .replace('"__SHELL__"', JSON.stringify(shell))
        .replace("__BUILD__", hash.digest("hex").slice(0, 12));
      writeFileSync(join(dist, "sw.js"), sw);
    },
  };
}

export default defineConfig({
  plugins: [preact(), shellManifest()],
  // X-Claub-Client is web/<version>: the server serves any web build and compares none.
  define: { __CLIENT_BUILD__: JSON.stringify(version) },
  resolve: { alias: { "@protocol": join(here, "../protocol/v2/generated/protocol.ts") } },
  server: {
    port: 5199,
    strictPort: true,
    fs: { allow: [join(here, "..")] },
    // In development this proxy stands where Cloudflare Access stands in production: it adds the
    // credential, so the app itself never handles one.
    proxy: {
      "/app/v2": { target: fake, ws: true, headers: { Authorization: `Bearer ${token}` } },
      "/_test": { target: fake },
    },
  },
  build: { outDir: "dist", sourcemap: true, target: "es2022" },
  test: { environment: "node", include: ["tests/**/*.test.ts"] },
});
