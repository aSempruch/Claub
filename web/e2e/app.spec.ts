import { expect, test } from "@playwright/test";
import { control, keys, open, pastRecent, row, seedSmall } from "./helpers.ts";
import { FAKE_URL } from "./ports.ts";

test("bootstraps from /sync and draws Home: sections, the tree, marks", async ({ page }) => {
  const s = await seedSmall();
  await control.post("/_test/reminder", { topic_id: s.id("Shopping"), text: "Order the drill today", step: "nag" });
  await control.post("/_test/agent_message", { topic_id: s.id("Main"), text: "Morning briefing: nothing urgent.", origin: "schedule" });
  await open(page);

  const home = page.locator('[data-pane="home"]');
  await expect(home.locator(".section")).toHaveText(["Recent", "Topics"]);
  await expect(home.locator(".row.card")).toContainText("Order the drill today");
  await expect(home.locator(".row.card")).toContainText("nag");
  await expect(home.locator(".row.card .path")).toHaveText("Shopping");
  // top-level topics in the tree's own order; the root is only their container, never a row
  await expect(home.locator(".row.tree.topic > .title")).toHaveText(["Main", "Research", "Shopping", "Investing"]);
  // Shopping holds something that needs him, so it starts unfolded and carries the mark
  await expect(home.locator(".row.tree.topic", { hasText: "Shopping" }).locator(".mark.needs")).toBeVisible();
  await expect(home.locator(".row.tree.conv", { hasText: "Order the drill today" })).toBeVisible();
  // Main has one unread conversation that does not wait on him: the hollow mark, with a count
  await expect(row(page, "home", "Main").locator(".mark.unread")).toBeVisible();
  await expect(row(page, "home", "Main").locator(".markcell .meta")).toHaveText("1");
  // every request named this client, and the page itself sent no credential
  const log: string = await (await fetch(`${FAKE_URL}/_test/log`)).text();
  const sync = log.split("\n").filter(Boolean).map((l) => JSON.parse(l)).find((e) => e.path === "/app/v2/sync");
  const sent = Object.fromEntries(Object.entries(sync.headers as Record<string, string>).map(([k, v]) => [k.toLowerCase(), v]));
  expect(sent["x-claub-client"]).toMatch(/^web\/\d+\.\d+\.\d+$/); // the build's version: served, never compared
  expect(sent.authorization).toBe("Bearer dev-token"); // added on the way, as Access adds its header in production
});

let release = () => {};

test("a send whose answer is lost is retried with the same client id and stored once", async ({ page }) => {
  const s = await seedSmall();
  await open(page, `/#/c/${s.plan.id}`);
  await expect(row(page, "conv", "Monday: dentist")).toBeVisible();

  // Hold the events socket back while the answer is lost, so the stored message cannot arrive by
  // the feed first: the retry is then the only way the app learns the send got through.
  let hold = false;
  const held: (string | Buffer)[] = [];
  await page.routeWebSocket("**/app/v2/events*", (ws) => {
    const server = ws.connectToServer();
    ws.onMessage((m) => server.send(m));
    server.onMessage((m) => (hold ? held.push(m) : ws.send(m)));
    release = () => {
      hold = false;
      for (const m of held.splice(0)) ws.send(m);
    };
  });
  await page.reload();
  await expect(page.locator(".status .conn")).toHaveText("online");

  const bodies: { client_id: string; text: string }[] = [];
  const statuses: number[] = [];
  let lose = true;
  await page.route(`**/app/v2/conversations/${s.plan.id}/messages`, async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    bodies.push(route.request().postDataJSON());
    if (lose) {
      lose = false;
      hold = true;
      statuses.push((await route.fetch()).status()); // the server stores the message...
      return route.abort("connectionreset"); // ...but the answer never arrives
    }
    const answer = await route.fetch();
    statuses.push(answer.status());
    await route.fulfill({ response: answer });
    release();
  });

  await page.locator("#message-box").fill("only once, please");
  await page.keyboard.press("Enter");
  await expect(page.locator('[data-pane="conv"] .row.msg.pending')).toContainText("only once, please"); // shown at once, as pending
  await expect(row(page, "conv", "echo: only once, please")).toBeVisible();
  await expect(page.locator('[data-pane="conv"] .row.msg.user', { hasText: "only once, please" })).toHaveCount(1);
  await expect(page.locator('[data-pane="conv"] .row.msg.pending')).toHaveCount(0);

  expect(bodies.length).toBe(2);
  expect(statuses).toEqual([201, 200]); // the second answer says "already stored"
  expect(new Set(bodies.map((b) => b.client_id)).size).toBe(1);
  const stored = await control.get(`/conversations/${s.plan.id}/messages`);
  expect(stored.messages.filter((m: { text: string; role: string }) => m.role === "user" && m.text === "only once, please")).toHaveLength(1);
  expect(stored.messages.filter((m: { text: string }) => m.text === "echo: only once, please")).toHaveLength(1);
});

