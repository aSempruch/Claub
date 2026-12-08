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

// The model and context (2.17): what the last turn left shows at the right of the conversation's title.
test("the top bar shows the model and how full the context is", async ({ page }) => {
  const { plan } = await seedSmall();
  const convId: string = plan.id;
  await open(page, `/#/c/${convId}`);
  await expect(page.locator('[data-pane="conv"] h2')).toHaveText("Plan the week");
  const info = page.getByTestId("model-info");
  await expect(info).toHaveCount(0);
  await control.context(convId, 41.6, "claude-opus-5-5");
  await expect(info).toHaveText("Opus 5.542%");
  await expect(info.locator(".pct")).not.toHaveClass(/warn|high/);
  await control.context(convId, 92, "claude-sonnet-5-5");
  await expect(info).toHaveText("Sonnet 5.592%");
  await expect(info.locator(".pct")).toHaveClass(/high/);
});
