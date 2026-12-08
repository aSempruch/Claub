// `npm run screenshots`: Home with the tree, a conversation with a running turn, a picker and the
// which-key menu, dark and light, wide and phone, from the demo's seed. SHOTS_DIR says where.
import { expect, test } from "@playwright/test";
import { join } from "node:path";
// @ts-expect-error plain JavaScript, shared with the demo
import { seed } from "../scripts/seed.mjs";
import { control, keys } from "./helpers.ts";

const dir = process.env.SHOTS_DIR ?? "screenshots";
const sizes = { wide: { width: 1500, height: 1000 }, phone: { width: 390, height: 844 } };

let seeded: { chores: string };
test.beforeAll(async () => {
  seeded = await seed(control);
});

for (const [size, viewport] of Object.entries(sizes)) {
  for (const scheme of ["dark", "light"] as const) {
    test(`${size} ${scheme}`, async ({ browser }) => {
      const context = await browser.newContext({ viewport, colorScheme: scheme, deviceScaleFactor: 2, serviceWorkers: "block" });
      const page = await context.newPage();
      const shot = (name: string) => page.screenshot({ path: join(dir, `${name}-${size}-${scheme}.png`) });
      await page.goto("/");
      await expect(page.locator(".status .conn")).toHaveText("online");
      await expect(page.locator(".row.tree").first()).toBeVisible();
      await page.evaluate(() => document.fonts.ready);

      if (size === "wide") {
        // the tree with the keys on it, a topic in the list pane
        await keys(page, "Space", "h", "2", "l", "j", "l", "Control+h", "Space", "x", "x", "9", "j"); // two child topics unfolded in place in the list pane
      }
      await page.waitForTimeout(300);
      await shot("home");
      if (size === "phone") {
        await page.locator('[data-pane="home"] [data-scroller]').evaluate((el) => el.scrollTo(0, 560));
        await page.waitForTimeout(200);
        await shot("home-tree");
      }

      await keys(page, "Space");
      await expect(page.locator(".whichkey")).toBeVisible();
      await shot("whichkey");
      await keys(page, "f", "f");
      await page.keyboard.type("re");
      await expect(page.locator(".pick.on")).toBeVisible();
      await shot("picker");
      await keys(page, "Escape");

      await keys(page, "Space", "h", "3");
      await expect(page.locator("[data-live] .liveitem").first()).toBeVisible();
      await page.waitForTimeout(400);
      await shot("conversation-running");

      // the flash jump: s and two characters, every match lit with its label
      await keys(page, "s");
      await page.keyboard.type("re");
      await expect(page.locator(".flash-layer .flash").first()).toBeVisible();
      await shot("flash");
      await keys(page, "Escape");

      // the topic's settings and its instructions, from the conversation's topic
      await keys(page, "Space", "t", "s");
      await expect(page.getByRole("dialog", { name: "Topic settings" })).toBeVisible();
      await page.waitForTimeout(200);
      await shot("topic-settings");
      await keys(page, "Escape", "Space", "t", "i");
      await expect(page.getByRole("dialog", { name: "Topic instructions" }).locator("textarea")).toHaveValue(/Research/);
      await page.keyboard.press("Control+End");
      await page.keyboard.type("- Prefer accumulating share classes.");
      await page.waitForTimeout(200);
      await shot("instructions");
      await keys(page, "Escape", "Escape");

      // Ask: the router puts it in Home › Chores, the pane says so, Move opens the picker over the tree
      await control.route({ topic_id: seeded.chores, conversation_id: null, reason: "a household task" });
      await control.script(null, [{ outcome: "reply", text: "Added dishwasher tablets to the shopping list for Saturday.", run_s: 0.3 }]);
      await keys(page, "Space", "a");
      await page.keyboard.type("We are almost out of dishwasher tablets");
      await shot("ask");
      await keys(page, "Enter");
      await expect(page.locator("[data-routed]")).toBeVisible();
      await expect(page.locator('[data-pane="conv"] .row.msg.agent').last()).toContainText("dishwasher tablets");
      await page.waitForTimeout(300);
      await shot("ask-routed");
      await page.locator("[data-routed]").getByRole("button", { name: "Move" }).click();
      await expect(page.locator(".pick").first()).toBeVisible();
      await page.waitForTimeout(200);
      await shot("move-picker");
      await keys(page, "Escape");
      await context.close();
    });
  }
}
