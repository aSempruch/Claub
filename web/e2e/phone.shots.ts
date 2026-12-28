// `npm run screenshots`, the phone: the iPhone 13 (390×844, WebKit, touch), and one with large text (devices.ts), driven by taps only, as the
// installed PWA is on an iPhone. Home, the tree, a running conversation, its menu, Search, Settings, a new
// conversation and a topic's menu and settings, dark and light, from the demo's seed. SHOTS_DIR says where.
import { devices, expect, test } from "@playwright/test";
import { join } from "node:path";
// @ts-expect-error plain JavaScript, shared with the demo
import { seed } from "../scripts/seed.mjs";
import { LARGE_TEXT } from "./devices.ts";
import { control } from "./helpers.ts";

const dir = process.env.SHOTS_DIR ?? "screenshots";

test.beforeAll(async () => {
  await seed(control);
});

const phones = [["iphone", {}], ["iphone-large-text", LARGE_TEXT]] as const;
for (const [phone, size] of phones) for (const scheme of ["dark", "light"] as const) {
  test(`${phone} ${scheme}`, async ({ browser }) => {
    const { defaultBrowserType: _, ...iphone } = devices["iPhone 13"];
    const context = await browser.newContext({ ...iphone, ...size, colorScheme: scheme, serviceWorkers: "block" });
    const page = await context.newPage();
    const shot = (name: string) => page.screenshot({ path: join(dir, `${phone}-${name}-${scheme}.png`) });
    await page.goto("/");
    await expect(page.locator(".row.tree").first()).toBeVisible();
    await page.evaluate(() => document.fonts.ready);
    await page.waitForTimeout(300);
    await shot("home");
    await page.locator('[data-pane="home"] [data-scroller]').evaluate((el) => el.scrollTo(0, 560));
    await page.waitForTimeout(200);
    await shot("home-tree");

    // a topic's menu by a long press on its row
    const topic = page.locator('[data-pane="home"] .row.tree.topic').first();
    await topic.scrollIntoViewIfNeeded();
    await longPress(page, topic);
    await expect(page.getByRole("menu")).toBeVisible();
    await page.waitForTimeout(200);
    await shot("topic-menu");
    // its settings, at the voice model and effort
    await page.getByRole("menuitem", { name: "Settings", exact: true }).tap();
    const settings = page.getByRole("dialog", { name: "Topic settings" });
    await settings.locator('[data-setting="voice"]').scrollIntoViewIfNeeded();
    await page.waitForTimeout(200);
    await shot("topic-settings");
    // the on/off toggles at its end (ephemeral, quiet)
    await settings.locator('[data-setting="quiet"]').scrollIntoViewIfNeeded();
    await page.waitForTimeout(200);
    await shot("topic-settings-toggles");
    await settings.locator(".dialogfoot").getByRole("button", { name: "Close" }).tap();
    await expect(settings).toHaveCount(0);

    // Search
    await page.getByRole("button", { name: "Search (Space f)" }).tap();
    await page.keyboard.type("re");
    await expect(page.locator(".pick").first()).toBeVisible();
    await page.waitForTimeout(200);
    await shot("search");
    await page.getByRole("button", { name: "Close" }).tap();

    // a running conversation, from Recent
    await page.locator('[data-pane="home"] [data-scroller]').evaluate((el) => el.scrollTo(0, 0));
    const running = page.locator('[data-pane="home"] .row.two', { has: page.locator(".mark.running") }).first();
    await running.tap();
    await expect(page.locator("[data-live] .liveitem").first()).toBeVisible();
    await page.waitForTimeout(400);
    await shot("conversation-running");
    await page.getByRole("button", { name: "Conversation menu" }).tap();
    await expect(page.getByRole("menu")).toBeVisible();
    await page.waitForTimeout(200);
    await shot("conversation-menu");
    await page.locator(".scrim").tap({ position: { x: 20, y: 20 } });

    // a conversation with a long code block and a draft with an attachment
    await page.getByRole("button", { name: "Back" }).tap();
    await expect(page.locator('[data-pane="home"]')).toBeVisible();
    await page.getByRole("button", { name: "Settings" }).tap();
    await expect(page.getByRole("dialog", { name: "Settings" })).toBeVisible();
    await page.waitForTimeout(200);
    await shot("settings");
    // its models: the pinned ones, the rest behind More
    await page.getByRole("dialog", { name: "Settings" }).locator(".pinned-models").scrollIntoViewIfNeeded();
    await page.waitForTimeout(200);
    await shot("settings-models");
    await page.getByRole("dialog", { name: "Settings" }).getByRole("button", { name: "Reorder" }).tap();
    await page.waitForTimeout(200);
    await shot("settings-models-order");
    await page.getByRole("dialog", { name: "Settings" }).getByRole("button", { name: "Close" }).first().tap();
    // a new conversation: its header's Back, and the model and effort pills above the message box
    await page.getByRole("button", { name: /^New conversation in / }).first().tap();
    await expect(page.locator(".convhead h2")).toHaveText("New conversation");
    await page.waitForTimeout(300);
    await shot("new-conversation");
    await context.close();
  });
}

