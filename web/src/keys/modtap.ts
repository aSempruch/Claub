// A modifier tapped on its own: pressed and let go with no other key or click in between (Option, left or right, toggles
// dictation; Alan, 2026-12-21). Option held with a key (Option-j, Option-k) is still that key's, and is no tap.

/** How long a tap may hold the key: longer is a hold (a chord started and given up), not a tap. */
export const TAP_MS = 600;

export class ModifierTap {
  private down: { code: string; at: number } | null = null;

  constructor(private readonly key: string, private readonly maxMs = TAP_MS) {}

  /** A key went down: the modifier arms the tap; anything else (a chord) disarms it. */
  keydown(e: { key: string; code: string; repeat?: boolean }, now: number): void {
    if (e.key === this.key) {
      if (!e.repeat) this.down = { code: e.code, at: now };
    } else this.down = null;
  }

  /** A key came up: true when it is the modifier ending a tap. */
  keyup(e: { key: string; code: string }, now: number): boolean {
    const d = this.down;
    if (e.key !== this.key || !d) return false;
    this.down = null;
    return d.code === e.code && now - d.at <= this.maxMs;
  }

  /** A click, or the window losing focus (the key up may never come): no tap. */
  cancel(): void {
    this.down = null;
  }
}
