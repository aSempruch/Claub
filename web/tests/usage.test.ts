import { describe, expect, it } from "vitest";
import { leftText, levelOf, providerUsageViews, untilText, usageView } from "../src/model/usage.ts";

const frame = {
  type: "usage" as const,
  five_hour: { utilization: 0.164, resets_at: 1000 + 5400 },
  seven_day: { utilization: 0.83, resets_at: 1000 + 3 * 86400 },
  observed_at: 900,
};

describe("usage meter", () => {
  it("shows both windows in whole percent with their resets", () => {
    const [five, week] = usageView(frame, 1000);
    expect(five).toMatchObject({ short: "5h", left: "1h30m", pct: 16, level: "ok", resetsIn: 5400 });
    expect(week).toMatchObject({ short: "wk", left: "3d0h", pct: 83, level: "warn", resetsIn: 3 * 86400 });
  });
  it("shows a window whose reset has passed as empty", () => {
    const [five] = usageView(frame, 1000 + 6000);
    expect(five).toMatchObject({ pct: 0, level: "ok", resetsIn: null, left: "—" });
  });
  it("leaves out a window that was not reported, and shows nothing without a frame", () => {
    expect(usageView({ ...frame, five_hour: null }, 1000).map((v) => v.short)).toEqual(["wk"]);
    expect(usageView(null, 1000)).toEqual([]);
  });
  it("turns amber at 80 and red at 95", () => {
    expect([levelOf(79), levelOf(80), levelOf(94), levelOf(95), levelOf(130)]).toEqual(["ok", "warn", "warn", "high", "high"]);
  });
  it("labels each window with the time left, compactly", () => {
    expect([leftText(30), leftText(42 * 60), leftText(3 * 3600 + 5 * 60), leftText(2 * 86400 + 4 * 3600)])
      .toEqual(["1m", "42m", "3h05m", "2d4h"]);
  });
  it("says how long until a reset", () => {
    expect([untilText(30), untilText(42 * 60), untilText(3 * 3600 + 5 * 60), untilText(2 * 86400 + 4 * 3600)])
      .toEqual(["1m", "42m", "3h 05m", "2d 4h"]);
  });
  it("groups multi-provider usage, the provider the user messaged last first", () => {
    const multi = {
      ...frame,
      providers: {
        gemini: {
          label: "Gemini",
          five_hour: { utilization: 0.2, resets_at: 1000 + 3600 },
          seven_day: { utilization: 0.07, resets_at: 1000 + 5 * 86400 },
          observed_at: 950,
          used_at: 940,
        },
        claude: {
          label: "Claude",
          five_hour: frame.five_hour,
          seven_day: frame.seven_day,
          observed_at: 990, // a scheduled turn's report does not move it
          used_at: 800,
        },
        codex: {
          label: "Codex",
          five_hour: { utilization: 0.04, resets_at: 1000 + 3600 },
          seven_day: null,
          observed_at: 950,
        },
      },
    };
    const views = providerUsageViews(multi, 1000);
    expect(views.map((v) => [v.key, v.badge, v.windows.map((w) => w.pct)])).toEqual([
      ["gemini", "G", [20, 7]],
      ["claude", "C", [16, 83]],
      ["codex", "C", [4]], // never messaged since the server keeps track
    ]);
  });
  it("leaves out a provider whose every window has reset", () => {
    const multi = {
      ...frame,
      providers: {
        gemini: {
          label: "Gemini",
          five_hour: { utilization: 0.55, resets_at: 500 },
          seven_day: { utilization: 0.73, resets_at: 900 },
          observed_at: 100,
        },
        claude: { label: "Claude", five_hour: frame.five_hour, seven_day: frame.seven_day, observed_at: 900 },
      },
    };
    expect(providerUsageViews(multi, 1000).map((v) => v.key)).toEqual(["claude"]);
  });
  it("leaves out Claude too once its windows have reset, and shows nothing when none is current", () => {
    // Only Claude has reported (no providers).
    expect(providerUsageViews(frame, 1000).map((v) => v.key)).toEqual(["claude"]);
    expect(providerUsageViews(frame, 1000 + 4 * 86400)).toEqual([]);
    const stale = {
      ...frame,
      providers: {
        claude: { label: "Claude", five_hour: frame.five_hour, seven_day: frame.seven_day, observed_at: 900 },
        codex: { label: "Codex", five_hour: { utilization: 0.1, resets_at: 2000 }, seven_day: null, observed_at: 900 },
      },
    };
    expect(providerUsageViews(stale, 1000 + 4 * 86400)).toEqual([]);
  });
});
