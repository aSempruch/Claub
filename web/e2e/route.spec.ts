import { expect, test } from "@playwright/test";
import { control, keys, open, row, seedSmall } from "./helpers.ts";
import { FAKE_URL } from "./ports.ts";

const routeLog = async () => {
  const log: string = await (await fetch(`${FAKE_URL}/_test/log`)).text();
  return log.split("\n").filter(Boolean).map((l) => JSON.parse(l)).filter((e) => e.path === "/app/v2/route" && e.method === "POST");
};

test("Ask by keyboard: the router picks the topic, the conversation opens and says where it went, Move corrects it", async ({ page }) => {
  const s = await seedSmall();
  await control.route({ topic_id: s.id("Shopping"), conversation_id: null, reason: "it is about buying a drill" });
  await open(page);
  await expect(page.getByRole("button", { name: "Ask" })).toBeVisible();

  await keys(page, "Space", "a");
  const ask = page.getByRole("dialog", { name: "Ask" });
  await expect(ask).toBeVisible();
  await page.keyboard.type("which drill should I buy?");
  await keys(page, "Enter");
  await expect(ask).toHaveCount(0);

  const routed = page.locator("[data-routed]");
  await expect(routed).toContainText("sent to");
  await expect(routed.locator(".path")).toHaveText("Shopping");
  await expect(routed.locator(".seg")).toHaveAttribute("style", /--tc-amber/); // coloured as paths are everywhere
  await expect(routed).toContainText("a new conversation · it is about buying a drill");
  await expect(page.locator(".convhead .path")).toHaveText("Shopping");
  await expect(row(page, "conv", "which drill should I buy?")).toBeVisible();
  await expect(row(page, "conv", "echo: which drill should I buy?")).toBeVisible();
  const conv = (await control.get("/conversations?scope=all&topic=" + s.id("Shopping"))).conversations[0];
  expect(conv.title).toContain("which drill");

  // Move, from the line: the move picker over the tree; Enter on Main
  await routed.getByRole("button", { name: "Move" }).click();
  const picker = page.getByRole("dialog", { name: /^Move/ });
  await expect(picker).toBeVisible();
  await expect(picker.locator(".pick", { hasText: "Shopping" })).toContainText("here now");
  await expect(picker.locator(".pick").filter({ hasText: "Roth IRA" }).locator(".guide")).toHaveCount(1); // drawn as the tree
  await page.keyboard.type("main");
  await keys(page, "Enter");
  await expect(routed).toContainText("moved to");
  await expect(routed.locator(".path")).toHaveText("Main");
  await expect.poll(async () => (await control.get(`/conversations/${conv.id}`)).topic_id).toBe(s.id("Main"));

  // one POST /route, and the word Inbox is nowhere
  expect(await routeLog()).toHaveLength(1);
  await expect(page.getByText("Inbox")).toHaveCount(0);
});

test("Ask with the mouse: a routed message can continue a live conversation", async ({ page }) => {
  const s = await seedSmall();
  await control.route({ topic_id: s.id("Main"), conversation_id: s.plan.id, reason: "the same week plan" });
  await open(page);
  await page.getByRole("button", { name: "Ask" }).click();
  await page.getByRole("dialog", { name: "Ask" }).locator("textarea").fill("add the gym on Wednesday");
  await page.getByRole("button", { name: "Send" }).click();
  await expect(page.locator(".convhead h2")).toHaveText("Plan the week");
  await expect(page.locator("[data-routed]")).toContainText("continues this conversation · the same week plan");
  await expect(row(page, "conv", "Monday: dentist")).toBeVisible(); // the earlier messages are there
  await expect(row(page, "conv", "echo: add the gym on Wednesday")).toBeVisible();
  // the line can be dismissed
  await page.locator("[data-routed]").getByRole("button", { name: "Dismiss" }).click();
  await expect(page.locator("[data-routed]")).toHaveCount(0);
});

