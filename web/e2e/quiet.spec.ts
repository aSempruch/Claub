import { expect, test } from "@playwright/test";
import { control, open, row } from "./helpers";

// Quiet topics (2.43): a topic's `quiet` setting keeps its conversations out of Recent and their replies from
// counting, without making them ephemeral. The conversation says so in its title line; turning the setting off
// brings it back to Recent.
test("a quiet topic's conversation stays out of Recent until the topic is loud again", async ({ page }) => {
  await control.reset();
  const topics: { id: string; title: string }[] = await control.topics();
  const main = topics.find((t) => t.title === "Main")!.id;
  const chats: { id: string } = await control.createTopic(main, "Chats", { quiet: true });
  const linked = await control.chat(chats.id, "New message", "Noted.", { title: "Linked", read: false });
  expect(linked.quiet).toBe(true);
  expect(linked.ephemeral).toBe(false);
  expect(linked.attention).toBe("none");

  await open(page, `/#/c/${linked.id}`);
  const recentRow = page.locator('[data-pane="home"] .row[data-key="rec:' + linked.id + '"]');
  await expect(row(page, "home", "Main").first()).toBeVisible();
  await expect(recentRow).toHaveCount(0);
  const head = page.locator('[data-pane="conv"] .titleline');
  await expect(head.locator(".chip", { hasText: "quiet" })).toBeVisible();
  await expect(head.getByRole("button", { name: "Keep" })).toHaveCount(0);

  await control.patch(`/topics/${chats.id}`, { settings: { quiet: false } });
  await expect(head.locator(".chip", { hasText: "quiet" })).toHaveCount(0);
  await expect(recentRow).toHaveCount(1);
});
