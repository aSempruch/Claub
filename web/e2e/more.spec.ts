import { expect, test } from "@playwright/test";
import { control, keys, open, row, seedSmall } from "./helpers.ts";

test("everything is reachable with the mouse: fold, open, the row menu, a reminder's actions", async ({ page }) => {
  const s = await seedSmall();
  await control.post("/_test/reminder", { topic_id: s.id("Shopping"), text: "Order the drill today", step: "nag" });
  await open(page);
  const home = page.locator('[data-pane="home"]');

  const topicPane = page.locator('[data-pane="topic"]');
  const head = topicPane.locator(".panehead h2");
  const treeTopic = (pane: typeof home, title: string) => pane.locator(".row.tree.topic", { hasText: title });

  // an arrow unfolds in place and never navigates; a topic with nothing below it has no arrow
  await expect(row(page, "home", "Roth IRA")).toHaveCount(0);
  await expect(treeTopic(home, "Research").locator("button.arrow")).toHaveCount(0);
  await treeTopic(home, "Investing").locator("button.arrow").click();
  await expect(row(page, "home", "Roth IRA")).toBeVisible();
  await expect(topicPane).toHaveCount(0);
  // the title folds and unfolds in place too: there is no topic screen, only the one sidebar
  await treeTopic(home, "Investing").locator(".title").click();
  await expect(row(page, "home", "Roth IRA")).toHaveCount(0);
  await treeTopic(home, "Investing").locator(".title").click();
  await expect(row(page, "home", "Roth IRA")).toBeVisible();
  await expect(topicPane).toHaveCount(0);
  const nested = home.locator(".row.tree.conv", { hasText: "Compare index funds" });
  await expect(nested).toHaveCount(0);
  await treeTopic(home, "Roth IRA").locator(".title").click();
  await expect(nested).toBeVisible();
  await expect(nested.locator(".guide")).toHaveCount(2); // one guide line per topic it is under
  // the plus beside a topic's title starts a conversation there
  await treeTopic(home, "Taxes").getByRole("button", { name: "New conversation in Taxes" }).click();
  await expect(page.locator(".convhead h2")).toHaveText("New conversation");
  await expect(page.locator("#message-box")).toBeFocused();
  await nested.click();
  await expect(page.locator(".convhead h2")).toHaveText("Compare index funds");
  // the topic menu's Details shows the topic beside the tree, in place of the conversation
  await treeTopic(home, "Investing").click({ button: "right" });
  await page.getByRole("menuitem", { name: "Details", exact: true }).click();
  await expect(head).toHaveText("Investing");
  await expect(treeTopic(topicPane, "Roth IRA").locator("button.arrow")).toHaveAttribute("aria-expanded", "false");
  await expect(treeTopic(topicPane, "Taxes").locator("button.arrow")).toHaveCount(0);
  await topicPane.getByRole("button", { name: "Close the details" }).click();
  await expect(topicPane).toHaveCount(0);
  await expect(page.locator(".convhead h2")).toHaveText("Compare index funds");
  // the fold state is this device's: it is still unfolded after a reload
  await page.reload();
  await expect(row(page, "home", "Roth IRA")).toBeVisible();

  // the conversation's menu: Rename
  await page.getByRole("button", { name: "Conversation menu" }).click();
  await page.getByRole("menuitem", { name: "Rename" }).click();
  await page.getByRole("dialog", { name: "Rename the conversation" }).locator("input").fill("Funds for the Roth");
  await page.getByRole("button", { name: "Rename", exact: true }).click();
  await expect(page.locator(".convhead h2")).toHaveText("Funds for the Roth");
  await expect(row(page, "home", "Funds for the Roth")).toBeVisible();

  // a right-click on a topic row: New child topic
  await home.locator(".row.tree.topic", { hasText: "Shopping" }).click({ button: "right" });
  await page.getByRole("menuitem", { name: "New child topic" }).click();
  await page.getByRole("dialog").locator("input").fill("Tools");
  await page.keyboard.press("Enter");
  await expect(home.locator(".row.tree.topic", { hasText: "Tools" })).toBeVisible();

  // the reminder card's own button
  await home.locator(".row.card").getByRole("button", { name: "Done" }).click();
  await expect(home.locator(".row.card")).toHaveCount(0);
  await expect(home.locator(".section", { hasText: "Recent" })).toHaveCount(1); // still recent, no longer a card

  // the which-key menu can be clicked through too
  await page.getByRole("button", { name: "keys" }).click();
  await expect(page.getByRole("dialog", { name: "Every key" })).toBeVisible();
  await page.keyboard.type("show or hide closed");
  await expect(page.locator(".pick.on kbd")).toHaveText("Space tc");
  await page.keyboard.press("Escape");
});