test("a part of the header's path starts a new conversation in its topic", async ({ page }) => {
  // Alan, 2026-12-16: tapping the topic in the header starts a new conversation there; a parent starts one in the parent.
  const s = await seedSmall();
  await open(page, `/#/c/${s.funds.id}`);
  await page.locator(".convhead .path .seg", { hasText: "Roth IRA" }).click();
  await expect(page.locator(".convhead h2")).toHaveText("New conversation");
  await expect(page.locator(".convhead .path")).toHaveText("Investing › Roth IRA");
  await expect(page.locator("#message-box")).toBeFocused();
  await page.locator(".convhead .path .seg", { hasText: "Investing" }).click();
  await expect(page.locator(".convhead .path")).toHaveText("Investing");
  await page.keyboard.type("Rebalance this year?");
  await page.keyboard.press("Enter");
  await expect(page.locator(".convhead h2")).not.toHaveText("New conversation");
  await expect(page.locator(".convhead .path")).toHaveText("Investing");
});

test("a rename made elsewhere arrives live, in the tree and in the paths", async ({ page }) => {
  const s = await seedSmall();
  await open(page, `/#/c/${s.funds.id}`);
  await expect(page.locator(".convhead .path")).toHaveText("Investing › Roth IRA");
  await control.patch(`/topics/${s.id("Investing")}`, { title: "Money" });
  await expect(row(page, "home", "Money")).toBeVisible();
  await expect(row(page, "home", "Investing")).toHaveCount(0);
  await expect(page.locator(".convhead .path")).toHaveText("Money › Roth IRA");
  // and something new that needs him shows up without a reload
  await control.post("/_test/reminder", { topic_id: s.id("Main"), text: "Call the dentist", step: "bubble" });
  await expect(page.locator('[data-pane="home"] .row.card')).toContainText("Call the dentist");
});

test("opens offline from the local copy, read-only, and sends what was written when back", async ({ page, context }) => {
  const s = await seedSmall();
  await open(page, `/#/c/${s.plan.id}`);
  await expect(row(page, "conv", "Monday: dentist")).toBeVisible();
  await page.evaluate(() => navigator.serviceWorker.ready);
  await expect.poll(() => page.evaluate(() => !!navigator.serviceWorker.controller || navigator.serviceWorker.ready.then(() => new Promise((r) => setTimeout(() => r(!!navigator.serviceWorker.controller), 200))))).toBeTruthy();

  await context.setOffline(true);
  await page.reload();
  await expect(page.locator(".status .conn")).toContainText("offline");
  await expect(page.locator('[data-pane="home"] .row.tree.topic > .title')).toHaveText(["Main", "Research", "Shopping", "Investing"]);
  await expect(row(page, "conv", "Monday: dentist")).toBeVisible();
  await expect(row(page, "conv", "Plan the week")).toBeVisible();

  // written offline: it waits in the outbox, and survives another reload
  await page.locator("#message-box").fill("written on the train");
  await page.keyboard.press("Enter");
  await expect(page.locator('[data-pane="conv"] .row.msg.pending')).toContainText("waiting for a connection");
  await page.reload();
  await expect(page.locator('[data-pane="conv"] .row.msg.pending')).toContainText("written on the train");

  await context.setOffline(false);
  await page.evaluate(() => window.dispatchEvent(new Event("online")));
  await expect(page.locator(".status .conn")).toHaveText("online");
  await expect(row(page, "conv", "echo: written on the train")).toBeVisible();
  await expect(page.locator('[data-pane="conv"] .row.msg.pending')).toHaveCount(0);
  await expect(page.locator('[data-pane="conv"] .row.msg.user', { hasText: "written on the train" })).toHaveCount(1);
});

