// Hosted pages: Claub's wrapper frames an agent's page in a sandbox and bridges it to the agent.
// Runs the real PageHost routes (e2e/pages_server.py) with Access played by a cookie; /_test stands
// for the agent's page_state and page_action tools.
import { expect, test, type Page } from "@playwright/test";
import { spawn, type ChildProcess } from "node:child_process";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const PORT = 9433;
const BASE = `http://127.0.0.1:${PORT}`;
const HOME = mkdtempSync(join(tmpdir(), "claub-pages-e2e-"));
let server: ChildProcess;

async function start() {
  const web = fileURLToPath(new URL("..", import.meta.url));
  server = spawn("uv", ["run", "--project", "../bot", "python", "e2e/pages_server.py", "--port", String(PORT), "--home", HOME],
    { cwd: web, stdio: ["ignore", "ignore", "inherit"] });
  for (let i = 0; i < 300; i++) {
    try {
      if ((await fetch(`${BASE}/_test/page`)).ok) return;
    } catch {
      // not up yet
    }
    await new Promise((r) => setTimeout(r, 100));
  }
  throw new Error("the pages server did not start");
}

async function stop() {
  if (!server || server.exitCode !== null) return;
  const exited = new Promise((r) => server.once("exit", r));
  server.kill();
  await exited;
}

test.beforeAll(start);
test.afterAll(stop);

const deck = async (): Promise<{ id: string; url: string }> => (await fetch(`${BASE}/_test/page`)).json();
const pageState = async () => (await fetch(`${BASE}/_test/state`)).json();
const pageAction = async (name: string, args?: unknown) =>
  (await fetch(`${BASE}/_test/action`, { method: "POST", body: JSON.stringify({ name, args }) })).json();

async function openWrapper(page: Page) {
  await page.context().addCookies([{ name: "CF_Authorization", value: "signed-in", url: BASE }]);
  const { id } = await deck();
  await page.goto(`${BASE}/app/pages/${id}`);
  await expect(page.locator("#dot")).toHaveClass("on");
  return page.frameLocator("#page");
}

test("the wrapper needs the sign-in; the page files need a live token", async ({ request }) => {
  const { id } = await deck();
  expect((await request.get(`${BASE}/app/pages/${id}`)).status()).toBe(401);
  expect((await request.get(`${BASE}/app/pages/v/${"x".repeat(43)}/index.html`)).status()).toBe(404);
});

test("the agent reads the page's state and flips its slides", async ({ page }) => {
  const frame = await openWrapper(page);
  await expect(page).toHaveTitle("Test deck");
  await expect(frame.locator("#slide")).toHaveText("Slide 1");
  await expect.poll(async () => (await pageState()).state).toEqual({ slide: 1, of: 3 });
  const first = await pageState();
  expect(first.actions).toEqual([
    { name: "next", description: "next slide" }, { name: "prev", description: "previous slide" }, { name: "fail" },
    { name: "restore", description: "back to where the tab was" }]);
  expect(first.viewer.open).toBe(true);
  expect(first.viewer.viewers).toBe(1);

  // The wrapper focuses the page, so the arrow keys reach the deck at once.
  await page.keyboard.press("ArrowRight");
  await expect(frame.locator("#slide")).toHaveText("Slide 2");
  await expect.poll(async () => (await pageState()).state).toEqual({ slide: 2, of: 3 });

  // page_action runs in the tab and returns the state after the action, not before it.
  const flipped = await pageAction("next");
  expect(flipped).toEqual({ value: 3, state: { slide: 3, of: 3 } });
  await expect(frame.locator("#slide")).toHaveText("Slide 3");
  expect((await pageState()).state).toEqual({ slide: 3, of: 3 });
  expect((await pageAction("prev")).state).toEqual({ slide: 2, of: 3 });

  expect((await pageAction("fail")).error).toContain("no such slide");
  expect((await pageAction("jump")).error).toContain("has no action 'jump'; it has next, prev, fail, restore");
});

test("the page is sandboxed: no API, no cookies, no storage, no parent", async ({ page }) => {
  await openWrapper(page);
  const frame = page.frames().find((f) => f.url().includes("/app/pages/v/"))!;
  expect(frame).toBeTruthy();
  expect(await frame.evaluate(() => self.origin)).toBe("null");
  const fetched = await frame.evaluate(async (base) => {
    const violations: string[] = [];
    document.addEventListener("securitypolicyviolation", (e) => violations.push(`${e.effectiveDirective} ${e.blockedURI}`));
    const out: string[] = [];
    for (const url of ["/app/v2/sync", `${base}/app/v2/sync`, `${base}/_test/state`, "https://example.com/"]) {
      out.push(await fetch(url).then(() => "fetched", () => "blocked"));
    }
    out.push(await fetch("notes.md").then((r) => r.text(), () => "blocked"));
    await new Promise((r) => setTimeout(r, 100));
    return { out, violations };
  }, BASE);
  expect(fetched.out).toEqual(["blocked", "blocked", "blocked", "blocked", "# Notes"]);
  // Blocked by the page's CSP (connect-src is its own files), not merely by CORS.
  expect(fetched.violations).toEqual([
    `connect-src ${BASE}/app/v2/sync`, `connect-src ${BASE}/app/v2/sync`, `connect-src ${BASE}/_test/state`,
    "connect-src https://example.com/"]);
  const denied = await frame.evaluate(() => {
    const attempt = (fn: () => unknown) => {
      try {
        fn();
        return "allowed";
      } catch {
        return "denied";
      }
    };
    return [attempt(() => document.cookie), attempt(() => localStorage.length), attempt(() => window.parent.document.title)];
  });
  expect(denied).toEqual(["denied", "denied", "denied"]);
  // window.claub cannot be replaced by the page's own script.
  expect(await frame.evaluate(() => { try { (window as any).claub = 1; } catch {} return typeof (window as any).claub; }))
    .toBe("object");

  // Opened directly in a tab, a page file is still sandboxed by its CSP header.
  const direct = await page.context().newPage();
  await direct.goto(frame.url());
  expect(await direct.evaluate(() => self.origin)).toBe("null");
  await direct.close();
});

