import { expect, test } from "@playwright/test";
import { control, keys, open, row, seedSmall } from "./helpers.ts";

// Machines (2.15): a machine's topic tree lives behind its own top tab.
test("a machine has its own tab; the agents' Home leaves it out; Space m and Shift-H/L switch; opening it follows", async ({ page }) => {
  const s = await seedSmall();
  const play = await control.machine("playground", "Playground");
  const claub = await control.post("/topics", { parent_id: play.id, title: "Claub" });
  const vm = await control.chat(claub.id, "Deploy it", "Deployed.", { title: "Deploy it" });

  await open(page, "/");
  const tabs = page.getByRole("tablist", { name: "Mode" });
  await expect(tabs.getByRole("tab", { name: "Agents" })).toHaveAttribute("aria-selected", "true");
  await expect(row(page, "home", "Main")).toBeVisible();
  await expect(row(page, "home", "Playground")).toHaveCount(0);
  await expect(row(page, "home", "Claub")).toHaveCount(0);

  await tabs.getByRole("tab", { name: "Playground" }).click();
  await expect(page.locator(".shell")).toHaveClass(/system/);
  await expect(row(page, "home", "Claub")).toBeVisible();
  await expect(row(page, "home", "Main")).toHaveCount(0);
  await expect(page.locator(".panehead h1.systemtitle")).toHaveText("Playground");

  // The tab names the machine, so paths start under its top-level topic.
  const recent = page.locator('[data-pane="home"] .row[data-key^="rec:"]', { hasText: "Deploy it" });
  await expect(recent).toContainText("Claub");
  await expect(recent).not.toContainText("Playground");

  await page.locator("body").click({ position: { x: 5, y: 300 } });
  await keys(page, "Space", "m");
  await expect(tabs.getByRole("tab", { name: "Agents" })).toHaveAttribute("aria-selected", "true");

  // Shift-L and Shift-H open the right and the left tab, like buffers in his editor.
  await keys(page, "Shift+L");
  await expect(tabs.getByRole("tab", { name: "Playground" })).toHaveAttribute("aria-selected", "true");
  await keys(page, "Shift+L");
  await expect(tabs.getByRole("tab", { name: "Playground" })).toHaveAttribute("aria-selected", "true");
  await keys(page, "Shift+H");
  await expect(tabs.getByRole("tab", { name: "Agents" })).toHaveAttribute("aria-selected", "true");

  // Opening a conversation of system mode (a link, a push, search) switches Home to it.
  await page.goto("about:blank");
  await open(page, `/#/c/${vm.id}`);
  await expect(tabs.getByRole("tab", { name: "Playground" })).toHaveAttribute("aria-selected", "true");
  await page.goto("about:blank");
  await open(page, `/#/c/${s.plan.id}`);
  await expect(tabs.getByRole("tab", { name: "Agents" })).toHaveAttribute("aria-selected", "true");
});

test("each machine has its own tab; Shift-L walks them in order and a conversation opens its machine's", async ({ page }) => {
  await seedSmall();
  const play = await control.machine("playground", "Playground");
  const smf = await control.machine("smedia-faculty", "sMedia Faculty");
  const app = await control.post("/topics", { parent_id: smf.id, title: "App" });
  const chat = await control.chat(app.id, "Ship SMF-54", "Shipped.", { title: "Ship SMF-54" });
  await control.post("/topics", { parent_id: play.id, title: "Claub" });

  await open(page, "/");
  const tabs = page.getByRole("tablist", { name: "Mode" });
  await expect(tabs.getByRole("tab")).toHaveText(["Agents", "Playground", "sMedia Faculty"]);
  await tabs.getByRole("tab", { name: "sMedia Faculty" }).click();
  await expect(page.locator(".panehead h1.systemtitle")).toHaveText("sMedia Faculty");
  await expect(row(page, "home", "App")).toBeVisible();
  await expect(row(page, "home", "Claub")).toHaveCount(0);

  await page.locator("body").click({ position: { x: 5, y: 300 } });
  await keys(page, "Shift+H");
  await expect(tabs.getByRole("tab", { name: "Playground" })).toHaveAttribute("aria-selected", "true");
  await keys(page, "Shift+L");
  await expect(tabs.getByRole("tab", { name: "sMedia Faculty" })).toHaveAttribute("aria-selected", "true");
  await keys(page, "Space", "m");
  await expect(tabs.getByRole("tab", { name: "Agents" })).toHaveAttribute("aria-selected", "true");

  await page.goto("about:blank");
  await open(page, `/#/c/${chat.id}`);
  await expect(tabs.getByRole("tab", { name: "sMedia Faculty" })).toHaveAttribute("aria-selected", "true");
});

test("without a machine there are no tabs", async ({ page }) => {
  await seedSmall();
  await open(page, "/");
  await expect(page.getByRole("tablist", { name: "Mode" })).toHaveCount(0);
});

// 2026-12-02: the system tab's long monospace title pushed Home's settings button out into the conversation's header.
test("Home's header fits its pane in every tab, on a wide window and on a phone", async ({ page }) => {
  await seedSmall();
  await control.machine("playground", "Playground");
  await control.machine("smedia-faculty", "sMedia Faculty");
  for (const [width, height] of [[1500, 900], [390, 844], [360, 780]]) {
    await page.setViewportSize({ width, height });
    await open(page, "/");
    // The tab bar fits too, three tabs on a phone.
    const bar = page.getByRole("tablist", { name: "Mode" });
    expect(await bar.evaluate((b) => b.scrollWidth <= b.clientWidth + 0.5), `tabs at ${width}px`).toBe(true);
    for (const tab of ["Agents", "Playground", "sMedia Faculty"]) {
      await page.getByRole("tab", { name: tab }).click();
      const head = page.locator(".pane.home .panehead");
      const fit = await head.evaluate((h) => h.scrollWidth <= h.clientWidth
        && [...h.children].every((c) => c.getBoundingClientRect().right <= h.getBoundingClientRect().right + 0.5));
      expect(fit, `${tab} at ${width}px`).toBe(true);
      await expect(head.getByRole("button", { name: tab === "Agents" ? "Ask" : "New" })).toBeVisible();
    }
  }
});
