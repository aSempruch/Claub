import { expect, test } from "@playwright/test";
import { control, open, seedSmall } from "./helpers";

// Pinned links (2.13): what the agent pinned shows under the conversation's title, each opening its link in a
// new tab; × unpins it (PATCH pinned_links), and the row goes when the last one does.
test("pinned links sit under the title, open in a new tab and unpin", async ({ page }) => {
  const { plan } = await seedSmall();
  const convId: string = plan.id;
  await open(page, `/#/c/${convId}`);
  await expect(page.locator('[data-pane="conv"] h2')).toHaveText("Plan the week");
  const pinned = page.getByRole("navigation", { name: "Pinned links" });
  await expect(pinned).toHaveCount(0);

  await control.pinnedLinks(convId, [
    { url: "https://example.com/preview", title: "Tray preview" },
    { url: "https://github.com/x/y/pull/1", title: "PR 1" },
  ]);
  const links = pinned.getByRole("link");
  await expect(links).toHaveText(["Tray preview", "PR 1"]);
  await expect(links.first()).toHaveAttribute("href", "https://example.com/preview");
  await expect(links.first()).toHaveAttribute("target", "_blank");
  await expect(links.nth(1)).toHaveAttribute("title", "PR 1 · github.com/x/y/pull/1");

  await pinned.getByRole("button", { name: "Unpin Tray preview" }).click();
  await expect(links).toHaveText(["PR 1"]);
  await pinned.getByRole("button", { name: "Unpin PR 1" }).click();
  await expect(pinned).toHaveCount(0);
});

// The model and context (2.17): what its next turn runs on and how full the context is, after the topic's path.
test("the top bar shows the model and how full the context is", async ({ page }) => {
  const { plan } = await seedSmall();
  const convId: string = plan.id;
  await open(page, `/#/c/${convId}`);
  await expect(page.locator('[data-pane="conv"] h2')).toHaveText("Plan the week");
  const info = page.getByTestId("model-info");
  // before a first turn: the model it will run on, its topic's (the fake's default `opus`)
  await expect(info).toHaveText("Opus");
  // its provider's mark, in its color, before the name
  await expect(info.locator(".modelmark svg")).toHaveAttribute("fill", "#D97757");
  // on the topic's row, right after it (Alan, 2027-01-01)
  const [path, model, title] = await Promise.all([page.locator(".convhead .path").boundingBox(), info.boundingBox(), page.locator(".convhead h2").boundingBox()]);
  expect(model!.x - (path!.x + path!.width)).toBeLessThan(12);
  expect(Math.abs(model!.y + model!.height / 2 - (path!.y + path!.height / 2))).toBeLessThan(2);
  expect(model!.y + model!.height).toBeLessThanOrEqual(title!.y + 1);
  await control.context(convId, 41.6, "claude-opus-5-5");
  await expect(info).toHaveText("Opus 5.542%");
  await expect(info.locator(".pct")).not.toHaveClass(/warn|high/);
  await control.context(convId, 92, "claude-opus-5-5");
  await expect(info).toHaveText("Opus 5.592%");
  await expect(info.locator(".pct")).toHaveClass(/high/);
});

// Clicking the header's model opens the model and effort pills (as a new conversation's); a model picked there
// shows in the header at once, with the default effort Settings gives it, not after the next turn.
test("the header's model opens the model and effort dialog and shows a new pick at once", async ({ page }) => {
  const { plan } = await seedSmall();
  const convId: string = plan.id;
  await control.patch("/settings", { model_efforts: { "gemini-4-neon": "high" } });
  await open(page, `/#/c/${convId}`);
  await control.context(convId, 20, "claude-opus-5-5");
  await control.patch(`/conversations/${convId}`, { effort_override: "low" });
  const info = page.getByTestId("model-info");
  await expect(info).toHaveText("Opus 5.5Low20%");
  await info.click();
  const dialog = page.getByRole("dialog", { name: "Model and effort" });
  await dialog.getByRole("button", { name: "Gemini 4 Neon" }).click();
  await expect.poll(async () => (await control.get(`/conversations/${convId}`))).toMatchObject({ model_override: "gemini-4-neon", effort_override: null });
  await expect(dialog.locator(".effort-choices").getByRole("button", { pressed: true })).toHaveText(["High"]);
  await expect(info).toHaveText("Gemini 4 NeonHigh20%");
  await expect(info.locator(".modelmark svg path")).toHaveAttribute("d", /^M12 1C12/);
  await dialog.locator(".effort-choices").getByRole("button", { name: "Max" }).click();
  await expect(info).toHaveText("Gemini 4 NeonMax20%");
  // a chosen one clicked again stays; the topic's (dashed) pill goes back to it
  const opus = dialog.locator(".model-choices").getByRole("button", { name: "Opus 5.5" });
  await expect(opus).toHaveClass(/topic/);
  // each pill carries its provider's mark in color, without growing it
  await expect(opus.locator(".modelmark-claude svg")).toHaveCount(1);
  await expect(dialog.getByRole("button", { name: "Gemini 4 Neon" }).locator(".modelmark-gemini")).toHaveCount(1);
  const plain = (await dialog.locator(".effort-choices").getByRole("button", { name: "Max" }).boundingBox())!.height;
  expect((await opus.boundingBox())!.height).toBeCloseTo(plain, 0);
  await dialog.getByRole("button", { name: "Gemini 4 Neon" }).click();
  await expect(info).toHaveText("Gemini 4 NeonMax20%");
  await opus.click();
  await expect.poll(async () => (await control.get(`/conversations/${convId}`)).model_override).toBeNull();
  await expect(opus).toHaveAttribute("aria-pressed", "true");
  await dialog.getByRole("button", { name: "Done" }).click();
  await expect(dialog).toHaveCount(0);
});

// A pending continue_here (2.29): its conversation says what the agent waits for, in the lists and by its title;
// the chip goes when the turn fires.
test("a conversation whose agent set itself to continue says what it waits for, in the list and by its title", async ({ page }) => {
  const { plan } = await seedSmall();
  const convId: string = plan.id;
  await open(page, `/#/c/${convId}`);
  const head = page.locator('[data-pane="conv"] .convhead');
  await expect(head.locator(".chip.wakedue")).toHaveCount(0);
  const now = Date.now() / 1000;
  await control.continuation(convId, { set_at: now, due_at: now + 4 * 3600 });
  await expect(head.locator(".chip.wakedue")).toHaveText(/^wakes at (\w{3} )?\d{1,2}:\d\d$/);
  await expect(page.locator('[data-pane="home"]').locator(".chip.wakedue")).toHaveCount(2); // Recent and its topic
  await control.continuation(convId, { set_at: now, due_at: now + 4 * 3600, after_restart: true });
  await expect(head.locator(".chip.wakedue")).toHaveText("after restart");
  await control.continuation(convId, null);
  await expect(page.locator(".chip.wakedue")).toHaveCount(0);
});
