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
  // A conversation waiting on Alan badges its tab while that tab is open too, so opening a tab never changes its width (2026-12-21).
  await control.post(`/conversations/${vm.id}/unread`);
  const playBadge = tabs.getByRole("tab", { name: "Playground" }).locator(".count, .dot");
  await expect(playBadge).toHaveCount(1);

  await tabs.getByRole("tab", { name: "Playground" }).click();
  await expect(playBadge).toHaveCount(1);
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

// Alan, 2026-12-21: the tabs' order is his, the same on every client (Settings.tab_order, 2.45).
test("the tabs reorder by dragging one onto another or in Settings, kept on the server", async ({ page }) => {
  await seedSmall();
  await control.machine("playground", "Playground");
  await control.machine("smedia-faculty", "sMedia Faculty");
  await open(page, "/");
  const tabs = page.getByRole("tablist", { name: "Mode" });
  await expect(tabs.getByRole("tab")).toHaveText(["Agents", "Playground", "sMedia Faculty"]);

  // drag sMedia Faculty onto Agents' left half: it goes first
  await tabs.getByRole("tab", { name: "sMedia Faculty" }).dragTo(tabs.getByRole("tab", { name: "Agents" }), { targetPosition: { x: 3, y: 10 } });
  await expect(tabs.getByRole("tab")).toHaveText(["sMedia Faculty", "Agents", "Playground"]);
  expect((await control.get("/settings")).tab_order).toEqual(["smedia-faculty", "agents", "playground"]);

  // Settings moves one at a time
  await keys(page, "Escape");
  await page.locator("body").click({ position: { x: 5, y: 600 } });
  await keys(page, "Space", "u", "s");
  await page.getByRole("button", { name: "Move playground left" }).click();
  await expect(tabs.getByRole("tab")).toHaveText(["sMedia Faculty", "Playground", "Agents"]);

  // another client's order arrives with the feed
  await control.patch("/settings", { tab_order: ["agents", "playground"] });
  await expect(tabs.getByRole("tab")).toHaveText(["Agents", "Playground", "sMedia Faculty"]);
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
    // The tab strip fits too, three tabs and the usage meter on a phone (the tabs scroll sideways if they must).
    const strip = page.locator("nav.modetabs");
    expect(await strip.evaluate((b) => b.scrollWidth <= b.clientWidth + 0.5
      && [...b.children].every((c) => c.getBoundingClientRect().right <= b.getBoundingClientRect().right + 0.5)), `tab strip at ${width}px`).toBe(true);
    await expect(strip.locator(".usage")).toBeVisible();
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
    await expect(page.locator(".pane.home .panehead .usage")).toHaveCount(0);
    await page.getByRole("tab", { name: "Faculty Staging Server" }).click();
    expect(await shape(), `Faculty Staging Server at ${width}px`).toEqual({ clipped: cut, lines: 2 });
  }
});

// 2026-12-09: switching tabs does not move Home's header. 2026-12-13: the usage meter is in the tab strip, not
// the header, each provider's windows stacked as in the Android app; at its right end (wide 2026-12-15, phone 2026-12-17).
test("with tabs the meter is in the tab strip, stacked, and every tab's header is the same height", async ({ page }) => {
  await seedSmall();
  await control.machine("smedia-faculty", "sMedia Faculty");
  const now = Date.now() / 1000;
  const five = { utilization: 0.02, resets_at: now + 4.6 * 3600 + 30 }, week = { utilization: 0.58, resets_at: now + 5.2 * 86400 };
  await control.usage(five, week, {
    claude: { label: "Claude", five_hour: five, seven_day: week, observed_at: now },
    codex: { label: "Codex", five_hour: { utilization: 0.02, resets_at: now + 1800 }, seven_day: week, observed_at: now },
  });
  for (const [width, height] of [[1500, 900], [390, 844]]) {
    await page.setViewportSize({ width, height });
    await open(page, "/");
    const meter = page.locator("nav.modetabs > .usage");
    await expect(meter.locator(".usagegroup")).toHaveCount(2);
    await expect(page.locator(".pane.home .usage")).toHaveCount(0);
    const [a, b] = await meter.locator(".usagegroup").all();
    const [ga, gb] = [(await a.boundingBox())!, (await b.boundingBox())!];
    expect(gb.x, `providers side by side at ${width}px`).toBeGreaterThanOrEqual(ga.x + ga.width - 0.5);
    const [w1, w2] = await a.locator(".usagewin").all();
    const [b1, b2] = [(await w1.boundingBox())!, (await w2.boundingBox())!];
    expect(b2.y, `windows stacked at ${width}px`).toBeGreaterThanOrEqual(b1.y + b1.height - 0.5);
    // 2026-12-22: the time, the bar and the percentage each keep a column, whatever the text ("4h36m" over "5d4h")
    for (const group of [a, b]) for (const part of [".usagelabel", ".usagebar", ".usagepct"]) {
      const ends = await group.locator(part).evaluateAll((els) => els.map((el) => { const r = el.getBoundingClientRect(); return [Math.round(r.left), Math.round(r.right)]; }));
      expect(ends[1], `${part} in one column at ${width}px`).toEqual(ends[0]);
    }
    const strip = (await page.locator("nav.modetabs").boundingBox())!;
    const m = (await meter.boundingBox())!;
    // 2026-12-15: the meter sits at the strip's right end, the tabs at its left; on a phone too since 2026-12-17.
    const lastTab = (await page.getByRole("tab", { name: "sMedia Faculty" }).boundingBox())!;
    expect(m.x, `meter right of the tabs at ${width}px`).toBeGreaterThanOrEqual(lastTab.x + lastTab.width - 0.5);
    expect(strip.x + strip.width - (m.x + m.width), `meter at the strip's right end at ${width}px`).toBeLessThanOrEqual(16);
    expect((await page.getByRole("tab", { name: "Agents" }).boundingBox())!.x - strip.x, `tabs at the left at ${width}px`).toBeLessThanOrEqual(16);
    expect(m.y >= strip.y - 0.5 && m.y + m.height <= strip.y + strip.height + 0.5, `meter inside the strip at ${width}px`).toBe(true);
    const heads: Record<string, number> = {};
    for (const tab of ["Agents", "sMedia Faculty"]) {
      await page.getByRole("tab", { name: tab }).click();
      await page.evaluate(() => document.fonts.ready);
      heads[tab] = (await page.locator(".pane.home .panehead").boundingBox())!.height;
    }
    expect(heads["Agents"], `header heights at ${width}px`).toBeCloseTo(heads["sMedia Faculty"], 0);
  }
});

