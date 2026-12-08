import { expect, test } from "@playwright/test";
import { control, open, seedSmall } from "./helpers";

// The subscription's usage beside the title (2.10): the fake starts at 16 % of the five-hour window, 58 % of the week.
test("the usage meter shows both windows and follows the server's frames", async ({ page }) => {
  await seedSmall();
  await open(page);
  const meter = page.locator('[data-pane="home"] .panehead .usage');
  await expect(meter.locator(".usagewin")).toHaveText([/^(2h00m|1h59m)16%$/, /^(3d0h|2d23h)58%$/]);
  await expect(meter).toHaveAttribute("title", /5-hour window: 16% used, resets .* \(in 2h 00m\)\nWeek: 58% used/);
  const now = Date.now() / 1000;
  await control.usage({ utilization: 0.97, resets_at: now + 1800 }, { utilization: 0.81, resets_at: now + 86400 });
  await expect(meter.locator(".usagewin")).toHaveText([/^3[01]m97%$/, /^(1d0h|23h\d\dm)81%$/]);
  await expect(meter.locator(".usagewin.high")).toHaveText(/97%$/);
  await expect(meter.locator(".usagewin.warn")).toHaveText(/81%$/);
});

test("without usage there is no meter", async ({ page }) => {
  await seedSmall();
  await control.usage(null, null);
  await open(page);
  await expect(page.locator('[data-pane="home"] .panehead h1')).toHaveText("Claub");
  await expect(page.locator(".usage")).toHaveCount(0);
});