test("a keyboard-only walk: open a topic, jump with a picker, send, pin and jump to the pin", async ({ page }) => {
  await seedSmall();
  await open(page);
  const cursor = (pane: string) => page.locator(`[data-pane="${pane}"] .row.active`);
  const topicHead = page.locator('[data-pane="topic"] .panehead h2');

  // j with a count; l unfolds in place and does not open anything; l again steps into the topic
  await expect(cursor("home")).toContainText("Compare index funds"); // Recent first, newest on top
  await pastRecent(page);
  await expect(cursor("home")).toContainText("Main");
  await keys(page, "3", "j");
  await expect(cursor("home")).toContainText("Investing");
  await keys(page, "l");
  await expect(row(page, "home", "Roth IRA")).toBeVisible();
  await expect(page.locator('[data-pane="topic"]')).toHaveCount(0); // one sidebar: no topic screen beside it
  await expect(page.locator('[data-pane="home"]')).toHaveClass(/focused/);
  await keys(page, "l");
  await expect(cursor("home")).toContainText("Roth IRA");
  // Enter on a topic unfolds it in place (there is no topic screen); Enter on its conversation opens it
  await keys(page, "Enter");
  await expect(row(page, "home", "Compare index funds")).toBeVisible();
  await expect(cursor("home")).toContainText("Roth IRA");
  await keys(page, "j", "Enter");
  await expect(page.locator(".convhead h2")).toHaveText("Compare index funds");
  await expect(page.locator('[data-pane="conv"]')).not.toHaveClass(/focused/); // shown beside the list; Enter again goes in
  await keys(page, "Enter");
  await expect(page.locator('[data-pane="conv"]')).toHaveClass(/focused/);
  // back in the tree: h on a conversation goes to its topic, h folds it, h goes to the parent, h folds that
  await keys(page, "Control+h");
  await expect(cursor("home")).toContainText("Compare index funds");
  await keys(page, "h");
  await expect(cursor("home")).toContainText("Roth IRA");
  await keys(page, "h");
  await expect(row(page, "home", "Compare index funds")).toHaveCount(0);
  await keys(page, "h");
  await expect(cursor("home")).toContainText("Investing");
  await keys(page, "h");
  await expect(row(page, "home", "Roth IRA")).toHaveCount(0);
  // Space t d shows the topic's details beside the tree, with the same fold keys; its Back closes them
  await keys(page, "Space", "t", "d");
  await expect(topicHead).toHaveText("Investing");
  await expect(page.locator('[data-pane="topic"]')).toHaveClass(/focused/);
  await expect(page.locator('[data-pane="conv"]')).toHaveCount(0);
  await expect(cursor("topic")).toContainText("Roth IRA");
  await keys(page, "z", "o");
  await expect(page.locator('[data-pane="topic"] .row.tree.conv')).toHaveText(/Compare index funds/);
  await expect(topicHead).toHaveText("Investing");
  await keys(page, "j", "h");
  await expect(cursor("topic")).toContainText("Roth IRA");
  await keys(page, "h");
  await expect(page.locator('[data-pane="topic"] .row.tree.conv')).toHaveCount(0);
  await page.locator('[data-pane="topic"]').getByRole("button", { name: "Close the details" }).click();
  await expect(page.locator('[data-pane="topic"]')).toHaveCount(0);
  await expect(page.locator(".convhead h2")).toHaveText("Compare index funds");

  // the which-key menu appears after a pause, and the sequence still completes
  await keys(page, "Space");
  await expect(page.locator(".whichkey")).toBeVisible();
  await expect(page.locator(".whichkey")).toContainText("+find");
  await keys(page, "f", "b");
  await expect(page.locator(".whichkey")).toHaveCount(0);
  // a picker: type to filter, Ctrl-n / Ctrl-p to move, Enter to open
  await page.keyboard.type("plan");
  await expect(page.locator(".pick.on")).toContainText("Plan the week");
  await keys(page, "Control+n", "Control+p", "Enter");
  await expect(page.locator(".convhead h2")).toHaveText("Plan the week");
  await expect(page.locator(".picker")).toHaveCount(0);

  // i for the message box; keys typed there are text, not commands; Enter sends; Esc leaves
  await keys(page, "i");
  await expect(page.locator("#message-box")).toBeFocused();
  await page.keyboard.type("jjk gg hello from the keys");
  await expect(page.locator("#message-box")).toHaveValue("jjk gg hello from the keys");
  await expect(page.locator(".convhead h2")).toHaveText("Plan the week");
  await keys(page, "Enter");
  await expect(row(page, "conv", "echo: jjk gg hello from the keys")).toBeVisible();
  await keys(page, "Escape");
  await expect(page.locator("#message-box")).not.toBeFocused();
  await expect(page.locator(".status .mode")).toHaveText("NORMAL");

  // pin it (Space h a), go somewhere else with the topic picker, come back with Space h 1
  await keys(page, "Space", "h", "a");
  await expect(page.locator('[data-pane="home"] .pinpill')).toContainText("Plan the week");
  await keys(page, "Space", "f", "f");
  await page.keyboard.type("shop");
  await keys(page, "Enter"); // Enter starts a conversation in the topic
  await expect(page.locator(".convhead h2")).toHaveText("New conversation");
  await expect(page.locator("#message-box")).toBeFocused();
  await keys(page, "Escape", "Space", "f", "f");
  await page.keyboard.type("shop");
  await keys(page, "Control+Enter");
  await expect(cursor("home")).toContainText("Shopping"); // Ctrl-Enter finds it in the tree
  await expect(page.locator('[data-pane="home"]')).toHaveClass(/focused/);
  await keys(page, "g", "g");
  await expect(cursor("home")).toContainText("Plan the week");
  await keys(page, "Control+l", "Space", "c", "n");
  await expect(page.locator(".convhead h2")).toHaveText("New conversation");
  await keys(page, "Escape", "Space", "h", "1");
  await expect(page.locator(".convhead h2")).toHaveText("Plan the week");

  // the flash jump: s, a fragment of the title, then the label after it
  await keys(page, "s");
  await page.keyboard.type("searc");
  const label = await page.locator(".flash-layer .flash").innerText();
  await page.keyboard.type(label);
  await expect(cursor("home")).toContainText("Research");
  // the row filter: / then n
  await keys(page, "/");
  await page.keyboard.type("in");
  await keys(page, "Enter");
  await expect(cursor("home")).toContainText("Shopping");
  await keys(page, "n");
  await expect(cursor("home")).toContainText("Investing");
  await keys(page, "N");
  await expect(cursor("home")).toContainText("Shopping");
  await keys(page, "Escape");
  await expect(page.locator(".filterline")).toHaveCount(0);
});

