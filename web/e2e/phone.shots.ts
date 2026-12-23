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
