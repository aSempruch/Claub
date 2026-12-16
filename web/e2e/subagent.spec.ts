import { expect, test } from "@playwright/test";
import { control, open, seedSmall } from "./helpers";

// Subagents (2.35): a conversation's agent starts one, and its `subagent` notice is a card in the thread that says
// what it does, on which model and where it is; a click opens its transcript, read again while it runs.
test("a subagent's card runs, finishes, and opens its transcript", async ({ page }) => {
  const { plan } = await seedSmall();
  await open(page, `/#/c/${plan.id}`);
  await expect(page.locator('[data-pane="conv"] h2')).toHaveText("Plan the week");

  const { subagent } = await control.subagent(plan.id, "Audit the dependencies", "List every outdated package in web/.", { model: "gemini-4-neon" });
  const card = page.locator(`.subagentcard[data-subagent="${subagent.id}"]`);
  await expect(card.locator(".desc")).toHaveText("Audit the dependencies");
  await expect(card.locator(".modelchip")).toHaveText("Gemini 4 Neon");
  await expect(card.locator(".sastatus")).toHaveAttribute("data-status", "running");
  await expect(card.locator(".sastatus .mark.running")).toHaveCount(1);
  // It runs in the background, as a subagent.
  const strip = page.getByRole("status", { name: "Running in the background" });
  await expect(strip.locator(".bgtask .chip")).toHaveText("subagent");

  // The transcript, opened while it runs, shows the prompt and picks up the reply by itself.
  await card.click();
  const view = page.getByRole("dialog", { name: "Subagent" });
  await expect(view.locator('.samsg[data-role="user"]')).toHaveText(/List every outdated package in web\//);
  await expect(view.locator('.samsg[data-role="agent"]')).toHaveCount(0);
  // A reply while it still runs comes with the next read (every few seconds), not through the feed.
  await control.subagentUpdate(subagent.id, { reply: "Checking web/ first." });
  await expect(view.locator('.samsg[data-role="agent"]')).toContainText("Checking web/ first.", { timeout: 8000 });
  await control.subagentUpdate(subagent.id, { status: "completed", reply: "Three are outdated: **vite**, marked, preact." });
  await expect(view.locator('.samsg[data-role="agent"] strong')).toHaveText("vite", { timeout: 8000 });
  await expect(view.locator(".sastatus")).toHaveAttribute("data-status", "completed");
  await page.keyboard.press("Escape");
  await expect(view).toHaveCount(0);

  // The card flips to done, with the first line of the reply; the strip has nothing left.
  await expect(card.locator(".sastatus")).toHaveAttribute("data-status", "completed");
  await expect(card.locator(".sastatus .word")).toHaveText("done");
  await expect(card.locator(".sasummary")).toHaveText("Three are outdated: **vite**, marked, preact.");
  await expect(strip).toHaveCount(0);

  // Opened again once it is done: the prompt and the reply.
  await card.click();
  await expect(view.locator(".samsg")).toHaveCount(3);
  await expect(view.locator('.samsg[data-role="agent"]').last()).toContainText("Three are outdated");
});

test("a running subagent in the background strip opens its transcript", async ({ page }) => {
  const { plan } = await seedSmall();
  const { subagent } = await control.subagent(plan.id, "Check the logs", "Read the last hour of logs.");
  await open(page, `/#/c/${plan.id}`);
  await expect(page.locator(`.subagentcard[data-subagent="${subagent.id}"] .modelchip`)).toHaveCount(0);
  const strip = page.getByRole("status", { name: "Running in the background" });
  await strip.locator(".bgtask", { hasText: "Check the logs" }).click();
  const view = page.getByRole("dialog", { name: "Subagent" });
  await expect(view.locator('.samsg[data-role="user"]')).toContainText("Read the last hour of logs.");
  await view.getByRole("button", { name: "Close" }).click();
  await expect(view).toHaveCount(0);
});