async function longPress(page: import("@playwright/test").Page, target: import("@playwright/test").Locator) {
  const box = (await target.boundingBox())!;
  const x = box.x + box.width / 2, y = box.y + box.height / 2;
  await target.dispatchEvent("touchstart", { touches: [{ identifier: 1, clientX: x, clientY: y }], changedTouches: [{ identifier: 1, clientX: x, clientY: y }] });
  await page.waitForTimeout(650);
  await target.dispatchEvent("touchend", { touches: [], changedTouches: [{ identifier: 1, clientX: x, clientY: y }] });
}

// Search with a machine tab: the open tab's matches, then the other tab's under its name, dimmer (2026-12-19). Last: it adds a tab.
for (const [phone, size] of phones) for (const scheme of ["dark", "light"] as const) {
  test(`${phone} search other tabs ${scheme}`, async ({ browser }) => {
    const play = await control.machine("playground", "Playground");
    const topics: { title: string; parent_id: string | null }[] = await control.topics();
    if (!topics.some((t) => t.title === "Research notes")) {
      await control.post("/topics", { parent_id: play.id, title: "Research notes" });
      await control.post("/topics", { parent_id: play.id, title: "Release checklist" });
    }
    const { defaultBrowserType: _, ...iphone } = devices["iPhone 13"];
    const context = await browser.newContext({ ...iphone, ...size, colorScheme: scheme, serviceWorkers: "block" });
    const page = await context.newPage();
    await page.goto("/");
    await expect(page.locator(".row.tree").first()).toBeVisible();
    await page.evaluate(() => document.fonts.ready);
    await page.getByRole("button", { name: "Search (Space f)" }).tap();
    await page.keyboard.type("re");
    await expect(page.locator(".picksection")).toBeVisible();
    await page.waitForTimeout(200);
    await page.screenshot({ path: join(dir, `${phone}-search-tabs-${scheme}.png`) });
    await context.close();
  });
}

