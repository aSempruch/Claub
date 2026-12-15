import { expect, test } from "@playwright/test";
import { control, open, row } from "./helpers";

// Ephemeral conversations (2.32): a topic's setting makes its new conversations ephemeral. Recent leaves them
// out, the conversation says so in its title line, and Keep makes it an ordinary one, which Recent then lists.
test("an ephemeral conversation stays out of Recent until it is kept", async ({ page }) => {
  await control.reset();
  const topics: { id: string; title: string }[] = await control.topics();
  const main = topics.find((t) => t.title === "Main")!.id;
  const home: { id: string } = await control.createTopic(main, "Home", { ephemeral: true });
  const lights = await control.chat(home.id, "Lights off", "Done: the lights are off.", { title: "Lights off" });
  expect(lights.ephemeral).toBe(true);

  await open(page, `/#/c/${lights.id}`);
  const recentRow = page.locator('[data-pane="home"] .row[data-key="rec:' + lights.id + '"]');
  await expect(row(page, "home", "Main").first()).toBeVisible();
  await expect(recentRow).toHaveCount(0);

  const head = page.locator('[data-pane="conv"] .titleline');
  await expect(head.locator(".chip", { hasText: "ephemeral" })).toBeVisible();
  await head.getByRole("button", { name: "Keep" }).click();
  await expect(head.getByRole("button", { name: "Keep" })).toHaveCount(0);
  await expect(head.locator(".chip", { hasText: "ephemeral" })).toHaveCount(0);
  await expect.poll(async () => (await control.get(`/conversations/${lights.id}`)).ephemeral).toBe(false);
  await expect(recentRow).toHaveCount(1);
});
