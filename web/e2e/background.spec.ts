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
  await expect(runRow.locator(".background")).toHaveText(/^npm run dev · 1[23]m$/);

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