test("a forged message to the wrapper does not reach Claub", async ({ page }) => {
  const frame = await openWrapper(page);
  await expect.poll(async () => (await pageState()).state).toEqual({ slide: 1, of: 3 });
  const before = (await pageState()).state;
  // Another window (here the wrapper itself) posting a port or state to the wrapper is ignored:
  // only the iframe's own window may say it is ready, and state goes only over its port.
  await page.evaluate(() => {
    const channel = new MessageChannel();
    window.postMessage({ type: "claub-ready" }, "*", [channel.port2]);
    window.postMessage({ type: "state", state: { slide: 99 } }, "*");
  });
  await page.waitForTimeout(600);
  expect((await pageState()).state).toEqual(before);
  await expect(frame.locator("#slide")).toBeVisible();

  // In the page, a port from any window but the parent is ignored: the state still goes to Claub.
  const inner = page.frames().find((f) => f.url().includes("/app/pages/v/"))!;
  const stolen = await inner.evaluate(async () => {
    const channel = new MessageChannel();
    const got: unknown[] = [];
    channel.port1.onmessage = (e) => got.push(e.data);
    window.postMessage({ type: "claub-port" }, "*", [channel.port2]);
    await new Promise((r) => setTimeout(r, 100));
    (window as any).claub.state({ slide: 42, of: 3 });
    await new Promise((r) => setTimeout(r, 400));
    return got;
  });
  expect(stolen).toEqual([]);
  await expect.poll(async () => (await pageState()).state).toEqual({ slide: 42, of: 3 });
});

test("after a restart the wrapper reconnects and the page stays on its slide", async ({ page }) => {
  const frame = await openWrapper(page);
  await expect.poll(async () => (await pageState()).state).toEqual({ slide: 1, of: 3 });
  await page.keyboard.press("ArrowRight");
  await expect.poll(async () => (await pageState()).state).toEqual({ slide: 2, of: 3 });
  const before = page.frames().find((f) => f.url().includes("/app/pages/v/"))!.url();

  await stop();
  await expect(page.locator("#dot")).not.toHaveClass("on");
  await start();
  // No viewer until the wrapper is back; then it resends its last state and actions.
  await expect(page.locator("#dot")).toHaveClass("on", { timeout: 15000 });
  await expect.poll(async () => (await pageState()).state).toEqual({ slide: 2, of: 3 });
  expect((await pageState()).actions.map((a: { name: string }) => a.name)).toEqual(["next", "prev", "fail", "restore"]);
  await expect(frame.locator("#slide")).toHaveText("Slide 2");
  const inner = page.frames().find((f) => f.url().includes("/app/pages/v/"))!;
  expect(inner.url()).toBe(before);
  // The restart forgot the iframe's token; the wrapper bound it again, so the page's own fetches work.
  expect(await inner.evaluate(() => fetch("notes.md").then((r) => r.status))).toBe(200);
  expect((await pageAction("next")).state).toEqual({ slide: 3, of: 3 });
});

test("a republish reloads the tab and its restore action puts it back on its slide", async ({ page }) => {
  const frame = await openWrapper(page);
  await expect.poll(async () => (await pageState()).state).toEqual({ slide: 1, of: 3 });
  await page.keyboard.press("ArrowRight");
  await expect.poll(async () => (await pageState()).state).toEqual({ slide: 2, of: 3 });
  const republished = await (await fetch(`${BASE}/_test/republish`, { method: "POST" })).json();
  expect(republished.viewers).toBe(1);
  await expect(frame.locator("#again")).toHaveText("republished");
  await expect(frame.locator("#slide")).toHaveText("Slide 2");
  await expect.poll(async () => (await pageState()).state).toEqual({ slide: 2, of: 3 });
});

test("a popup the page opens gets no opener", async ({ page }) => {
  await openWrapper(page);
  const inner = page.frames().find((f) => f.url().includes("/app/pages/v/"))!;
  const [popup] = await Promise.all([
    page.context().waitForEvent("page"),
    inner.evaluate((base) => { window.open(`${base}/_test/page`); }, BASE),
  ]);
  await popup.waitForLoadState();
  expect(await popup.evaluate(() => window.opener)).toBeNull();
  await popup.close();
});
