import { expect, test } from "@playwright/test";
import { control, open, seedSmall } from "./helpers";

// Links to Claub in a reply (2.46): a bare URL, also in backticks, reads as the title of what it opens.
test("bare links to Claub read as titles; a conversation's opens in place", async ({ page, baseURL }) => {
  const { id, funds } = await seedSmall();
  const home = new URL(baseURL!).origin;
  const deck = `${home}/app/pages/pg_tray`, gone = `${home}/app/pages/pg_gone`;
  await control.pinnedLinks(funds.id, [{ url: deck, title: "Magnet tray preview" }]);
  const conv = await control.chat(id("Main"), "Show me", [
    `The preview: ${deck}`, `As code: \`${deck}\``, `[my words](${deck})`, `Missing: ${gone}`, `Asked in ${home}/#/c/${funds.id}`, "Outside: https://example.com/x",
  ].join("\n\n"), { title: "Links" });
  await open(page, `/#/c/${conv.id}`);
  const links = page.locator('[data-pane="conv"] .md a');
  await expect(links).toHaveText(["Magnet tray preview", "Magnet tray preview", "my words", gone, "Compare index funds", "https://example.com/x"]);
  await expect(links.first()).toHaveAttribute("href", deck);
  await expect(links.first()).toHaveAttribute("target", "_blank");
  await links.nth(4).click();
  await expect(page.locator('[data-pane="conv"] h2')).toHaveText("Compare index funds");
  expect(page.context().pages()).toHaveLength(1);
});
