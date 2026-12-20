// `npm run screenshots`, local models (2.42): a running turn on the instance's own model server with its status line
// (reading the prompt, with its bar), and the model picker with the local models' marks, at phone width, dark and
// light, from the demo's seed. SHOTS_DIR says where.
import { expect, test } from "@playwright/test";
import { join } from "node:path";
// @ts-expect-error plain JavaScript, shared with the demo
import { seed } from "../scripts/seed.mjs";
import { control, keys } from "./helpers.ts";

const dir = process.env.SHOTS_DIR ?? "screenshots";
let seeded: { roth: string };

test.beforeAll(async () => {
  seeded = await seed(control);
});

for (const scheme of ["dark", "light"] as const) {
  test(`local phone ${scheme}`, async ({ browser }) => {
    const context = await browser.newContext({ viewport: { width: 390, height: 844 }, colorScheme: scheme,
      deviceScaleFactor: 2, serviceWorkers: "block" });
    const page = await context.newPage();
    const shot = (name: string) => page.screenshot({ path: join(dir, `local-${name}-phone-${scheme}.png`) });
    await page.goto("/");
    await expect(page.locator(".status .conn")).toHaveText("online");
    await keys(page, "Space", "h", "3");
    await expect(page.locator("[data-live]")).toBeVisible();
    await control.post("/_test/turn_status", { conversation_id: seeded.roth,
      status: "Reading the prompt · 31,200 / 48,000", phase: "prompt", progress: 0.65 });
    await expect(page.locator("[data-frontier]")).toContainText("Reading the prompt");
    await page.waitForTimeout(900);
    await shot("status");
    await control.post("/_test/turn_status", { conversation_id: seeded.roth, status: "Waking the PC", phase: "waking" });
    await expect(page.locator("[data-frontier]")).toContainText("Waking the PC");
    await shot("waking");
    await page.getByTestId("model-info").click();
    await page.locator(".model-more").click();
    await expect(page.locator(".modelmark-qwen").first()).toBeVisible();
    await shot("picker");
    await control.post("/_test/turn_status", { conversation_id: seeded.roth, status: null });
    await context.close();
  });
}
