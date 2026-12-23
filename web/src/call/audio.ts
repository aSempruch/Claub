// The browser's microphone and loudspeaker for a call: getUserMedia with the browser's echo
// cancellation, noise suppression and gain control, and one AudioWorklet that turns the microphone
// into 640-byte frames and plays Claub's (see worklet.ts). The microphone is asked for here only,
// when a call is started or answered. It is the system default input, followed mid-call (mic.ts):
// a new stream is swapped in under the same worklet, so the call and its frames go on.
import { isIos, isStandalone } from "../push.ts";
import { Mic } from "./mic.ts";
import workletUrl from "./worklet.ts?worker&url";
import type { CallAudio } from "./session.ts";
import type { FromWorklet, ToWorklet } from "./worklet.ts";

export type MicProblem = "denied" | "missing" | "unsupported" | "failed";

export class MicError extends Error {
  constructor(readonly problem: MicProblem, message: string) {
    super(message);
  }
}

/**
 * What to do about a refused microphone. An iPhone's Home Screen app has no site settings: iOS asks
 * again on every launch (WebKit bug 327237), a new tap asks again after a refusal, and Safari's own
 * setting can refuse without asking.
 */
export function deniedWords(what: string, iosApp: boolean): string {
  return iosApp
    ? `Claub needs the microphone for ${what}. Tap again and choose Allow. If nothing asks, close Claub and reopen it, then check Settings > Apps > Safari > Microphone.`
    : `Claub needs the microphone for ${what}. Allow it in the browser's site settings.`;
}

/** Whether this browser can carry a call at all (a secure page with getUserMedia and AudioWorklet). */
export function callsSupported(): boolean {
  return typeof navigator !== "undefined" && !!navigator.mediaDevices?.getUserMedia && typeof AudioWorkletNode !== "undefined"
    && (typeof isSecureContext === "undefined" || isSecureContext);
}

export class BrowserCallAudio implements CallAudio {
  private mic: Mic | null = null;
  private ctx: AudioContext | null = null;
  private node: AudioWorkletNode | null = null;
  private source: MediaStreamAudioSourceNode | null = null;
  private onFrame: ((pcm: ArrayBuffer) => void) | null = null;
  private closed = false;

  /**
   * `dictation`: the composer's mic rather than a call. Its AudioContext is made (at the device's own
   * rate; the worklet resamples) before the microphone is asked for, while the tap that started it is
   * still the current user gesture: iOS starts a context only from one. Its words name dictation.
   */
  constructor(private opts: { dictation?: boolean } = {}) {}

  async open(): Promise<void> {
    const what = this.opts.dictation ? "dictation" : "a call";
    if (!callsSupported()) throw new MicError("unsupported", this.opts.dictation ? "This browser can't dictate." : "This browser can't make calls.");
    if (this.opts.dictation) {
      this.ctx = new AudioContext();
      void this.ctx.resume().catch(() => undefined);
    }
    const mic = new Mic(navigator.mediaDevices, (stream) => this.swap(stream));
    this.mic = mic;
    let stream: MediaStream;
    try {
      stream = await mic.open();
    } catch (e) {
      this.close();
      const name = e instanceof DOMException ? e.name : "";
      if (name === "NotAllowedError" || name === "SecurityError") throw new MicError("denied", deniedWords(what, isIos() && isStandalone()));
      if (name === "NotFoundError" || name === "OverconstrainedError") throw new MicError("missing", "No microphone found.");
      throw new MicError("failed", `The microphone didn't start: ${e instanceof Error ? e.message : String(e)}`);
    }
    if (this.closed) return this.close();
    try {
      if (this.ctx) {
        this.source = this.ctx.createMediaStreamSource(stream);
      } else {
        // 16 kHz when the browser allows it (no resampling in the worklet); some will not take a
        // microphone into a context at another rate than the device's, so the default is the fallback.
        try {
          this.ctx = new AudioContext({ sampleRate: 16000, latencyHint: "interactive" });
          this.source = this.ctx.createMediaStreamSource(stream);
        } catch {
          void this.ctx?.close();
          this.ctx = new AudioContext({ latencyHint: "interactive" });
          this.source = this.ctx.createMediaStreamSource(stream);
        }
      }
      await this.ctx.audioWorklet.addModule(workletUrl);
      if (this.closed) return this.close();
      this.node = new AudioWorkletNode(this.ctx, "claub-call", { numberOfInputs: 1, numberOfOutputs: 1, outputChannelCount: [1] });
      this.node.port.onmessage = (e: MessageEvent<FromWorklet>) => {
        if (e.data.type === "frame") this.onFrame?.(e.data.pcm);
      };
      this.source.connect(this.node);
      this.node.connect(this.ctx.destination);
      if (this.ctx.state === "suspended") {
        if (!this.opts.dictation) await this.ctx.resume();
        else {
          // Outside the tap iOS may never start it; then a second tap (a fresh gesture) will.
          await Promise.race([this.ctx.resume(), new Promise((r) => setTimeout(r, 2000))]);
          if ((this.ctx.state as AudioContextState) !== "running") throw new Error("the browser did not start the audio; tap the mic again");
        }
      }
      mic.watch();
    } catch (e) {
      this.close();
      throw new MicError("failed", `${this.opts.dictation ? "Dictation" : "Call"} audio didn't start: ${e instanceof Error ? e.message : String(e)}`);
    }
  }

  /**
   * After the page was hidden (a phone's screen locked, the app left): iOS interrupts the context and
   * may end the microphone's track. Resumes the one and reopens the other.
   */
  revive(): void {
    if (this.closed || !this.ctx) return;
    if (this.ctx.state !== "running") void this.ctx.resume().catch(() => undefined);
    if (this.mic?.track?.readyState === "ended") void this.mic.follow(true);
  }

  get echoCancelled(): boolean | null {
    const settings = this.mic?.track?.getSettings?.() as MediaTrackSettings | undefined;
    return typeof settings?.echoCancellation === "boolean" ? settings.echoCancellation : null;
  }

  get micName(): string | null {
    return this.mic?.name ?? null;
  }

  /** The default input moved: the new stream feeds the same worklet. */
  private swap(stream: MediaStream): void {
    if (!this.ctx || !this.node) return;
    const source = this.ctx.createMediaStreamSource(stream);
    source.connect(this.node);
    this.source?.disconnect();
    this.source = source;
  }

  start(onFrame: (pcm: ArrayBuffer) => void): void {
    this.onFrame = onFrame;
  }

  play(pcm: ArrayBuffer): void {
    const msg: ToWorklet = { type: "play", pcm };
    this.node?.port.postMessage(msg, [pcm]);
  }

  setMuted(muted: boolean): void {
    this.mic?.setMuted(muted);
  }

  close(): void {
    this.closed = true;
    this.onFrame = null;
    this.mic?.close();
    try {
      this.source?.disconnect();
      this.node?.disconnect();
    } catch {
      // already disconnected
    }
    if (this.node) this.node.port.onmessage = null;
    this.node = null;
    this.source = null;
    if (this.ctx && this.ctx.state !== "closed") void this.ctx.close().catch(() => undefined);
    this.ctx = null;
  }
}
