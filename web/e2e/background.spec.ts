import { expect, test } from "@playwright/test";
import { control, open, row, seedSmall } from "./helpers";

// Background tasks (2.12): an idle conversation whose agent runs one is in Recent, says there what runs and for how
// long, and shows each task above the message box; when the last ends its row says so no more.
test("a conversation running background tasks is in Recent and lists them", async ({ page }) => {
  const { plan } = await seedSmall();
  const convId: string = plan.id;
  await open(page);
  const runRow = page.locator('[data-pane="home"] .row[data-key^="rec:"]', { hasText: "Plan the week" });
  await expect(runRow.locator(".background")).toHaveCount(0);

  const now = Date.now() / 1000;
  await control.background(convId, [{ id: "b1", description: "npm run dev", kind: "local_bash", started_at: now - 725 }]);
  await expect(runRow.locator(".background")).toHaveText(/^1 in background · 1[23]m$/);

  await control.background(convId, [
    { id: "b1", description: "npm run dev", kind: "local_bash", started_at: now - 725 },
    { id: "m1", description: "Watch the deploy log", kind: "monitor_mcp", started_at: now - 30 },
  ]);
  await expect(runRow.locator(".background")).toHaveText(/^2 in background · 1[23]m$/);
  await expect(runRow.locator(".background")).toHaveAttribute("title", /command: npm run dev .*\nmonitor: Watch the deploy log/);

  await row(page, "home", "Plan the week").first().click();
  const strip = page.getByRole("status", { name: "Running in the background" });
  await expect(strip.locator(".bgtask")).toHaveText([/^commandnpm run dev1[23]m$/, /^monitorWatch the deploy log\d+s$/]);

  await control.background(convId, []);
  await expect(strip).toHaveCount(0);
  await expect(runRow.locator(".background")).toHaveCount(0);
});

// 2.34: a task in the strip expands in place to its whole command or prompt; a long one scrolls in a box of at most
// a third of the window, so it cannot push the conversation away. A second click folds it.
test("a background task expands to show its whole command", async ({ page }) => {
  const { plan } = await seedSmall();
  const command = "cd bot && uv run pytest -q 2>&1 | tail -40\n" + "echo line\n".repeat(80);
  await control.background(plan.id, [{ id: "b1", description: "Run the full test suite", kind: "local_bash",
    started_at: Date.now() / 1000 - 90, detail: command }]);
  await open(page);
  await row(page, "home", "Plan the week").first().click();
  const strip = page.getByRole("status", { name: "Running in the background" });
  await expect(strip.locator(".bgfull")).toHaveCount(0);
  await strip.locator(".bgtask").click();
  await expect(strip.locator(".bgfull")).toHaveText(command.trim());
  const box = await strip.locator(".bgfull").boundingBox();
  expect(box!.height).toBeLessThanOrEqual(page.viewportSize()!.height / 3 + 1);
  await strip.locator(".bgtask").click();
  await expect(strip.locator(".bgfull")).toHaveCount(0);
});

// 2.51: an open task shows what it does, live: a call's transcript, an agent's steps, a command's output.
test("an open background task shows what it does as it happens", async ({ page }) => {
  const { plan } = await seedSmall();
  const task = (id: string, kind: string) => ({ id, description: `The ${id}`, kind, started_at: Date.now() / 1000 - 5, detail: "What it is for" });
  await control.background(plan.id, [task("call", "phone_call"), task("agent", "local_agent"), task("build", "local_bash")]);
  await control.backgroundView(plan.id, "call", { status: "On the line", lines: [{ speaker: "them", text: "Hello?", at: 2 }] });
  await control.backgroundView(plan.id, "build", { output: "12 passed" });
  const item = { id: "a_1", kind: "tool", tool: "Bash", server: null, label: "Bash", detail: "make test", changing: false, subagent: false, text: null, at: 1 };
  await control.backgroundView(plan.id, "agent", { items: [item], running: ["a_1"] });
  await open(page, `/#/c/${plan.id}`);
  const strip = page.getByRole("status", { name: "Running in the background" });
  const live = strip.locator(".bglive");
  await strip.locator(".bgtask", { hasText: "The call" }).click();
  await expect(live.locator(".callline")).toHaveText(["Them · 0:02Hello?"]);
  await expect(live.locator(".livestatus")).toHaveText("On the line");
  await control.backgroundView(plan.id, "call", { status: "On the line", lines: [{ speaker: "them", text: "Hello?", at: 2 }, { speaker: "agent", text: "Hi there.", at: 4 }] });
  await expect(live.locator(".callline")).toHaveCount(2);
  await strip.locator(".bgtask", { hasText: "The agent" }).click();
  await expect(live.locator(".liveitem.now")).toContainText("make test");
  await strip.locator(".bgtask", { hasText: "The build" }).click();
  await expect(live.locator("pre")).toHaveText("12 passed");
  await control.background(plan.id, []);
  await expect(strip).toHaveCount(0);
});