test("a topic's starting directory is set in settings and a new conversation can override it", async ({ page }) => {
  await seedSmall();
  await open(page);
  await row(page, "home", "Research").click({ button: "right" });
  await page.getByRole("menuitem", { name: "Settings", exact: true }).click();
  const panel = page.getByRole("dialog", { name: "Topic settings" });
  const setting = panel.locator('[data-setting="start_dir"]');
  await expect(setting.locator(".name")).toHaveText("Starts in");
  await setting.locator("input").fill("/srv/research");
  await setting.locator("input").press("Enter");
  await expect.poll(async () => (await control.topicByTitle("Research")).settings.start_dir).toBe("/srv/research");
  await page.locator(".scrim").click({ position: { x: 5, y: 5 } });
  await expect(panel).toHaveCount(0);

  // a draft shows where it would start, and may name its own directory
  const sent = async (text: string, startDir?: string) => {
    await row(page, "home", "Research").getByRole("button", { name: "New conversation in Research" }).click();
    const field = page.getByRole("textbox", { name: "Starts in" });
    await expect(field).toHaveAttribute("placeholder", "/srv/research");
    if (startDir) await field.fill(startDir);
    const request = page.waitForRequest((r) => r.method() === "POST" && r.url().endsWith("/app/v2/conversations"));
    await page.locator("#message-box").fill(text);
    await page.locator("#message-box").press("Enter");
    const body = (await request).postDataJSON();
    await expect(page.locator(".convhead h2")).not.toHaveText("New conversation");
    await expect(page.getByRole("textbox", { name: "Starts in" })).toHaveCount(0);
    // it joins Recent, which moves the tree down: wait for that before the next click
    await expect(page.locator('[data-pane="home"] [data-key^="rec:"]', { hasText: text })).toBeVisible();
    return body;
  };
  expect((await sent("Why does the build fail?", "/srv/other")).start_dir).toBe("/srv/other");
  expect("start_dir" in (await sent("And the tests?"))).toBe(false); // the topic pane still shows Research
});

