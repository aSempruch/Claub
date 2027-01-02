import { expect, test } from "@playwright/test";
import { control, open, seedSmall } from "./helpers";

// The subscription's usage beside the title (2.10): the fake starts at 16 % of the five-hour window, 58 % of the week.
test("the usage meter shows both windows and follows the server's frames", async ({ page }) => {
  await seedSmall();
  await open(page);
  const meter = page.locator('[data-pane="home"] .panehead .usage');
  await expect(meter.locator(".usagewin")).toHaveText([/^(2h00m|1h59m)16%$/, /^(3d0h|2d23h)58%$/]);
  await expect(meter.locator(".usagebadge svg.providermark")).toHaveCount(1); // the only provider keeps its mark
  await expect(meter).toHaveAttribute("title", /5-hour window: 16% used, resets .* \(in 2h 00m\)\nWeek: 58% used/);
  const now = Date.now() / 1000;
  await control.usage({ utilization: 0.97, resets_at: now + 1800 }, { utilization: 0.81, resets_at: now + 86400 });
  await expect(meter.locator(".usagewin")).toHaveText([/^3[01]m97%$/, /^(1d0h|23h\d\dm)81%$/]);
  await expect(meter.locator(".usagewin.high")).toHaveText(/97%$/);
  await expect(meter.locator(".usagewin.warn")).toHaveText(/81%$/);
});

// Several providers (2.20): each group carries its provider's grayscale mark, no letters.
test("each provider's meter has its mark", async ({ page }) => {
  await seedSmall();
  const now = Date.now() / 1000;
  const five = { utilization: 0.16, resets_at: now + 7200 }, week = { utilization: 0.58, resets_at: now + 3 * 86400 };
  await control.usage(five, week, {
    claude: { label: "Claude", five_hour: five, seven_day: week, observed_at: now },
    gemini: { label: "Gemini", five_hour: { utilization: 0.02, resets_at: now + 1800 }, seven_day: null, observed_at: now },
    codex: { label: "Codex", five_hour: { utilization: 0.02, resets_at: now + 1800 }, seven_day: null, observed_at: now },
  });
  await open(page);
  const meter = page.locator('[data-pane="home"] .panehead .usage');
  await expect(meter.locator(".usagegroup")).toHaveCount(3);
  await expect(meter.locator(".usagebadge svg.providermark")).toHaveCount(3);
  await expect(meter.locator(".usagebadge")).toHaveText(["", "", ""]);
  await expect(meter).toHaveAttribute("title", /Gemini 5-hour window: 2% used/);
});

// The provider messaged last comes first (2.56), and moves there as the server says so.
test("the last used provider's meter is first", async ({ page }) => {
  await seedSmall();
  const now = Date.now() / 1000;
  const five = { utilization: 0.16, resets_at: now + 7200 };
  const send = (claude: number, codex: number) => control.usage(five, null, {
    claude: { label: "Claude", five_hour: five, seven_day: null, observed_at: now, used_at: claude },
    codex: { label: "Codex", five_hour: { utilization: 0.02, resets_at: now + 7200 }, seven_day: null, observed_at: now, used_at: codex },
  });
  await send(now - 60, now - 30);
  await open(page);
  const pct = page.locator('[data-pane="home"] .panehead .usage .usagepct');
  await expect(pct).toHaveText(["2%", "16%"]);
  await send(now, now - 30);
  await expect(pct).toHaveText(["16%", "2%"]);
});

test("without usage there is no meter", async ({ page }) => {
  await seedSmall();
  await control.usage(null, null);
  await open(page);
  await expect(page.locator('[data-pane="home"] .panehead h1')).toHaveText("Claub");
  await expect(page.locator(".usage")).toHaveCount(0);
});

// The provider the open conversation's next turn runs on has its mark in color (ModelMark); the others stay gray.
test("the open conversation's provider is in color", async ({ page }) => {
  const { plan } = await seedSmall();
  const now = Date.now() / 1000;
  const five = { utilization: 0.16, resets_at: now + 7200 }, week = { utilization: 0.58, resets_at: now + 3 * 86400 };
  await control.usage(five, week, {
    claude: { label: "Claude", five_hour: five, seven_day: week, observed_at: now },
    codex: { label: "Codex", five_hour: { utilization: 0.02, resets_at: now + 1800 }, seven_day: null, observed_at: now },
  });
  await open(page);
  const meter = page.locator(".usage").first();
  await expect(meter.locator(".usagebadge.current")).toHaveCount(0); // no conversation open
  await page.locator('[data-pane="home"] .row[data-key^="rec:"]', { hasText: "Plan the week" }).click();
  await expect(page.locator('[data-pane="conv"] h2')).toHaveText("Plan the week");
  await expect(meter.locator(".usagebadge.current .modelmark-claude")).toHaveCount(1); // its topic's `opus`
  await expect(meter.locator(".usagebadge svg.providermark")).toHaveCount(1); // Codex stays gray
  await expect(meter.locator(".usagegroup.current")).toHaveCount(1); // boxed: its mark and bars
  await expect(meter.locator(".usagegroup.current .usagewin")).toHaveCount(2);
  await control.patch(`/conversations/${plan.id}`, { model_override: "gpt-6-luna" });
  await expect(meter.locator(".usagebadge.current .modelmark-codex")).toHaveCount(1);
  await expect(meter.locator(".usagebadge.current")).toHaveCount(1);
  await control.patch(`/conversations/${plan.id}`, { model_override: null });
  await expect(meter.locator(".usagebadge.current .modelmark-claude")).toHaveCount(1);
});
