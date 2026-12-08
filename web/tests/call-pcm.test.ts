import { describe, expect, it } from "vitest";
import { FRAME_BYTES, FRAME_SAMPLES, Framer, Jitter, Resampler, decodeS16, encodeS16, level, meter } from "../src/call/pcm.ts";

describe("the call's audio frames", () => {
  it("are 20 ms of 16 kHz mono s16le: 640 bytes", () => {
    expect(FRAME_SAMPLES).toBe(320);
    expect(FRAME_BYTES).toBe(640);
  });

  it("encodes little-endian, clamped, and decodes back", () => {
    const bytes = encodeS16([0, 1, -1, 0.5, 2, -2]);
    const view = new DataView(bytes.buffer);
    expect([0, 1, 2, 3, 4, 5].map((i) => view.getInt16(i * 2, true))).toEqual([0, 32767, -32768, 16384, 32767, -32768]);
    expect(bytes[2]).toBe(0xff); // low byte first
    expect(bytes[3]).toBe(0x7f);
    const back = decodeS16(bytes);
    expect(back[1]).toBeCloseTo(1, 3);
    expect(back[2]).toBe(-1);
    expect(back[3]).toBeCloseTo(0.5, 3);
  });

  it("cuts any chunk sizes into exact frames and keeps the remainder", () => {
    const f = new Framer();
    expect(f.push(new Float32Array(128))).toHaveLength(0);
    expect(f.push(new Float32Array(128))).toHaveLength(0);
    const out = f.push(new Float32Array(128)); // 384 = one frame and 64 over
    expect(out).toHaveLength(1);
    expect(out[0].byteLength).toBe(640);
    expect(f.push(new Float32Array(256 + 640))).toHaveLength(3); // 64 + 896 = 960 = 3 frames
  });

  it("resamples 48 kHz down to 16 kHz in chunks, keeping a tone's level and the sample count", () => {
    const r = new Resampler(48000, 16000);
    let total = 0;
    const out: number[] = [];
    for (let chunk = 0; chunk < 375; chunk++) { // 375 × 128 = 48000 samples, one second
      const input = new Float32Array(128);
      for (let i = 0; i < 128; i++) input[i] = 0.5 * Math.sin((2 * Math.PI * 440 * (chunk * 128 + i)) / 48000);
      const o = r.push(input);
      total += o.length;
      out.push(...o);
    }
    expect(Math.abs(total - 16000)).toBeLessThanOrEqual(1);
    const rms = Math.sqrt(out.slice(100).reduce((s, x) => s + x * x, 0) / (out.length - 100));
    expect(rms).toBeGreaterThan(0.33); // 0.5 / √2 ≈ 0.354, a little lost to the averaging
    expect(rms).toBeLessThan(0.36);
  });

  it("resamples 44.1 kHz down and 16 kHz up with the right counts", () => {
    const down = new Resampler(44100, 16000);
    let n = 0;
    for (let i = 0; i < 100; i++) n += down.push(new Float32Array(441)).length;
    expect(Math.abs(n - 16000)).toBeLessThanOrEqual(1);
    const up = new Resampler(16000, 48000);
    let m = 0;
    for (let i = 0; i < 50; i++) m += up.push(new Float32Array(320)).length;
    expect(Math.abs(m - 48000)).toBeLessThanOrEqual(3);
  });

  it("passes the samples through when the rates match", () => {
    expect(Array.from(new Resampler(16000, 16000).push([0.1, 0.2]))).toEqual([Math.fround(0.1), Math.fround(0.2)]);
  });

  it("measures how loud a frame is", () => {
    expect(level(new Uint8Array(640))).toBe(0);
    expect(level(encodeS16(new Float32Array(320).fill(0.5)))).toBeCloseTo(0.5, 2);
    // on the meter: -60 dBFS and below empty, 0 dBFS full, -30 dBFS half
    expect(meter(0)).toBe(0);
    expect(meter(0.0005)).toBe(0);
    expect(meter(1)).toBe(1);
    expect(meter(10 ** (-30 / 20))).toBeCloseTo(0.5, 5);
  });
});

describe("the playback queue", () => {
  it("waits to be primed, plays, plays silence when dry and primes again", () => {
    const j = new Jitter(4, 100);
    const out = new Float32Array(3);
    j.write(Float32Array.from([1, 2, 3]));
    j.read(out);
    expect(Array.from(out)).toEqual([0, 0, 0]); // 3 < 4: not yet
    j.write(Float32Array.from([4, 5]));
    j.read(out);
    expect(Array.from(out)).toEqual([1, 2, 3]);
    j.read(out);
    expect(Array.from(out)).toEqual([4, 5, 0]); // ran dry
    j.write(Float32Array.from([6]));
    j.read(out);
    expect(Array.from(out)).toEqual([0, 0, 0]); // primes again first
  });

  it("drops the oldest samples beyond its limit", () => {
    const j = new Jitter(1, 4);
    j.write(Float32Array.from([1, 2, 3]));
    j.write(Float32Array.from([4, 5, 6]));
    expect(j.size).toBe(4);
    const out = new Float32Array(4);
    j.read(out);
    expect(Array.from(out)).toEqual([3, 4, 5, 6]);
  });
});
