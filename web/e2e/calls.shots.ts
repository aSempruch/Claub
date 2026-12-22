// `npm run screenshots`, calls: the call button, a call running (its mic and meter; and muted), the which-key menu
// under Space v, an incoming call ringing, refusals. Chromium's fake microphone; SHOTS_DIR says where.
import { expect, test } from "@playwright/test";
import { join } from "node:path";
// @ts-expect-error plain JavaScript, shared with the demo
import { seed } from "../scripts/seed.mjs";
import { control, keys } from "./helpers.ts";

const dir = process.env.SHOTS_DIR ?? "screenshots";
const sizes = { wide: { width: 1500, height: 1000 }, phone: { width: 390, height: 844 } };

test.use({ launchOptions: { args: ["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream"] } });

test.beforeAll(async () => {
  await seed(control);
});

for (const [size, viewport] of Object.entries(sizes)) {
  for (const scheme of ["dark", "light"] as const) {
    test(`calls ${size} ${scheme}`, async ({ browser }) => {
      const context = await browser.newContext({ viewport, colorScheme: scheme, deviceScaleFactor: 2, serviceWorkers: "block", permissions: ["microphone"] });
      const page = await context.newPage();
      const shot = (name: string) => page.screenshot({ path: join(dir, `call-${name}-${size}-${scheme}.png`) });
      const topics: { id: string; title: string }[] = await control.topics();
      const conv = (await control.get("/conversations?scope=live")).conversations.find((c: { run: string }) => c.run === "idle");
      await page.goto(`/#/c/${conv.id}`);
      await expect(page.locator(".status .conn")).toHaveText("online");
      await page.evaluate(() => document.fonts.ready);
      await page.waitForTimeout(300);
      await shot("button");

      // the voice model picker: with nothing picked, the model and effort a call will run on show chosen and dashed
      await page.locator('[data-pane="conv"]').getByRole("button", { name: "Call (Space v v)" }).click({ button: "right" });
      const picker = page.getByRole("dialog", { name: "Call on" });
      await expect(picker.locator(".model-choices .primary.topic")).toHaveCount(1);
      await shot("model");
      await page.keyboard.press("Escape");
      await expect(picker).toHaveCount(0);

      await keys(page, "Space", "v");
      await expect(page.locator(".whichkey")).toBeVisible();
      await shot("whichkey");
      await keys(page, "v");
      await expect(page.locator(".callbar")).toHaveAttribute("data-call", "connected");
      await page.waitForTimeout(2300);
      // the mic meter lit by the fake microphone's beep
      await page.waitForFunction(() => document.querySelector(".callbar [data-meter]")?.getAttribute("data-on") === "1", null, { polling: 10, timeout: 5000 });
      await shot("running");
      await keys(page, "Space", "v", "m");
      await page.waitForTimeout(200);
      await shot("muted");
      await page.locator(".callbar").getByRole("button", { name: "Hang up" }).click();
      await expect(page.locator(".callbar")).toHaveAttribute("data-call", "ended");
      await shot("ended");
      await expect(page.locator(".callbar")).toHaveCount(0, { timeout: 6000 });

      const other = topics.find((t) => !t.title.startsWith("Home") && t.title !== conv.topic_path.at(-1)?.title && t.title.length > 3)!;
      const { call } = await control.post("/_test/call", { topic_id: other.id });
      await expect(page.locator(".callbar")).toHaveAttribute("data-call", "ringing");
      await page.waitForTimeout(300);
      await shot("ringing");
      await control.post(`/_test/call/${call.id}/end`);
      await expect(page.locator(".callbar")).toHaveCount(0, { timeout: 6000 });

      await control.post("/calls", { conversation_id: conv.id });
      await keys(page, "Space", "v", "v");
      await expect(page.locator(".toast")).toContainText("Another call is in progress");
      await shot("busy");
      await control.reset({}).catch(() => undefined);
      await seed(control);
      await context.close();
    });
  }
}