test("the call under way is marked, not the last one made, which waits for it", async ({ page }) => {
  const s = await seedSmall();
  await open(page, `/#/c/${s.plan.id}`);
  await expect(row(page, "conv", "Monday: dentist")).toBeVisible();
  await control.script(s.plan.id, [{ outcome: "reply", text: "ok", run_s: 16, activity: [
    { tool: "Read", detail: "notes/index.md" }, { tool: "Bash", detail: "python3 slow.py" },
    { tool: "Grep", detail: "trailer", queued: true }, { tool: "list_schedules", queued: true }] }]);
  await keys(page, "i");
  await page.keyboard.type("look it up");
  await keys(page, "Enter", "Escape");
  const live = page.locator("[data-live]");
  await expect(live.locator(".liveitem")).toHaveCount(4, { timeout: 15000 });
  await expect(live.locator(".liveitem.now")).toHaveText("Bashpython3 slow.py");
  await expect(live.locator(".liveitem.waiting b")).toHaveText(["Grep", "list_schedules"]);
  await expect(live.locator("[data-frontier]")).toHaveCount(0);
  if (process.env.SHOT_WAITING) await live.screenshot({ path: process.env.SHOT_WAITING });
});

test("a running turn shows its activity and can be stopped; a reply is drawn as Markdown and marked read", async ({ page }) => {
  const s = await seedSmall();
  await open(page, `/#/c/${s.plan.id}`);
  await expect(row(page, "conv", "Monday: dentist")).toBeVisible();

  await control.script(s.plan.id, [
    { outcome: "reply", text: "never said", run_s: 10, activity: [{ say: "Searching first." }, { tool: "WebSearch", detail: "dentists near me" }, { tool: "Bash", detail: "docker ps", remote: "homelab" }, { say: "Checking your notes." }, { tool: "Read", detail: "notes/health.md" }] },
    { outcome: "reply", text: "Here you go:\n\n```python\nprint('hello')\n```\n\n- one\n- **two**", run_s: 0.05 },
  ]);
  await keys(page, "i");
  await page.keyboard.type("find me a dentist");
  await keys(page, "Enter", "Escape");
  const live = page.locator("[data-live]");
  await expect(live).toHaveAttribute("role", "status");
  await expect(live).toHaveAttribute("aria-label", /^working/);
  await expect(live).toHaveAttribute("data-run", "working");
  await expect(live.locator(".liveitem")).toHaveText(["WebSearchdentists near me", "Bashhomelabdocker ps", "Readnotes/health.md"]);
  // a remote-workspace call (2.28) is its built-in tool with the workspace as a badge
  await expect(live.locator(".step-remote")).toHaveText("homelab");
  if (process.env.SHOT) await live.screenshot({ path: process.env.SHOT });
  // narration reads as plain text, no bullet; only the latest is in full text colour
  await expect(live.locator(".step-narration")).toHaveText(["Searching first.", "Checking your notes."]);
  await expect(live.locator(".step-narration.latest")).toHaveText("Checking your notes.");
  // no bottom aurora glow; active tool carries the live spinning node and shimmer, composer shows the edge beam
  await expect(page.locator('[data-pane="conv"] .aurora')).toHaveCount(0);
  await expect(page.locator('[data-pane="conv"] .composer')).toHaveAttribute("data-beam", "working");
  await expect(live.locator(".liveitem.now")).toHaveCount(1);
  await expect(live.locator(".liveitem.now b.shimmer")).toHaveText("Read");
  // a click expands a step: its name on top, its detail on the line below rather than in a column beside it
  const first = live.locator(".liveitem").first();
  await first.click();
  await expect(first).toHaveClass(/whole/);
  const name = await first.locator("b").boundingBox();
  const detail = await first.locator(".step-detail").boundingBox();
  expect(detail!.y).toBeGreaterThanOrEqual(name!.y + name!.height - 1);
  expect(detail!.x).toBeLessThan(name!.x + name!.width);
  await expect(live.locator(".chip")).toHaveCount(0);
  await expect(page.locator(".convhead .chip")).toHaveCount(0);
  await expect(page.locator('[data-pane="home"] .row[data-key^="rec:"] .meta', { hasText: "working" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Stop" })).toBeVisible();

  await keys(page, "Control+c");
  await expect(live).toHaveCount(0);
  await expect(page.locator('[data-pane="conv"] .composer')).toHaveAttribute("data-beam", "idle");
  await expect(page.locator('[data-pane="home"] .row[data-key^="rec:"] .meta', { hasText: "working" })).toHaveCount(0);
  await expect(row(page, "conv", "never said")).toHaveCount(0);

  await keys(page, "a");
  await page.keyboard.type("show me code");
  await keys(page, "Enter", "Escape");
  const reply = page.locator('[data-pane="conv"] .row.msg.agent').last();
  await expect(reply.locator("pre code")).toHaveText("print('hello')\n");
  await expect(reply.locator("li strong")).toHaveText("two");
  await expect(reply.locator(".activity .fold")).toContainText("1 steps"); // the turn's activity, folded under its reply
  // on screen means read: the server's mark moves to the newest message
  await expect.poll(async () => {
    const c = await control.get(`/conversations/${s.plan.id}`);
    return c.read_through === c.last_message.id && c.unread === 0;
  }).toBe(true);
});

test("pages back through a long conversation and steps through what needs him", async ({ page }) => {
  const s = await seedSmall();
  await control.post("/_test/agent_message", { conversation_id: s.funds.id, text: "Note", count: 130 });
  const drill = await control.chat(s.id("Shopping"), "Which drill?", "The DeWalt.", { title: "Which drill", read: false });
  await open(page);

  // ]n: the next conversation that needs him; ; repeats it
  await keys(page, "]", "n");
  const first = await page.locator(".convhead h2").innerText();
  await keys(page, ";");
  const second = await page.locator(".convhead h2").innerText();
  expect(new Set([first, second])).toEqual(new Set(["Which drill", "Compare index funds"]));
  await expect.poll(async () => (await control.get(`/conversations/${drill.id}`)).unread).toBe(0);

  // the long one: the newest page first, earlier pages on gg
  await page.goto(`/#/c/${s.funds.id}`);
  await page.reload();
  const messages = page.locator('[data-pane="conv"] .row.msg');
  await expect(messages).toHaveCount(50);
  await expect(messages.last()).toContainText("Note 130");
  await expect(row(page, "conv", "Earlier messages")).toBeVisible();
  const box = page.locator('[data-pane="conv"] [data-scroller]');
  const top = () => box.evaluate((el) => el.scrollTop);
  const fromEnd = () => box.evaluate((el) => el.scrollHeight - el.scrollTop - el.clientHeight);
  await keys(page, "g", "g");
  await expect(messages).toHaveCount(100);
  await keys(page, "g", "g");
  await expect(messages).toHaveCount(132);
  await expect(row(page, "conv", "Earlier messages")).toHaveCount(0);
  await keys(page, "g", "g");
  await expect.poll(top).toBe(0);
  await expect(row(page, "conv", "Compare index funds")).toBeInViewport();
  await keys(page, "G");
  await expect.poll(fromEnd).toBeLessThan(2);
  await expect(row(page, "conv", "Note 130")).toBeInViewport();

  // j and k scroll the messages smoothly; no message is ever selected
  const end = await top();
  await keys(page, "k");
  await expect.poll(top).toBe(end - 64);
  await keys(page, "3", "k");
  await expect.poll(top).toBe(end - 4 * 64);
  await keys(page, "j", "j");
  await expect.poll(top).toBe(end - 2 * 64);
  await keys(page, "Control+u");
  await expect.poll(top).toBeLessThan(end - 2 * 64 - 100);
  // held, k scrolls at a steady speed (its auto-repeat ignored) and stops when it is let go
  const before = await top();
  await page.keyboard.down("k");
  for (let i = 0; i < 8; i++) {
    await page.waitForTimeout(60);
    await page.keyboard.down("k"); // what the keyboard's auto-repeat sends
  }
  await page.waitForTimeout(100);
  const mid = await top();
  await page.keyboard.up("k");
  const released = await top();
  expect(before - mid).toBeGreaterThan(300);
  expect(before - mid).toBeLessThan(900);
  await page.waitForTimeout(250);
  expect(Math.abs((await top()) - released)).toBeLessThan(20); // done when let go
  await messages.nth(80).click();
  await expect(page.locator('[data-pane="conv"] .row.cursor, [data-pane="conv"] .row.active, [data-pane="conv"] [aria-selected="true"]')).toHaveCount(0);

  // Space Space: unread again, and it stays unread while it is still on screen
  await keys(page, "Space", "Space");
  await expect.poll(async () => (await control.get(`/conversations/${s.funds.id}`)).unread).toBeGreaterThan(0);
  await page.waitForTimeout(300);
  expect((await control.get(`/conversations/${s.funds.id}`)).unread).toBeGreaterThan(0);
});

test("messages keep their size: the time is always shown, the cursor and the mouse change nothing", async ({ page }) => {
  const s = await seedSmall();
  for (const width of [1440, 412]) {
    await page.setViewportSize({ width, height: 900 });
    // A fresh load per width, from a blank page: a reload right after `goto` cut the first load off half way.
    await page.goto("about:blank");
    await open(page, `/#/c/${s.plan.id}`);
    const messages = page.locator('[data-pane="conv"] .row.msg');
    await expect(messages).toHaveCount(2);
    const sizes = () => messages.evaluateAll((els) => els.map((e) => Math.round(e.getBoundingClientRect().height)));
    await expect(messages.locator(".when")).toHaveCount(2);
    for (const w of await messages.locator(".when").all()) await expect(w).toBeVisible();
    // Settled first: the load's layout can still be landing.
    let before = await sizes();
    await expect.poll(async () => { const now = await sizes(); const same = JSON.stringify(now) === JSON.stringify(before); before = now; return same; }).toBe(true);
    await messages.first().hover();
    expect(await sizes()).toEqual(before);
    await messages.last().hover();
    await keys(page, "k");
    expect(await sizes()).toEqual(before);
    await keys(page, "j");
    expect(await sizes()).toEqual(before);
  }
});

test("an agent's long report is folded under its summary until opened", async ({ page }) => {
  const s = await seedSmall();
  await control.post("/_test/agent_message", {
    conversation_id: s.funds.id, text: "## What changed\n- The fund list is sorted by fee.", summary: "Sorted; nothing needed from you.",
  });
  await open(page, `/#/c/${s.funds.id}`);
  const reply = page.locator('[data-pane="conv"] .row.msg', { hasText: "Sorted; nothing needed from you." });
  await expect(reply).toBeVisible();
  await expect(reply.locator(".report")).toHaveCount(0);
  await expect(reply).not.toContainText("sorted by fee");

  await reply.getByRole("button", { name: "Full report" }).click();
  await expect(reply.locator(".report")).toContainText("The fund list is sorted by fee.");
  await expect(reply.getByRole("button", { name: "Hide the full report" })).toHaveAttribute("aria-expanded", "true");

  await reply.locator(".summary").click();
  await expect(reply.locator(".report")).toHaveCount(0);
});

test("at the end, the thread follows a running turn as it grows; scrolled up, it stays put until Alan sends", async ({ page }) => {
  await page.setViewportSize({ width: 900, height: 520 });
  const s = await seedSmall();
  const long = Array.from({ length: 12 }, (_, i) => `Line ${i + 1} of a long answer.`).join("\n\n");
  for (let i = 0; i < 3; i++) await control.say(s.plan.id, `question ${i}`, long);
  await open(page, `/#/c/${s.plan.id}`);
  const box = page.locator('[data-pane="conv"] [data-scroller]');
  const gap = () => box.evaluate((el) => el.scrollHeight - el.scrollTop - el.clientHeight);
  await expect.poll(gap).toBeLessThan(2);

  const steps = Array.from({ length: 14 }, (_, i) => ({ tool: "Read", detail: `notes/file-${i}.md` }));
  await control.script(s.plan.id, [
    { outcome: "reply", text: long, run_s: 6, activity: steps },
    { outcome: "reply", text: "short", run_s: 0.5 },
  ]);
  await keys(page, "i");
  await page.keyboard.type("go");
  await keys(page, "Enter", "Escape");
  const live = page.locator("[data-live]");
  await expect(live).toBeVisible();
  // the steps and then the reply arrive while the view is at the end: it stays there
  await expect.poll(() => live.locator(".liveitem").count()).toBeGreaterThanOrEqual(2);
  await expect.poll(gap).toBeLessThan(2);
  await expect(live).toContainText("Line 3 of", { timeout: 15000 });
  await expect.poll(gap).toBeLessThan(2);
  await expect(live).toHaveCount(0, { timeout: 15000 });
  await expect.poll(gap).toBeLessThan(2);

  // scrolled up, new content does not pull the view down
  await box.evaluate((el) => { el.scrollTop = 0; el.dispatchEvent(new Event("scroll")); });
  await control.say(s.plan.id, "from elsewhere", long);
  await expect(page.locator('[data-pane="conv"] .row.msg', { hasText: "from elsewhere" })).toHaveCount(1);
  expect(await box.evaluate((el) => el.scrollTop)).toBe(0);
  // sending a message brings it back to the end
  await keys(page, "i");
  await page.keyboard.type("and now");
  await keys(page, "Enter", "Escape");
  await expect.poll(gap).toBeLessThan(2);
});

test("a message sent into a running turn is held at its end until the agent reads it, then drawn among its steps", async ({ page }) => {
  const s = await seedSmall();
  await open(page, `/#/c/${s.plan.id}`);
  await expect(row(page, "conv", "Monday: dentist")).toBeVisible();
  await control.script(s.plan.id, [
    { outcome: "reply", text: "Booked Thursday.", run_s: 16, activity: [{ say: "Searching first." }, { tool: "WebSearch", detail: "dentists near me" }, { say: "Checking your calendar." }, { tool: "Read", detail: "calendar/week.md" }] },
  ]);
  await keys(page, "i");
  await page.keyboard.type("find me a dentist");
  await keys(page, "Enter");
  const live = page.locator("[data-live]");
  await expect(live.locator(".liveitem")).toHaveText(["WebSearchdentists near me"]);
  await page.keyboard.type("only Thursday works");
  await keys(page, "Enter", "Escape");
  const steer = live.locator("[data-steer]");
  await expect(steer.locator(".bubble")).toHaveText("only Thursday works");
  await expect(row(page, "conv", "only Thursday works")).toHaveCount(0); // not under the first message
  // not read yet: under everything the turn shows
  await expect(live.locator("> [data-held]:last-child")).toContainText("not read yet");
  await expect(live.locator(".steps [data-steer]")).toHaveCount(0);
  await page.screenshot({ path: "test-results/steer-held.png" });
  await expect(live.locator(".liveitem")).toHaveCount(2);
  await expect(live.locator("[data-held]")).toHaveCount(0);
  // after the step it was read on, before the ones that followed
  const order = await live.locator(".steps > *").evaluateAll((els) => els.map((e) => e.hasAttribute("data-steer") ? "steer" : e.classList.contains("liveitem") ? "tool" : "say"));
  expect(order).toEqual(["say", "tool", "steer", "say", "tool"]);
  await page.screenshot({ path: "test-results/steer-live.png" });

  // once the turn is done its steps fold away and the message is in the thread again; unfolded, the steps show it too
  const reply = page.locator('[data-pane="conv"] .row.msg.agent').last();
  await expect(reply).toContainText("Booked Thursday.", { timeout: 20000 });
  await expect(row(page, "conv", "only Thursday works")).toHaveCount(1);
  await reply.locator(".activity .fold").click();
  await expect(reply.locator(".activity [data-steer] .bubble")).toHaveText("only Thursday works");
  await page.screenshot({ path: "test-results/steer-done.png" });
});

test("a picture sent into a running turn shows among its steps", async ({ page }) => {
  const s = await seedSmall();
  await open(page, `/#/c/${s.plan.id}`);
  await control.script(s.plan.id, [
    { outcome: "reply", text: "Seen it.", run_s: 16, activity: [{ say: "Looking." }, { tool: "Read", detail: "notes.md" }, { say: "Still looking." }] },
  ]);
  await keys(page, "i");
  await page.keyboard.type("look at this");
  await keys(page, "Enter");
  const live = page.locator("[data-live]");
  await expect(live.locator(".liveitem")).toHaveCount(1);
  const png = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFBQIAX8jx0gAAAABJRU5ErkJggg==", "base64");
  await page.getByTestId("attach-input").setInputFiles([{ name: "layout.png", mimeType: "image/png", buffer: png }]);
  await expect(page.getByLabel("Files to send").locator(".pickedfile.ready")).toHaveCount(1);
  await page.getByRole("button", { name: "Send" }).click();
  const steer = live.locator("[data-steer]");
  await expect(steer.getByRole("button", { name: "layout.png" }).locator("img")).toBeVisible();
  await expect(steer.locator(".bubble")).toHaveCount(0); // no empty bubble for a message of only a picture
  // after a reload, too
  await page.reload();
  await expect(page.locator("[data-live] [data-steer]").getByRole("button", { name: "layout.png" }).locator("img")).toBeVisible();
});

test("topics reorder among their siblings: Move up in the row menu, or drag a row onto another", async ({ page }) => {
  await seedSmall();
  await open(page);
  const home = page.locator('[data-pane="home"]');
  const order = () => home.locator(".row.tree.topic .title").allTextContents();
  const topic = (title: string) => home.locator(".row.tree.topic", { hasText: title });
  const before = await order();
  const [first, second] = before;

  // the first topic has nowhere higher to go; the second moves above it
  await topic(first).click({ button: "right" });
  await expect(page.getByRole("menuitem", { name: "Move up" })).toHaveCount(0);
  await expect(page.getByRole("menuitem", { name: "Move down" })).toBeVisible();
  await page.keyboard.press("Escape");
  await topic(second).click({ button: "right" });
  await page.getByRole("menuitem", { name: "Move up" }).click();
  await expect.poll(order).toEqual([second, first, ...before.slice(2)]);

  // dragged onto the lower half of the second row, the first lands after it; it holds after a reload
  const box = (await topic(first).boundingBox())!;
  await topic(second).dragTo(topic(first), { targetPosition: { x: box.width / 2, y: box.height - 3 } });
  await expect.poll(order).toEqual(before);
  await topic(before.at(-1)!).dragTo(topic(first), { targetPosition: { x: box.width / 2, y: 3 } });
  const last = [before.at(-1)!, ...before.slice(0, -1)];
  await expect.poll(order).toEqual(last);
  await page.reload();
  await expect.poll(order).toEqual(last);
});

test("a running turn's long tool lines are cut to the pane, not widening it (Alan, 2026-11-29)", async ({ page }) => {
  const s = await seedSmall();
  await open(page, `/#/c/${s.plan.id}`);
  await expect(row(page, "conv", "Monday: dentist")).toBeVisible();
  const long = "() => { const t=document.body.innerText; " + "const x=t.search(/X-[Ss]haped/); ".repeat(40) + "}";
  await control.script(s.plan.id, [
    { outcome: "reply", text: "Done.", run_s: 16, activity: [{ say: "Looking." }, { tool: "playwright.browser_evaluate", detail: long }] },
  ]);
  await keys(page, "i");
  await page.keyboard.type("look it up");
  await keys(page, "Enter");
  const live = page.locator("[data-live]");
  await expect(live.locator(".liveitem")).toHaveCount(1);
  await page.keyboard.type("and the noise?");
  await keys(page, "Enter", "Escape");
  await expect(live.locator("[data-steer] .bubble")).toHaveText("and the noise?");
  const pane = page.locator('[data-pane="conv"]');
  const paneRight = await pane.evaluate((e) => e.getBoundingClientRect().right);
  for (const sel of [".liveitem", "[data-steer] .bubble"]) {
    const right = await live.locator(sel).first().evaluate((e) => e.getBoundingClientRect().right);
    expect(right).toBeLessThanOrEqual(paneRight + 0.5);
  }
  // the finished turn's unfolded steps too
  const reply = page.locator('[data-pane="conv"] .row.msg.agent').last();
  await expect(reply).toContainText("Done.", { timeout: 20000 });
  await reply.locator(".activity .fold").click();
  const right = await reply.locator(".activity .liveitem").first().evaluate((e) => e.getBoundingClientRect().right);
  expect(right).toBeLessThanOrEqual(paneRight + 0.5);
});

test("an idle compaction is a divider across the conversation, not a quiet note", async ({ page }) => {
  const s = await seedSmall();
  await control.post("/_test/agent_message", { conversation_id: s.plan.id, role: "notice", kind: "note", text: "Agent restarted" });
  await control.post("/_test/agent_message", { conversation_id: s.plan.id, role: "notice", kind: "compaction", text: "Compacted while idle · context 42% → 1%" });
  await open(page, `/#/c/${s.plan.id}`);
  const divider = page.locator('[data-pane="conv"] .row.kind-compaction .compaction');
  await expect(divider).toBeVisible();
  await expect(divider.locator(".label")).toHaveText("Compacted while idle · context 42% → 1%");
  await expect(divider.locator(".rule")).toHaveCount(2);
  await expect(divider.locator("svg")).toHaveCount(1);
  // A plain note stays a quiet line.
  await expect(page.locator('[data-pane="conv"] .row.kind-note .notice')).toHaveText("Agent restarted");
  const width = (await divider.boundingBox())!.width;
  const pane = (await page.locator('[data-pane="conv"] .row.kind-compaction').boundingBox())!.width;
  expect(width).toBeGreaterThan(pane * 0.6);
});

// 2026-12-09, Alan: a conversation a deploy woke looked like any other; the agent just started talking.
test("a turn Claub started after a restart opens with a wake divider", async ({ page }) => {
  const s = await seedSmall();
  await control.post("/_test/agent_message", { conversation_id: s.plan.id, role: "notice", kind: "wake", text: "Woke after Claub restarted · continuation set 1:04 AM" });
  await control.post("/_test/agent_message", { conversation_id: s.plan.id, text: "The deploy is live." });
  await open(page, `/#/c/${s.plan.id}`);
  const divider = page.locator('[data-pane="conv"] .row.kind-wake .wake');
  await expect(divider).toBeVisible();
  await expect(divider.locator(".label")).toHaveText("Woke after Claub restarted · continuation set 1:04 AM");
  await expect(divider.locator(".rule")).toHaveCount(2);
  await expect(divider.locator("svg")).toHaveCount(1);
  // On a phone the label wraps inside the pane instead of running off it.
  await page.setViewportSize({ width: 360, height: 780 });
  // Polled: the narrow layout lands a frame or more after the resize.
  await expect.poll(async () => {
    const label = (await divider.locator(".label").boundingBox())!;
    const row = (await page.locator('[data-pane="conv"] .row.kind-wake').boundingBox())!;
    return label.x + label.width <= row.x + row.width + 0.5;
  }).toBe(true);
});

test("the agent's messages over a minute apart are divided, ones close together are not", async ({ page }) => {
  const s = await seedSmall();
  const say = (text: string) => control.post("/_test/agent_message", { conversation_id: s.plan.id, text });
  await say("SigLIP 2 is at 11,200 of 13,052 photos.");
  await control.post("/_test/clock", { advance_s: 5 });
  await say("SigLIP 2 is done.");
  await control.post("/_test/clock", { advance_s: 90 });
  await say("PE-Core L is running on the GPU.");
  await open(page, `/#/c/${s.plan.id}`);
  const rows = page.locator('[data-pane="conv"] .row.msg.agent');
  await expect(rows.last()).toContainText("PE-Core L");
  // The first one is divided from the seeded reply too: that came from another turn.
  await expect(rows.filter({ hasText: "11,200" })).toHaveClass(/\brun\b/);
  await expect(rows.filter({ hasText: "SigLIP 2 is done." })).not.toHaveClass(/\brun\b/);
  await expect(rows.filter({ hasText: "PE-Core L" })).toHaveClass(/\brun\b/);
  if (process.env.SHOTS_DIR) await page.screenshot({ path: `${process.env.SHOTS_DIR}/run-gaps.png` });
});

test("Home follows the open conversation: Ctrl-o and Ctrl-i move its cursor, the open one's rows are marked", async ({ page }) => {
  const s = await seedSmall();
  const home = page.locator('[data-pane="home"]');
  const cursor = home.locator(".row.cursor");
  // a link: the tree unfolds down to the conversation and the cursor is on it
  await open(page, `/#/c/${s.funds.id}`);
  await expect(cursor).toHaveAttribute("data-key", `tc:${s.funds.id}`);
  await expect(home.locator(`.row.open[data-key="tc:${s.funds.id}"]`)).toBeVisible();
  // a click on Recent keeps the cursor where it was clicked
  await home.locator(`[data-key="rec:${s.plan.id}"]`).click();
  await expect(cursor).toHaveAttribute("data-key", `rec:${s.plan.id}`);
  await expect(home.locator(".row.open")).not.toHaveCount(0);
  await expect(home.locator(`.row.open[data-key="tc:${s.funds.id}"]`)).toHaveCount(0);
  // back: the sidebar goes with it
  await keys(page, "Control+o");
  await expect(page.locator('[data-pane="conv"]')).toContainText("VT is the simplest choice.");
  await expect(cursor).toHaveAttribute("data-key", `tc:${s.funds.id}`);
  await expect(home.locator(`.row.open[data-key="rec:${s.plan.id}"]`)).toHaveCount(0);
  // forward: to the tree's row of the other one, its topic unfolded
  await keys(page, "Control+i");
  await expect(page.locator('[data-pane="conv"]')).toContainText("Monday: dentist");
  await expect(cursor).toHaveAttribute("data-key", `tc:${s.plan.id}`);
  await expect(home.locator(`.row.open[data-key="tc:${s.plan.id}"]`)).toBeVisible();
});

// 2026-12-11, Alan: "Show more" sat in the footer beside "New topic", and on a phone Topics started far below it.
test("Recent's Show more sits under Recent, with Topics close below it", async ({ page }) => {
  const s = await seedSmall();
  for (const n of [1, 2, 3]) await control.chat(s.id("Shopping"), `Errand ${n}`, "Noted.", { title: `Errand ${n}` });
  await open(page);
  const home = page.locator('[data-pane="home"]');
  const more = home.locator('.row[data-key="a:more-recent"]');
  await expect(more).toHaveText(/Show more \(\d+\)/);
  // In line under Recent's last conversation, right before the Topics label, not in the footer.
  await expect(home.locator(".footrow .row.action.more-recent")).toHaveCount(0);
  await expect(more.locator("xpath=following-sibling::*[1]")).toHaveText(/topics/i);
  await expect(more.locator("xpath=preceding-sibling::*[1]")).toHaveAttribute("data-key", /^rec:/);
  await page.setViewportSize({ width: 360, height: 780 });
  await expect.poll(async () => {
    const m = (await more.boundingBox())!;
    const label = (await home.locator(".section", { hasText: /topics/i }).boundingBox())!;
    return label.y - (m.y + m.height);
  }).toBeLessThan(1);
  await expect(home.locator(".section", { hasText: /topics/i })).toHaveCSS("padding-top", "4px");
  // On the right, out of the section labels' lane.
  const box = (await more.boundingBox())!;
  const text = (await more.locator(".title").boundingBox())!;
  expect(text.x).toBeGreaterThan(box.x + box.width / 2);
  if (process.env.SHOTS_DIR) await page.screenshot({ path: `${process.env.SHOTS_DIR}/recent-more.png` });
});

test("a message sent while a turn runs keeps Send, as Send now, which interrupts the turn to answer it", async ({ page }) => {
  const s = await seedSmall();
  await open(page, `/#/c/${s.plan.id}`);
  await expect(row(page, "conv", "Monday: dentist")).toBeVisible();
  await control.script(s.plan.id, [{ outcome: "reply", text: "never said", run_s: 30 }, { outcome: "reply", run_s: 0.05 }]);
  await keys(page, "i");
  await page.keyboard.type("find me a dentist");
  await keys(page, "Enter");
  const composer = page.locator('[data-pane="conv"] .composer');
  await expect(composer).toHaveAttribute("data-beam", "working");
  // nothing waits: the empty box has Stop alone
  await expect(page.getByRole("button", { name: "Stop" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Send now" })).toHaveCount(0);
  await page.keyboard.type("actually, one near work");
  await keys(page, "Enter");
  // it joined the turn and waits for it: Send stays, ringed, beside Stop
  const now = page.getByRole("button", { name: "Send now" });
  await expect(now).toBeVisible();
  await expect(now).toHaveClass(/now/);
  await expect(page.getByRole("button", { name: "Stop" })).toBeVisible();
  if (process.env.SHOT) await composer.screenshot({ path: process.env.SHOT });
  await now.click();
  await expect(page.locator('[data-pane="conv"] .row.msg.agent').last()).toContainText("echo: actually, one near work");
  await expect(composer).toHaveAttribute("data-beam", "idle");
  await expect(now).toHaveCount(0);
  await expect(row(page, "conv", "never said")).toHaveCount(0);
});

test("a long picker keeps its tabs and its footer whole; only the list scrolls", async ({ page }) => {
  await seedSmall();
  const root = await control.root();
  for (let i = 0; i < 40; i++) await control.createTopic(root.id, `Filler ${i}`);
  await page.setViewportSize({ width: 1280, height: 700 });
  await open(page);
  await keys(page, "Space", "f", "f");
  const picker = page.locator(".picker");
  await expect.poll(() => picker.locator(".pick").count()).toBeGreaterThan(40);
  for (const part of [".tabs", ".pickerfoot"]) {
    const el = picker.locator(part);
    // nothing squashed: each is as tall as what it holds
    expect(await el.evaluate((e) => e.scrollHeight - e.clientHeight)).toBe(0);
  }
  // every hint shows, none cut off at the right
  const foot = picker.locator(".pickerfoot");
  expect(await foot.evaluate((e) => [...e.children].every((c) => c.getBoundingClientRect().right <= e.getBoundingClientRect().right))).toBe(true);
  await expect(foot).toContainText("Esc cancels");
  const results = picker.locator(".results");
  expect(await results.evaluate((e) => e.scrollHeight > e.clientHeight)).toBe(true);
});
