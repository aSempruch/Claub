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

  await page.locator("body").click({ position: { x: 5, y: 600 } });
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

  await page.locator("body").click({ position: { x: 5, y: 600 } });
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

// 2026-12-09: "sMedia Fa…" on a phone. On a narrow Home the title sits above the usage meter, and one too long
// for a line wraps onto a second instead of losing its end.
test("a long machine title is shown whole: above the meter on a phone, on two lines when it must", async ({ page }) => {
  await seedSmall();
  await control.machine("smedia-faculty", "sMedia Faculty");
  await control.machine("staging", "Faculty Staging Server");
  const shape = async () => {
    await page.evaluate(() => document.fonts.ready);
    return page.locator(".panehead h1.systemtitle .link").evaluate((t) => ({
      clipped: t.scrollWidth > t.clientWidth + 0.5 || t.scrollHeight > t.clientHeight + 0.5,
      lines: Math.round(t.getBoundingClientRect().height / parseFloat(getComputedStyle(t).lineHeight)),
    }));
  };
  // Past two lines it ends in an ellipsis: three words too long for 360px.
  for (const [width, height, lines, cut] of [[1500, 900, 1, false], [390, 844, 1, false], [360, 780, 2, true]] as const) {
    await page.setViewportSize({ width, height });
    await open(page, "/");
    await page.getByRole("tab", { name: "sMedia Faculty" }).click();
    expect(await shape(), `sMedia Faculty at ${width}px`).toEqual({ clipped: false, lines });
    await expect(page.locator(".pane.home .panehead .usage")).toBeVisible();
    await page.getByRole("tab", { name: "Faculty Staging Server" }).click();
    expect(await shape(), `Faculty Staging Server at ${width}px`).toEqual({ clipped: cut, lines: 2 });
  }
});

// 2026-12-09: the Agents tab lays its header out as a machine's does, so switching tabs does not move it.
test("on a narrow Home every tab stacks its title over the meter, with the header the same height", async ({ page }) => {
  await seedSmall();
  await control.machine("smedia-faculty", "sMedia Faculty");
  for (const [width, height] of [[1500, 900], [390, 844]]) {
    await page.setViewportSize({ width, height });
    await open(page, "/");
    const heads: Record<string, number> = {};
    for (const tab of ["Agents", "sMedia Faculty"]) {
      await page.getByRole("tab", { name: tab }).click();
      await page.evaluate(() => document.fonts.ready);
      const col = page.locator(".pane.home .panehead .titlecol");
      const [title, meter] = await Promise.all([col.locator("h1").boundingBox(), col.locator(".usage").boundingBox()]);
      expect(meter!.y, `${tab} at ${width}px: meter under the title`).toBeGreaterThanOrEqual(title!.y + title!.height - 0.5);
      expect(Math.abs(title!.x - meter!.x), `${tab} at ${width}px: one left edge`).toBeLessThan(1);
      heads[tab] = (await page.locator(".pane.home .panehead").boundingBox())!.height;
    }
    expect(heads["Agents"], `header heights at ${width}px`).toBeCloseTo(heads["sMedia Faculty"], 0);
  }
});