// Icons (2.44, Alan 2026-12-21): the one field where words search the icons, and a machine tab in its topic's colour and icon.
for (const [phone, size] of phones) for (const scheme of ["dark", "light"] as const) {
  test(`${phone} icons ${scheme}`, async ({ browser }) => {
    // the fake keeps machines between runs: the dark run's, or an earlier test's
    const play = (await control.topics()).find((t: { machine?: string | null }) => t.machine === "playground") ?? await control.machine("playground", "Playground");
    await control.patch(`/topics/${play.id}`, { settings: { color: "pink", icon: "flask" } });
    // and an agent working there, so both tabs carry the running mark (2026-12-21)
    const build = await control.chat(play.id, "Build the web app", "Built.", { title: "Build the web app" });
    await control.script(build.id, [{ outcome: "reply", text: "Built again.", run_s: 6 * 3600 }]);
    await control.post(`/conversations/${build.id}/messages`, { client_id: crypto.randomUUID(), text: "Build it again", attachments: [] });
    const { defaultBrowserType: _, ...iphone } = devices["iPhone 13"];
    const context = await browser.newContext({ ...iphone, ...size, colorScheme: scheme, serviceWorkers: "block" });
    const page = await context.newPage();
    await page.goto("/");
    await expect(page.locator(".row.tree").first()).toBeVisible();
    await page.evaluate(() => document.fonts.ready);
    const topic = page.locator('[data-pane="home"] .row.tree.topic').first();
    await topic.scrollIntoViewIfNeeded();
    await longPress(page, topic);
    await page.getByRole("menuitem", { name: "Settings", exact: true }).tap();
    const field = page.getByRole("dialog", { name: "Topic settings" }).locator('[data-setting="emoji"]');
    await field.locator("input").fill("therm");
    await expect(field.getByRole("listbox", { name: "Icons" })).toBeVisible();
    await page.waitForTimeout(200);
    await page.screenshot({ path: join(dir, `${phone}-icon-search-${scheme}.png`) });
    await page.getByRole("dialog", { name: "Topic settings" }).locator(".dialogfoot").getByRole("button", { name: "Close" }).tap();
    await page.getByRole("tab", { name: "Playground" }).tap();
    await page.waitForTimeout(200);
    await page.screenshot({ path: join(dir, `${phone}-machine-tab-${scheme}.png`) });
    await context.close();
  });
}

// Tab order (2.45, Alan 2026-12-21): Settings > Tabs moves a tab left or right, on every client.
for (const [phone, size] of phones) for (const scheme of ["dark", "light"] as const) {
  test(`${phone} tab order ${scheme}`, async ({ browser }) => {
    // the tests before it may have made a machine already, and the fake keeps them
    for (const [name, title] of [["playground", "Playground"], ["smedia-faculty", "sMedia Faculty"]]) {
      if (!(await control.topics()).some((t: { machine?: string | null }) => t.machine === name)) await control.machine(name, title);
    }
    const { defaultBrowserType: _, ...iphone } = devices["iPhone 13"];
    const context = await browser.newContext({ ...iphone, ...size, colorScheme: scheme, serviceWorkers: "block" });
    const page = await context.newPage();
    await page.goto("/");
    await expect(page.locator(".row.tree").first()).toBeVisible();
    await page.evaluate(() => document.fonts.ready);
    await page.getByRole("button", { name: "Settings" }).tap();
    const tabs = page.getByRole("dialog", { name: "Settings" }).locator(".tab-order").first();
    await tabs.scrollIntoViewIfNeeded();
    await page.getByRole("button", { name: "Move smedia-faculty left" }).tap();
    await expect(page.getByRole("tablist", { name: "Mode" }).getByRole("tab").nth(1)).toHaveText("sMedia Faculty");
    await page.waitForTimeout(200);
    await page.screenshot({ path: join(dir, `${phone}-tab-order-${scheme}.png`) });
    await control.patch("/settings", { tab_order: null });
    await context.close();
  });
}