// 2026-12-19: Find lists the open tab's matches first; each other tab's follow under its name, dimmer.
// Enter on a found topic starts a conversation in it.
test("the pickers put the open tab's matches first and the other tabs' in their own section", async ({ page }) => {
  const s = await seedSmall();
  const play = await control.machine("playground", "Playground");
  const deploys = await control.post("/topics", { parent_id: play.id, title: "Main deploys" });
  await control.chat(deploys.id, "Plan the deploy", "Planned.", { title: "Plan the deploy" });
  expect(s.plan.id).toBeTruthy();

  await open(page, "/");
  await page.locator("body").click({ position: { x: 5, y: 600 } });
  const picks = page.locator(".picker .results");
  await keys(page, "Space", "f", "f");
  await page.keyboard.type("main");
  await expect(picks.locator(".pick").first()).toContainText("Main");
  await expect(picks.locator(".pick").first()).not.toHaveClass(/elsewhere/);
  await expect(picks.locator(".picksection")).toHaveText("Playground"); // the other tab, by name
  await expect(picks.locator(".picksection + .pick")).toContainText("Main deploys");
  await expect(picks.locator(".pick.elsewhere")).toContainText("Main deploys");

  // conversations too: Live lists the agents' "Plan the week" before the machine's "Plan the deploy"
  await keys(page, "Tab");
  await page.keyboard.type("plan");
  await expect(picks.locator(".pick").first()).toContainText("Plan the week");
  await expect(picks.locator(".pick.elsewhere")).toContainText("Plan the deploy");

  // from the machine's tab it is the other way round, and Enter on a topic starts a conversation there
  await keys(page, "Escape", "Shift+L");
  await keys(page, "Space", "f", "f");
  await page.keyboard.type("main");
  await expect(picks.locator(".pick").first()).toContainText("Main deploys");
  await expect(picks.locator(".pick.elsewhere")).toContainText("Main");
  await expect(picks.locator(".picksection")).toHaveText("Agents");
  await keys(page, "Enter");
  await expect(page.locator(".convhead h2")).toHaveText("New conversation");
  await expect(page.locator(".convhead")).toContainText("Main deploys");
});

// Alan, 2026-12-21: each machine is its own colour (its top-level topic's) and shows its topic's icon (2.44).
test("a machine's tab and title take its topic's colour and icon", async ({ page }) => {
  await seedSmall();
  const play = await control.machine("playground", "Playground");
  await control.patch(`/topics/${play.id}`, { settings: { color: "pink", icon: "flask" } });
  await open(page, "/");
  const tab = page.getByRole("tablist", { name: "Mode" }).getByRole("tab", { name: "Playground" });
  await expect(tab.locator("svg path")).toHaveAttribute("d", /^M/);
  await tab.click();
  const accent = await tab.evaluate((el) => getComputedStyle(el).borderBottomColor);
  const pink = await page.evaluate(() => { const d = document.createElement("i"); d.style.color = "var(--tc-pink)"; document.body.append(d); const c = getComputedStyle(d).color; d.remove(); return c; });
  expect(accent).toBe(pink);
  await expect(page.locator(".panehead h1.systemtitle .link")).toHaveCSS("color", pink);
  await expect(page.locator(".panehead h1.systemtitle svg.mdi, .panehead h1.systemtitle svg")).toHaveCount(1);
});
