import { describe, expect, it } from "vitest";
import { deniedWords } from "../src/call/audio.ts";
import { defaultInput, defaultKey, Mic, micName, type MicMedia } from "../src/call/mic.ts";

const input = (deviceId: string, label: string, groupId = label) => ({ kind: "audioinput", deviceId, groupId, label }) as MediaDeviceInfo;
const output = (label: string) => ({ kind: "audiooutput", deviceId: "default", groupId: label, label }) as MediaDeviceInfo;

class FakeTrack {
  enabled = true;
  stopped = false;
  private listeners = new Set<() => void>();
  constructor(readonly label: string) {}
  stop() {
    this.stopped = true;
  }
  addEventListener(_: string, fn: () => void) {
    this.listeners.add(fn);
  }
  removeEventListener(_: string, fn: () => void) {
    this.listeners.delete(fn);
  }
  /** The device went away. */
  end() {
    for (const fn of [...this.listeners]) fn();
  }
}

function fakeStream(track: FakeTrack): MediaStream {
  return { getAudioTracks: () => [track], getTracks: () => [track] } as unknown as MediaStream;
}

function setup(devices: MediaDeviceInfo[]) {
  const asked: MediaStreamConstraints[] = [];
  const tracks: FakeTrack[] = [];
  const swaps: MediaStream[] = [];
  let listener: (() => void) | null = null;
  const media: MicMedia = {
    getUserMedia: async (c) => {
      asked.push(c);
      const inputs = media_.devices.filter((d) => d.kind === "audioinput");
      const d = defaultInput(media_.devices) ?? inputs[0];
      if (!d) throw new DOMException("none", "NotFoundError");
      const t = new FakeTrack(d.label);
      tracks.push(t);
      return fakeStream(t);
    },
    enumerateDevices: async () => media_.devices,
    addEventListener: (_, fn) => void (listener = fn),
    removeEventListener: (_, fn) => void (listener === fn && (listener = null)),
  };
  const media_ = { devices };
  const mic = new Mic(media, (s) => swaps.push(s));
  /** The system's devices change and the browser says so. */
  const change = async (next: MediaDeviceInfo[]) => {
    media_.devices = next;
    listener?.();
    await mic.follow(false).catch(() => undefined); // waits for the queued follow
  };
  return { mic, asked, tracks, swaps, change, listening: () => listener !== null };
}

describe("the default input", () => {
  it("is Chromium's default input entry", () => {
    expect(defaultInput([output("Speakers"), input("a", "USB Mic"), input("default", "Default - Built-in")])?.label).toBe("Default - Built-in");
    expect(defaultInput([output("Speakers"), input("a", "USB Mic")])).toBeNull();
  });

  it("changes when the default entry's group or label does", () => {
    const before = defaultKey([input("default", "Default - Built-in", "g1"), input("x", "Built-in", "g1")]);
    expect(defaultKey([input("default", "Default - Built-in", "g1"), input("x", "Built-in", "g1"), input("y", "USB", "g2")])).toBe(before);
    expect(defaultKey([input("default", "Default - USB", "g2"), input("x", "Built-in", "g1")])).not.toBe(before);
    expect(defaultKey([input("default", "Default - Built-in", "g9")])).not.toBe(before);
  });

  it("is named without Chromium's prefix", () => {
    expect(micName("Default - MacBook Pro Microphone (Built-in)")).toBe("MacBook Pro Microphone (Built-in)");
    expect(micName("MacBook Pro Microphone")).toBe("MacBook Pro Microphone");
    expect(micName("Default - Wireless microphone (3547:040e)")).toBe("Wireless microphone");
  });
});

describe("Mic", () => {
  const chromium = [input("default", "Default - MacBook Pro Microphone", "g1"), input("m", "MacBook Pro Microphone", "g1")];

  it("opens Chromium's default entry with the call's constraints", async () => {
    const { mic, asked } = setup(chromium);
    await mic.open();
    expect(asked[0].audio).toMatchObject({ deviceId: { ideal: "default" }, echoCancellation: true, noiseSuppression: true, autoGainControl: true });
    expect(mic.name).toBe("MacBook Pro Microphone");
  });

  it("asks for the microphone before anything is awaited: the tap must still count (iOS)", async () => {
    const { mic, asked } = setup([input("m", "iPhone Microphone")]);
    const opening = mic.open();
    expect(asked).toHaveLength(1);
    await opening;
    expect(mic.name).toBe("iPhone Microphone");
  });

  it("swaps to the new default when it moves, keeping mute and stopping the old track", async () => {
    const { mic, asked, tracks, swaps, change } = setup(chromium);
    await mic.open();
    mic.watch();
    mic.setMuted(true);
    await change([input("default", "Default - AirPods", "g2"), ...chromium.slice(1), input("a", "AirPods", "g2")]);
    expect(asked).toHaveLength(2);
    expect(asked[1].audio).toMatchObject({ deviceId: { ideal: "default" }, echoCancellation: true });
    expect(swaps).toHaveLength(1);
    expect(tracks[0].stopped).toBe(true);
    expect(tracks[1].stopped).toBe(false);
    expect(tracks[1].enabled).toBe(false); // still muted
    expect(mic.name).toBe("AirPods");
  });

  it("swaps nothing when a change leaves the default where it was", async () => {
    const { mic, asked, swaps, change } = setup(chromium);
    await mic.open();
    mic.watch();
    await change([...chromium, input("u", "USB Mic", "g3")]);
    await change(chromium);
    expect(asked).toHaveLength(1);
    expect(swaps).toHaveLength(0);
  });

  it("reopens the default when its track ends (unplugged)", async () => {
    const { mic, asked, tracks, swaps } = setup(chromium);
    await mic.open();
    mic.watch();
    tracks[0].end();
    await mic.follow(false);
    expect(asked).toHaveLength(2);
    expect(swaps).toHaveLength(1);
  });

  it("keeps the old track when the audio graph refuses the new stream", async () => {
    const { mic, tracks, change } = setup(chromium);
    (mic as unknown as { onSwap: () => void }).onSwap = () => {
      throw new Error("another rate");
    };
    await mic.open();
    mic.watch();
    await change([input("default", "Default - AirPods", "g2")]);
    expect(tracks[0].stopped).toBe(false);
    expect(tracks[1].stopped).toBe(true);
    expect(mic.name).toBe("MacBook Pro Microphone");
  });

  it("keeps the track it has when no input is left", async () => {
    const { mic, tracks, swaps, change } = setup(chromium);
    await mic.open();
    mic.watch();
    await change([output("Speakers")]);
    expect(swaps).toHaveLength(0);
    expect(tracks[0].stopped).toBe(false);
  });

  it("stops listening and lets go of the microphone when closed", async () => {
    const { mic, tracks, listening, change, swaps } = setup(chromium);
    await mic.open();
    mic.watch();
    mic.close();
    expect(listening()).toBe(false);
    expect(tracks[0].stopped).toBe(true);
    await change([input("default", "Default - AirPods", "g2")]);
    expect(swaps).toHaveLength(0);
  });
});

describe("a refused microphone", () => {
  it("points an iPhone to what it has, not to site settings", () => {
    expect(deniedWords("dictation", true)).toMatch(/Tap again.*Settings > Apps > Safari/);
    expect(deniedWords("dictation", true)).not.toContain("site settings");
    expect(deniedWords("a call", false)).toContain("site settings");
  });
});