test("Ask offline waits in the outbox; back online it is routed once, and a lost answer's retry does not duplicate", async ({ page, context }) => {
  const s = await seedSmall();
  await control.route({ topic_id: s.id("Research"), conversation_id: null, reason: "a question to look into" });
  await open(page);

  const statuses: number[] = [];
  const clientIds: string[] = [];
  let lose = true, offline = false;
  await page.route("**/app/v2/route", async (route) => {
    if (offline) return route.abort("internetdisconnected"); // (a routed request is not subject to setOffline)
    clientIds.push(route.request().postDataJSON().client_id);
    if (lose) {
      lose = false;
      statuses.push((await route.fetch()).status()); // routed and stored...
      return route.abort("connectionreset"); // ...but the answer is lost
    }
    const answer = await route.fetch();
    statuses.push(answer.status());
    await route.fulfill({ response: answer });
  });

  await context.setOffline(true);
  offline = true;
  await keys(page, "Space", "a");
  await page.keyboard.type("how do heat pumps work?");
  await keys(page, "Enter");
  await expect(page.locator(".convhead .pathline")).toHaveText(/^Ask · /); // no topic yet: the router has not answered
  await expect(page.locator('[data-pane="conv"] .row.msg.pending')).toContainText("how do heat pumps work?");
  await page.waitForTimeout(1500); // retried meanwhile, never stored
  await expect(page.locator('[data-pane="conv"] .row.msg.pending')).toHaveCount(1);
  await expect(page.locator(".status")).toContainText("1 to send");

  await context.setOffline(false);
  offline = false;
  await page.evaluate(() => window.dispatchEvent(new Event("online")));
  await expect(page.locator("[data-routed] .path")).toHaveText("Research");
  await expect(page.locator("[data-routed]")).toContainText("a question to look into");
  await expect(row(page, "conv", "echo: how do heat pumps work?")).toBeVisible();
  await expect(page.locator('[data-pane="conv"] .row.msg.user', { hasText: "how do heat pumps work?" })).toHaveCount(1);
  await expect(page.locator('[data-pane="conv"] .row.msg.pending')).toHaveCount(0);
  await expect(page.locator(".status")).not.toContainText("to send");

  expect(statuses).toEqual([201, 200]); // the retry got the stored decision
  expect(new Set(clientIds).size).toBe(1);
  expect(await routeLog()).toHaveLength(2);
  const convs = (await control.get(`/conversations?scope=all&topic=${s.id("Research")}`)).conversations;
  expect(convs).toHaveLength(1);
  const stored = await control.get(`/conversations/${convs[0].id}/messages`);
  expect(stored.messages.filter((m: { role: string }) => m.role === "user")).toHaveLength(1);
});

test("the reply streams: live activity, then the text as it is written, then the stored message in its place", async ({ page }) => {
  const s = await seedSmall();
  await open(page, `/#/c/${s.plan.id}`);
  await expect(row(page, "conv", "Monday: dentist")).toBeVisible();
  const reply = "Wednesday is free after 17:00, so the gym fits there. Thursday has the tax appointment at 10:00 and nothing else. "
    + "Friday is open all day if you would rather keep Wednesday evening for yourself.";
  await control.script(s.plan.id, [{ outcome: "reply", text: reply, run_s: 5, activity: [{ tool: "Read", detail: "calendar/week.md" }, { tool: "WebSearch", detail: "gym opening hours" }] }]);
  await keys(page, "i");
  await page.keyboard.type("when can I fit the gym in?");
  await keys(page, "Enter", "Escape");

  const live = page.locator("[data-live]");
  const composer = page.locator('[data-pane="conv"] .composer');
  await expect(live.locator(".liveitem").first()).toHaveText("Readcalendar/week.md");
  await expect(live).toHaveAttribute("aria-label", /^working/);
  await expect(live).toHaveAttribute("data-run", "working");
  await expect(composer).toHaveAttribute("data-beam", "working");
  // the text as it is written: a part first, never the stored message yet
  const written = live.locator(".provisional");
  await expect(written).toBeVisible({ timeout: 8000 });
  await expect(live).toHaveAttribute("aria-label", "writing");
  await expect(live).toHaveAttribute("data-run", "writing");
  await expect(composer).toHaveAttribute("data-beam", "writing");
  const partial = (await written.innerText()).trim();
  expect(reply.startsWith(partial.slice(0, 20))).toBe(true);
  await expect(page.locator('[data-pane="conv"] .row.msg.agent', { hasText: "Friday is open" })).toHaveCount(0);
  // then the stored message replaces it
  await expect(page.locator('[data-pane="conv"] .row.msg.agent', { hasText: "Friday is open all day" })).toBeVisible({ timeout: 8000 });
  await expect(written).toHaveCount(0);
  await expect(live).toHaveCount(0);
  await expect(page.locator('[data-pane="conv"] .row.msg.agent', { hasText: "Friday is open all day" }).locator(".activity .fold")).toContainText("2 steps");
});

test("what the server does not offer is not shown: no route, no instructions, no top-level topics", async ({ page }) => {
  await seedSmall();
  await page.route("**/app/v2/sync", async (route) => {
    const answer = await route.fetch();
    const body = await answer.json();
    body.server.capabilities = body.server.capabilities.filter((c: string) => !["route", "instructions", "top_level"].includes(c));
    await route.fulfill({ response: answer, json: body });
  });
  await open(page);
  const home = page.locator('[data-pane="home"]');
  await expect(home.locator(".row.tree.topic").first()).toBeVisible();
  await expect(page.getByRole("button", { name: "Ask" })).toHaveCount(0);
  await expect(home.locator(".row.action", { hasText: "New topic" })).toHaveCount(0);
  await home.locator(".row.tree.topic", { hasText: "Main" }).click({ button: "right" });
  await expect(page.getByRole("menuitem", { name: "Log" })).toBeVisible();
  await expect(page.getByRole("menuitem", { name: "Instructions" })).toHaveCount(0);
  await keys(page, "Escape");
  await keys(page, "Space", "t");
  await expect(page.locator(".whichkey")).toContainText("Topic log");
  await expect(page.locator(".whichkey")).not.toContainText("instructions");
  await keys(page, "Escape", "Space", "a");
  await expect(page.locator(".toast")).toContainText("cannot route");
});