test("a topic's emoji is set in settings and shown before its title, never inherited", async ({ page }) => {
  await seedSmall();
  await open(page);
  await row(page, "home", "Research").click({ button: "right" });
  await page.getByRole("menuitem", { name: "Settings", exact: true }).click();
  const panel = page.getByRole("dialog", { name: "Topic settings" });
  const setting = panel.locator('[data-setting="emoji"]');
  await expect(setting.locator(".name")).toHaveText("Icon");
  await setting.locator("input").fill("🔬");
  await setting.locator("input").press("Enter");
  await expect.poll(async () => (await control.topicByTitle("Research")).settings.emoji).toBe("🔬");
  await page.locator(".scrim").click({ position: { x: 5, y: 5 } });
  await expect(row(page, "home", "Research").locator(".title .emoji")).toHaveText("🔬");
  // cleared, it is gone
  await row(page, "home", "Research").click({ button: "right" });
  await page.getByRole("menuitem", { name: "Settings", exact: true }).click();
  await setting.getByRole("button", { name: "Clear Icon" }).click();
  await expect.poll(async () => (await control.topicByTitle("Research")).settings.emoji).toBeUndefined();
  await page.locator(".scrim").click({ position: { x: 5, y: 5 } });
  await expect(row(page, "home", "Research").locator(".title .emoji")).toHaveCount(0);
});

test("the same field searches Material Design icons by words; an icon replaces the emoji", async ({ page }) => {
  await seedSmall();
  await open(page);
  await row(page, "home", "Research").click({ button: "right" });
  await page.getByRole("menuitem", { name: "Settings", exact: true }).click();
  const panel = page.getByRole("dialog", { name: "Topic settings" });
  const setting = panel.locator('[data-setting="emoji"]');
  await setting.locator("input").fill("🔬");
  await setting.locator("input").press("Enter");
  await expect.poll(async () => (await control.topicByTitle("Research")).settings.emoji).toBe("🔬");
  await setting.locator("input").fill("therm");
  const grid = setting.getByRole("listbox", { name: "Icons" });
  await expect(grid.getByRole("option", { name: "thermometer", exact: true })).toBeVisible();
  await grid.getByRole("option", { name: "thermometer", exact: true }).click();
  await expect.poll(async () => (await control.topicByTitle("Research")).settings.icon).toBe("thermometer");
  expect((await control.topicByTitle("Research")).settings.emoji).toBeUndefined();
  await page.locator(".scrim").click({ position: { x: 5, y: 5 } });
  await expect(row(page, "home", "Research").locator(".title svg.emoji.mdi")).toHaveCount(1);
  await expect(row(page, "home", "Research").locator(".title span.emoji")).toHaveCount(0);
});

test("a send the server refused is reachable from the status bar wherever you are, and can be discarded there", async ({ page }) => {
  const s = await seedSmall();
  await open(page, `/#/c/${s.plan.id}`);
  await page.route(`**/app/v2/conversations/${s.plan.id}/messages`, (route) =>
    route.request().method() === "POST"
      ? route.fulfill({ status: 409, contentType: "application/json", body: JSON.stringify({ error: "topic_closed", message: "Main is closed." }) })
      : route.continue());
  await page.locator("#message-box").fill("refused, sadly");
  await page.keyboard.press("Enter");
  await expect(page.locator('[data-pane="conv"] .row.msg.failed')).toContainText("Not sent: Main is closed.");

  // Away from its conversation (closed, say), the status bar still leads to it: it is not waiting to send.
  await page.goto("/#/");
  const status = page.locator(".status");
  await expect(status).not.toContainText("to send");
  await status.getByRole("button", { name: "1 not sent" }).click();
  const dialog = page.getByRole("dialog", { name: "Not sent" });
  await expect(dialog).toContainText("refused, sadly");
  await expect(dialog).toContainText("Main is closed.");
  await dialog.getByRole("button", { name: "Discard" }).click();
  await expect(status).not.toContainText("not sent");
  await expect(dialog).toHaveCount(0);
});
