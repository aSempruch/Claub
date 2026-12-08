// Serves the built app (dist/) and passes /app/v2 and /_test on to a Claub (the fake), adding the
// bearer token. It stands where Claub and Cloudflare Access stand in production: same origin for
// the files and the API, and the credential added before the request reaches the server, so the
// app never sees one. A browser cannot set a header on a WebSocket, which is why this is needed
// even for the fake. No dependencies.
import { createReadStream, existsSync, statSync } from "node:fs";
import http from "node:http";
import net from "node:net";
import { extname, join, normalize } from "node:path";
import { fileURLToPath } from "node:url";

const TYPES = {
  ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
  ".json": "application/json", ".webmanifest": "application/manifest+json", ".svg": "image/svg+xml", ".png": "image/png",
  ".woff2": "font/woff2", ".map": "application/json", ".ico": "image/x-icon",
};

export function startServer({ port = 5199, host = "127.0.0.1", dir, upstream = "http://127.0.0.1:9421", token = "dev-token" } = {}) {
  const root = dir ?? join(fileURLToPath(new URL("..", import.meta.url)), "dist");
  const up = new URL(upstream);
  const proxied = (url) => url.startsWith("/app/") || url.startsWith("/_test/");
  const withToken = (headers) => ({ ...headers, host: up.host, authorization: `Bearer ${token}` });

  const server = http.createServer((req, res) => {
    const url = req.url ?? "/";
    if (proxied(url)) {
      const out = http.request({ host: up.hostname, port: up.port, path: url, method: req.method, headers: withToken(req.headers) }, (r) => {
        res.writeHead(r.statusCode ?? 502, r.headers);
        r.pipe(res);
      });
      out.on("error", () => {
        res.writeHead(502, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ error: "unavailable", message: "The server is not answering." }));
      });
      req.pipe(out);
      return;
    }
    let path = normalize(decodeURIComponent(url.split("?")[0]));
    if (path.includes("..")) path = "/";
    let file = join(root, path);
    if (!existsSync(file) || statSync(file).isDirectory()) file = join(root, "index.html");
    const type = TYPES[extname(file)] ?? "application/octet-stream";
    const hashed = path.startsWith("/assets/");
    res.writeHead(200, { "Content-Type": type, "Cache-Control": hashed ? "public, max-age=31536000, immutable" : "no-cache" });
    createReadStream(file).pipe(res);
  });

  // WebSockets (/app/v2/events): replay the upgrade to the upstream with the token added.
  server.on("upgrade", (req, socket, head) => {
    if (!proxied(req.url ?? "")) return socket.destroy();
    const out = net.connect(Number(up.port), up.hostname, () => {
      const headers = withToken(req.headers);
      const lines = [`${req.method} ${req.url} HTTP/1.1`, ...Object.entries(headers).map(([k, v]) => `${k}: ${v}`), "", ""];
      out.write(lines.join("\r\n"));
      if (head.length) out.write(head);
      out.pipe(socket);
      socket.pipe(out);
    });
    const end = () => {
      out.destroy();
      socket.destroy();
    };
    out.on("error", end);
    socket.on("error", end);
    out.on("close", end);
    socket.on("close", end);
  });

  return new Promise((resolve, reject) => {
    server.on("error", reject);
    server.listen(port, host, () => resolve(server));
  });
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const arg = (name, fallback) => {
    const i = process.argv.indexOf(`--${name}`);
    return i > 0 ? process.argv[i + 1] : fallback;
  };
  const port = Number(arg("port", "5199"));
  await startServer({ port, upstream: arg("upstream", "http://127.0.0.1:9421"), token: arg("token", "dev-token") });
  console.log(`Claub web app on http://localhost:${port}`);
}
