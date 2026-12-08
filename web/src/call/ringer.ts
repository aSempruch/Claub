// The tab's ring while a call rings: two soft tones every 3 s, and the page title says so. The
// browser lets a page play sound only after Alan has used it (clicked or typed); before that the
// ring is silent and the bar and the title alone show the call.

export class Ringer {
  private ctx: AudioContext | null = null;
  private timer: ReturnType<typeof setInterval> | null = null;
  private title: string | null = null;
  private blink: ReturnType<typeof setInterval> | null = null;

  start(name: string): void {
    if (this.timer) return;
    try {
      this.ctx = new AudioContext();
      const beep = () => this.tone();
      beep();
      this.timer = setInterval(beep, 3000);
    } catch {
      this.timer = setInterval(() => undefined, 3000);
    }
    this.title = document.title;
    let on = false;
    this.blink = setInterval(() => {
      on = !on;
      document.title = on ? `Incoming call · ${name}` : this.title ?? "Claub";
    }, 1000);
  }

  private tone(): void {
    const ctx = this.ctx;
    if (!ctx || ctx.state === "closed") return;
    if (ctx.state === "suspended") void ctx.resume().catch(() => undefined);
    const t = ctx.currentTime;
    for (const [at, freq] of [[0, 660], [0.35, 880]] as const) {
      const osc = ctx.createOscillator(), gain = ctx.createGain();
      osc.frequency.value = freq;
      gain.gain.setValueAtTime(0, t + at);
      gain.gain.linearRampToValueAtTime(0.12, t + at + 0.03);
      gain.gain.linearRampToValueAtTime(0, t + at + 0.3);
      osc.connect(gain).connect(ctx.destination);
      osc.start(t + at);
      osc.stop(t + at + 0.32);
    }
  }

  stop(): void {
    if (this.timer) clearInterval(this.timer);
    if (this.blink) clearInterval(this.blink);
    this.timer = this.blink = null;
    if (this.title !== null) document.title = this.title;
    this.title = null;
    if (this.ctx && this.ctx.state !== "closed") void this.ctx.close().catch(() => undefined);
    this.ctx = null;
  }
}
