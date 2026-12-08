// A call's audio on the wire, as the Android app sends it (`audio/Pcm.kt`): 20 ms binary frames of
// 16 kHz mono signed 16-bit little-endian PCM, 640 bytes each, both ways. A muted call sends
// nothing. No DOM here: the worklet (`worklet.ts`) and the tests use the same code.

export const RATE = 16000;
export const FRAME_MS = 20;
export const FRAME_SAMPLES = (RATE * FRAME_MS) / 1000; // 320
export const FRAME_BYTES = FRAME_SAMPLES * 2; // 640

/**
 * Resamples a stream of float samples from one rate to another, chunk by chunk, keeping its place
 * between chunks. Going down (48 kHz to 16 kHz) each output sample is the mean of the input samples
 * it covers, which filters out what would otherwise fold back as noise; going up it interpolates.
 */
export class Resampler {
  readonly ratio: number;
  private pos = 0; // where the next output sample falls, in input samples from the start of `carry`
  private carry: number[] = [];

  constructor(readonly from: number, readonly to: number) {
    this.ratio = from / to;
  }

  push(input: ArrayLike<number>): Float32Array {
    if (this.from === this.to) return Float32Array.from(input);
    const buf = this.carry.length ? [...this.carry, ...Array.from(input)] : Array.from(input);
    const out: number[] = [];
    const r = this.ratio;
    if (r > 1) {
      // Down: the mean over [pos, pos + r).
      while (this.pos + r <= buf.length) {
        const start = this.pos, end = this.pos + r;
        let sum = 0, weight = 0;
        for (let i = Math.floor(start); i < Math.ceil(end); i++) {
          const w = Math.min(i + 1, end) - Math.max(i, start);
          sum += buf[i] * w;
          weight += w;
        }
        out.push(weight ? sum / weight : 0);
        this.pos += r;
      }
    } else {
      // Up: linear between neighbours.
      while (this.pos + 1 < buf.length) {
        const i = Math.floor(this.pos), f = this.pos - i;
        out.push(buf[i] * (1 - f) + buf[i + 1] * f);
        this.pos += r;
      }
    }
    const keep = Math.floor(this.pos);
    this.carry = buf.slice(keep);
    this.pos -= keep;
    return Float32Array.from(out);
  }
}

/** Float samples (-1..1) to s16le bytes. */
export function encodeS16(samples: ArrayLike<number>): Uint8Array {
  const out = new Uint8Array(samples.length * 2);
  const view = new DataView(out.buffer);
  for (let i = 0; i < samples.length; i++) {
    const s = Math.max(-1, Math.min(1, samples[i]));
    view.setInt16(i * 2, s < 0 ? Math.round(s * 0x8000) : Math.round(s * 0x7fff), true);
  }
  return out;
}

/** s16le bytes to float samples; a trailing odd byte is ignored. */
export function decodeS16(bytes: ArrayBuffer | Uint8Array): Float32Array {
  const u8 = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
  const view = new DataView(u8.buffer, u8.byteOffset, u8.byteLength);
  const n = Math.floor(u8.byteLength / 2);
  const out = new Float32Array(n);
  for (let i = 0; i < n; i++) out[i] = view.getInt16(i * 2, true) / 0x8000;
  return out;
}

/** Cuts a stream of 16 kHz float samples into exact 640-byte frames, keeping the remainder for the next push. */
export class Framer {
  private pending = new Float32Array(FRAME_SAMPLES);
  private filled = 0;

  push(samples: ArrayLike<number>): Uint8Array[] {
    const frames: Uint8Array[] = [];
    let at = 0;
    while (at < samples.length) {
      const n = Math.min(FRAME_SAMPLES - this.filled, samples.length - at);
      for (let i = 0; i < n; i++) this.pending[this.filled + i] = samples[at + i];
      this.filled += n;
      at += n;
      if (this.filled === FRAME_SAMPLES) {
        frames.push(encodeS16(this.pending));
        this.filled = 0;
      }
    }
    return frames;
  }
}

/** Root-mean-square of a frame of s16le audio, 0..1: how loud the agent is. */
export function level(bytes: ArrayBuffer | Uint8Array): number {
  const s = decodeS16(bytes);
  if (!s.length) return 0;
  let sum = 0;
  for (const x of s) sum += x * x;
  return Math.sqrt(sum / s.length);
}

/** A level (RMS 0..1) on a meter's 0..1 scale: -60 dBFS is empty, 0 dBFS full. */
export function meter(rms: number): number {
  if (rms <= 0) return 0;
  return Math.min(1, Math.max(0, (20 * Math.log10(rms) + 60) / 60));
}

/**
 * The playback queue: smooths frames that arrive in bursts. It waits until `primeSamples` are
 * queued before playing (and again after running dry), plays silence when empty, and drops the
 * oldest samples beyond `maxSamples` so the delay stays bounded.
 */
export class Jitter {
  private chunks: Float32Array[] = [];
  private head = 0; // read position in chunks[0]
  private queued = 0;
  private primed = false;

  constructor(readonly primeSamples: number, readonly maxSamples: number) {}

  get size(): number {
    return this.queued;
  }

  write(samples: Float32Array): void {
    if (!samples.length) return;
    this.chunks.push(samples);
    this.queued += samples.length;
    while (this.queued > this.maxSamples && this.chunks.length) {
      const first = this.chunks[0];
      const drop = Math.min(first.length - this.head, this.queued - this.maxSamples);
      this.head += drop;
      this.queued -= drop;
      if (this.head >= first.length) {
        this.chunks.shift();
        this.head = 0;
      }
    }
    if (this.queued >= this.primeSamples) this.primed = true;
  }

  /** Fills `out` with what is queued, or silence. */
  read(out: Float32Array): void {
    if (!this.primed) {
      out.fill(0);
      return;
    }
    let i = 0;
    while (i < out.length && this.chunks.length) {
      const first = this.chunks[0];
      const n = Math.min(out.length - i, first.length - this.head);
      out.set(first.subarray(this.head, this.head + n), i);
      i += n;
      this.head += n;
      this.queued -= n;
      if (this.head >= first.length) {
        this.chunks.shift();
        this.head = 0;
      }
    }
    if (i < out.length) {
      out.fill(0, i);
      this.primed = false; // ran dry: wait for a little to queue up again
    }
  }

  clear(): void {
    this.chunks = [];
    this.head = 0;
    this.queued = 0;
    this.primed = false;
  }
}
