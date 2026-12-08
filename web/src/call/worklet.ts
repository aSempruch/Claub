// The call's AudioWorklet (loaded with `?worker&url`, so it is bundled with pcm.ts into one file).
// Input: the microphone at the context's rate, resampled to 16 kHz and cut into 640-byte frames,
// posted to the page. Output: the agent's frames, posted by the page, resampled to the context's
// rate and played through a small jitter buffer.
import { Framer, Jitter, RATE, Resampler, decodeS16 } from "./pcm.ts";

// The AudioWorkletGlobalScope, which TypeScript's DOM library does not describe.
declare const sampleRate: number;
declare function registerProcessor(name: string, ctor: unknown): void;
declare class AudioWorkletProcessor {
  readonly port: MessagePort;
}

export type ToWorklet = { type: "play"; pcm: ArrayBuffer } | { type: "flush" };
export type FromWorklet = { type: "frame"; pcm: ArrayBuffer };

class CallProcessor extends AudioWorkletProcessor {
  private down = new Resampler(sampleRate, RATE);
  private up = new Resampler(RATE, sampleRate);
  private framer = new Framer();
  // 60 ms before playing, at most 400 ms queued.
  private jitter = new Jitter(Math.round(sampleRate * 0.06), Math.round(sampleRate * 0.4));

  constructor() {
    super();
    this.port.onmessage = (e: MessageEvent<ToWorklet>) => {
      if (e.data.type === "play") this.jitter.write(this.up.push(decodeS16(e.data.pcm)));
      else this.jitter.clear();
    };
  }

  process(inputs: Float32Array[][], outputs: Float32Array[][]): boolean {
    const mic = inputs[0]?.[0];
    if (mic) {
      for (const frame of this.framer.push(this.down.push(mic))) {
        const msg: FromWorklet = { type: "frame", pcm: frame.buffer as ArrayBuffer };
        this.port.postMessage(msg, [msg.pcm]);
      }
    }
    const out = outputs[0];
    if (out?.[0]) {
      this.jitter.read(out[0]);
      for (let c = 1; c < out.length; c++) out[c].set(out[0]);
    }
    return true;
  }
}

registerProcessor("claub-call", CallProcessor);