// The rest of the app on a phone (2026-12-23, a pass over every screen at the large-text size): what is docked in a
// conversation, the topic page, and each dialog, with names as long as real ones.
for (const [phone, size] of phones) for (const scheme of ["dark", "light"] as const) {
  test(`${phone} the rest ${scheme}`, async ({ browser }) => {
    const seeded = await seed(control);
    const now = (await control.advance(0)).now;
    await control.usage({ utilization: 0.42, resets_at: now + 9000 }, { utilization: 0.81, resets_at: now + 260000 });
    const topics: { id: string; title: string }[] = await control.topics();
    const id = (title: string) => topics.find((t) => t.title === title)!.id;
    const conv = await control.chat(id("Taxes 2026"), "Which form is the HSA one?", "Form **8889**.\n\n| Form | What it is for | Due |\n|---|---|---|\n| 8889 | HSA contributions | April 15 |\n| 5498-SA | what the bank reports | May 31 |",
      { title: "Which documents the accountant needs", activity: [{ tool: "Read", detail: "notes/taxes.md" }] });
    const say = (kind: string, text: string) => control.post("/_test/agent_message", { conversation_id: conv.id, role: "notice", kind, text });
    await say("note", "Moved from Investing › Research to Investing › Taxes 2026");
    await say("compaction", "Compacted while idle · context 42% → 11%");
    await say("wake", "Woke after Claub restarted · continuation set 1:04 AM");
    await say("failure", "Agent stalled: no output for 22 minutes, so the turn was stopped");
    await control.continuation(conv.id, { set_at: now, due_at: now + 3600, after_restart: true });
    const { subagent } = await control.subagent(conv.id, "Audit the dependencies of the tax export", "List every outdated package in web/.", { model: "gemini-4-neon" });
    await control.subagentUpdate(subagent.id, { status: "completed", reply: "Three are outdated: **vite**, marked, preact." });
    await control.pinnedLinks(conv.id, [{ url: "https://example.com/a", title: "Design notes" }, { url: "https://example.com/b", title: "The pull request for the export" }]);
    await control.context(conv.id, 42, "claude-opus-5-5");

    const { defaultBrowserType: _, ...iphone } = devices["iPhone 13"];
    const context = await browser.newContext({ ...iphone, ...size, colorScheme: scheme, serviceWorkers: "block", permissions: ["microphone"] });
    const page = await context.newPage();
    const shot = async (name: string) => { await page.waitForTimeout(250); await page.screenshot({ path: join(dir, `${phone}-${name}-${scheme}.png`) }); };
    const press = async (...list: string[]) => { for (const k of list) await page.keyboard.press(k); };
    const dialog = page.getByRole("dialog");
    await page.goto("/");
    await expect(page.locator(".row.tree").first()).toBeVisible();
    await page.evaluate(() => document.fonts.ready);
    await shot("home-usage");

    await page.locator('[data-pane="home"] .row.two', { hasText: "Which documents the accountant" }).first().tap();
    await expect(page.locator(".subagentcard")).toBeVisible();
    await shot("notices");
    await control.background(conv.id, [{ id: "b1", description: "npm run dev -- --host 0.0.0.0 --port 5188", kind: "local_bash", started_at: now - 725 },
      { id: "b2", description: "Read the last hour of logs", kind: "local_agent", started_at: now - 30 }]);
    await control.background(conv.id, [{ id: "p1", description: "Phone call to Tony's Pizza", kind: "phone_call", started_at: now - 48, detail: "Order a large pepperoni for pickup at 6:30 under Alan; up to $30." }]);
    await control.backgroundView(conv.id, "p1", { status: "On the line · waiting for your answer", lines: [
      { speaker: "event", text: "Pressed 1", at: 6 },
      { speaker: "them", text: "Tony's Pizza, how can I help you?", at: 12 },
      { speaker: "agent", text: "Hi, I'm calling for Alan. Could I get a large pepperoni for pickup around six thirty?", at: 15 },
      { speaker: "them", text: "Sure. With the new prices that's thirty-four dollars, is that okay?", at: 24 },
      { speaker: "event", text: "Asked Alan: It's $34, not $30. Is that OK?", at: 28 }] });
    await page.locator(".bgtask", { hasText: "Tony's" }).tap();
    await expect(page.locator(".bglive .callline")).toHaveCount(3);
    await shot("phone-call-live");
    await control.background(conv.id, [{ id: "b1", description: "npm run dev -- --host 0.0.0.0 --port 5188", kind: "local_bash", started_at: now - 725 },
      { id: "b2", description: "Read the last hour of logs", kind: "local_agent", started_at: now - 30 }]);
    await control.secret(conv.id, "The deploy token for the release", "To push the release tag to the repository. The token needs the contents scope.");
    await expect(page.locator("[data-secret-dock]")).toBeVisible();
    await shot("docked");
    await page.locator(".subagentcard").tap();
    await expect(page.locator(".samsg").last()).toBeVisible();
    await shot("subagent");
    await dialog.getByRole("button", { name: "Close" }).tap();
    const { call } = await control.post("/_test/call", { conversation_id: conv.id });
    await expect(page.locator(".callbar")).toBeVisible();
    await shot("call-ringing");
    await page.locator(".callbar .answer").tap();
    await expect(page.locator(".callbar")).toHaveAttribute("data-call", "connected");
    await shot("call-running");
    await page.locator(".callbar .hangup").tap();
    await expect(page.locator(".callbar")).toHaveCount(0, { timeout: 8000 });
    void call;

    await page.getByTestId("model-info").tap();
    await expect(dialog).toBeVisible();
    await shot("model-effort");
    await dialog.getByRole("button", { name: "Done" }).tap();
    const item = async (name: string) => {
      await page.getByRole("button", { name: "Conversation menu" }).tap();
      await page.getByRole("menuitem", { name, exact: true }).tap();
      await expect(dialog).toBeVisible();
    };
    await item("Voice model and effort");
    await shot("voice-model");
    await press("Escape");
    await item("Rename");
    await shot("rename");
    await press("Escape");
    await item("Move to topic");
    await shot("move");
    await press("Escape");
    await page.getByRole("button", { name: "Back" }).tap();

    // the topic page and what opens from it
    const row = page.locator('[data-pane="home"] .row.tree.topic', { hasText: "Research" }).first();
    await row.scrollIntoViewIfNeeded();
    await longPress(page, row);
    await page.getByRole("menuitem", { name: "Details" }).tap();
    const pane = page.locator('[data-pane="topic"]');
    await expect(pane).toBeVisible();
    await shot("topic-page");
    await pane.locator("[data-scroller]").evaluate((el) => el.scrollTo(0, 9999));
    await shot("topic-page-end");
    for (const [name, file] of [["Instructions", "instructions"], ["Log", "topic-log"]]) {
      await pane.getByRole("button", { name: "Topic menu" }).tap();
      await page.getByRole("menuitem", { name, exact: true }).tap();
      await expect(dialog).toBeVisible();
      await shot(file);
      await press("Escape");
      await expect(dialog).toHaveCount(0);
    }
    await pane.getByRole("button", { name: "Topic menu" }).tap();
    await page.getByRole("menuitem", { name: "Settings", exact: true }).tap();
    await dialog.locator(".kv").last().scrollIntoViewIfNeeded();
    await shot("topic-settings-end");
    await press("Escape");
    await pane.getByRole("button", { name: "Back" }).tap();

    // Search's other lists
    await page.getByRole("button", { name: "Search (Space f)" }).tap();
    for (const [tab, file] of [["All conversations", "search-all"], ["What was said", "search-said"]]) {
      await page.getByRole("tab", { name: tab }).tap();
      await page.locator(".prompt input").fill("fund");
      await expect(page.locator(".pick").first()).toBeVisible();
      await shot(file);
    }
    await page.getByRole("button", { name: "Close" }).tap();

    // Ask, and where the router put it
    await page.getByRole("button", { name: "Ask" }).tap();
    await shot("ask");
    await control.route({ topic_id: seeded.chores, conversation_id: null, reason: "a household task" });
    await control.script(null, [{ outcome: "reply", text: "Added.", run_s: 0.2 }]);
    await dialog.locator("textarea").fill("We are almost out of dishwasher tablets");
    await dialog.getByRole("button", { name: "Send" }).tap();
    await expect(page.locator("[data-routed]")).toBeVisible();
    await shot("ask-routed");
    await context.close();
  });
}
