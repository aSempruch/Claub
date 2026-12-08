// The subscription's usage (protocol 2.10, the `usage` frame): what the meter beside the title shows.
// Both clients follow the same rules (claub-android's UsageMeter mirrors this).
import type { UsageFrame, UsageWindow } from "@protocol";

export type Level = "ok" | "warn" | "high";

export interface WindowView {
  /** "5h" or "wk": which window (the label is the time left, `left`). */
  short: string;
  /** The time left until it resets, compact: 42m, 3h05m, 2d4h; "—" once it has reset. */
  left: string;
  /** "5-hour window" or "Week". */
  long: string;
  /** Whole percent used, 0 once the window has reset. */
  pct: number;
  level: Level;
  /** Seconds until it resets; null once it has (it is empty until the next report). */
  resetsIn: number | null;
  resetsAt: number;
}

/** Amber from 80 %, red from 95 %. */
export function levelOf(pct: number): Level {
  return pct >= 95 ? "high" : pct >= 80 ? "warn" : "ok";
}

function view(short: string, long: string, w: UsageWindow | null, now: number): WindowView | null {
  if (!w) return null;
  const reset = w.resets_at <= now;
  const pct = reset ? 0 : Math.max(0, Math.round(w.utilization * 100));
  const resetsIn = reset ? null : w.resets_at - now;
  return { short, long, left: resetsIn === null ? "—" : leftText(resetsIn), pct, level: levelOf(pct), resetsIn, resetsAt: w.resets_at };
}

/** The windows to show, five-hour first; empty when nothing is known. `now` is on the server's clock. */
export function usageView(frame: UsageFrame | null, now: number): WindowView[] {
  if (!frame) return [];
  return [view("5h", "5-hour window", frame.five_hour, now), view("wk", "Week", frame.seven_day, now)]
    .filter((v): v is WindowView => v !== null);
}

/** How long until a reset: 42m, 3h 05m, 2d 4h. */
export function untilText(s: number): string {
  const m = Math.max(1, Math.ceil(s / 60));
  if (m < 60) return `${m}m`;
  const h = Math.floor(m / 60);
  if (h < 24) return `${h}h ${String(m % 60).padStart(2, "0")}m`;
  return `${Math.floor(h / 24)}d ${h % 24}h`;
}

/** The meter's label, as short as it goes: 42m, 3h05m, 2d4h. */
export function leftText(s: number): string {
  const m = Math.max(1, Math.ceil(s / 60));
  if (m < 60) return `${m}m`;
  const h = Math.floor(m / 60);
  if (h < 24) return `${h}h${String(m % 60).padStart(2, "0")}m`;
  return `${Math.floor(h / 24)}d${h % 24}h`;
}
