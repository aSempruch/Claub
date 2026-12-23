// Times and words as both clients write them.
import type { ActivityItem } from "@protocol";

const DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

function clock(d: Date): string {
  return `${d.getHours()}:${String(d.getMinutes()).padStart(2, "0")}`;
}

/** How long ago, for a row: now, 14m, 2h, Tue, Nov 3. */
export function ago(at: number, now: number): string {
  const s = now - at;
  if (s < 60) return "now";
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  if (s < 86400) return `${Math.floor(s / 3600)}h`;
  const d = new Date(at * 1000);
  if (s < 6 * 86400) return DAYS[d.getDay()];
  return `${MONTHS[d.getMonth()]} ${d.getDate()}`;
}

/** When something is due: 9:30 today, else Fri 9:00, else Nov 3. `skew` moves a server time onto this clock. */
export function due(at: number, now: number, skew = 0): string {
  const d = new Date((at - skew) * 1000);
  const today = new Date((now - skew) * 1000);
  if (d.toDateString() === today.toDateString()) return clock(d);
  if (Math.abs(at - now) < 6 * 86400) return `${DAYS[d.getDay()]} ${clock(d)}`;
  return `${MONTHS[d.getMonth()]} ${d.getDate()}`;
}

/** A message's time in a conversation. */
export function stamp(at: number, now: number, skew = 0): string {
  const d = new Date((at - skew) * 1000);
  const today = new Date((now - skew) * 1000);
  if (d.toDateString() === today.toDateString()) return clock(d);
  return `${DAYS[d.getDay()]} ${MONTHS[d.getMonth()]} ${d.getDate()}, ${clock(d)}`;
}

/** How long a turn has run: 42s, 3m 05s. */
export function elapsed(s: number): string {
  s = Math.max(0, Math.floor(s));
  return s < 60 ? `${s}s` : `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, "0")}s`;
}

/** A call's timer: 0:07, 12:45, 1:02:03. */
export function elapsedClock(s: number): string {
  s = Math.max(0, Math.floor(s));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = String(s % 60).padStart(2, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${sec}` : `${m}:${sec}`;
}

export function activityLine(item: ActivityItem): { label: string; detail: string } {
  if (item.kind === "narration") return { label: "", detail: item.text ?? "" };
  const label = item.label ?? item.tool ?? "tool";
  return { label: item.server ? `${item.server} · ${label}` : label, detail: item.detail ?? "" };
}

/** Fuzzy match as in a picker: the letters of `query` in order. Higher is better; null is no match. */
export function fuzzy(query: string, text: string): { score: number; at: number[] } | null {
  const q = query.toLowerCase().replace(/\s+/g, "");
  if (!q) return { score: 0, at: [] };
  const t = text.toLowerCase();
  const at: number[] = [];
  let score = 0, from = 0;
  for (let i = 0; i < q.length; i++) {
    const found = t.indexOf(q[i], from);
    if (found < 0) return null;
    const boundary = found === 0 || /[\s›/\-_.,:]/.test(t[found - 1]);
    score += boundary ? 8 : 1;
    if (at.length && found === at[at.length - 1] + 1) score += 6;
    score -= Math.min(3, found - from) * 0.5;
    at.push(found);
    from = found + 1;
  }
  return { score: score - t.length * 0.01, at };
}

/** The length of a title's longest word, which has to fit on one line whole. */
export const longestWord = (title: string) => Math.max(1, ...title.split(/\s+/).map((w) => [...w].length));
