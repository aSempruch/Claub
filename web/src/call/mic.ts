// The call's microphone: always the system's default input, followed while the call runs.
//
// - Chromium lists a `default` audioinput that stands for the system default; the microphone is
//   opened on it (`deviceId: {exact: "default"}`). Without that entry (other browsers) it is
//   opened with no deviceId, and only a track that ends is reopened.
// - A `devicechange` that moves the `default` entry to another device (its group or label
//   changed), or the track ending (its device was unplugged), opens the default again and hands
//   the new stream over (`onSwap`) before the old track stops; mute carries over. A change that
//   leaves the default where it was swaps nothing.
// No DOM: `MicMedia` is the part of `navigator.mediaDevices` it uses, so tests can stand in for it.

export interface MicMedia {
  getUserMedia(constraints: MediaStreamConstraints): Promise<MediaStream>;
  enumerateDevices(): Promise<MediaDeviceInfo[]>;
  addEventListener(type: "devicechange", fn: () => void): void;
  removeEventListener(type: "devicechange", fn: () => void): void;
}

const AUDIO: MediaTrackConstraints = { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 };

type Device = Pick<MediaDeviceInfo, "kind" | "deviceId" | "groupId" | "label">;

/** Chromium's `default` audioinput, which stands for the system default. */
export function defaultInput(devices: Device[]): Device | null {
  return devices.find((d) => d.kind === "audioinput" && d.deviceId === "default") ?? null;
}

/** Which device the default is on, to compare across a `devicechange`; null when none is listed. */
export function defaultKey(devices: Device[]): string | null {
  const d = defaultInput(devices);
  return d ? `${d.groupId}|${d.label}` : null;
}

/** A device's name without Chromium's "Default - " prefix or its USB id suffix (" (3547:040e)"). */
export function micName(label: string): string {
  return label.replace(/^Default - /, "").replace(/\s*\([0-9a-f]{4}:[0-9a-f]{4}\)$/i, "");
}

export class Mic {
  stream: MediaStream | null = null;
  private muted = false;
  private closed = false;
  private on: string | null = null;
  private following: Promise<void> = Promise.resolve();
  private readonly changed = () => void this.follow(false);
  private readonly ended = () => void this.follow(true);

  constructor(private media: MicMedia, private onSwap: (stream: MediaStream) => void) {}

  /** The track's device name, as the call bar shows it. */
  get name(): string | null {
    const label = this.track?.label;
    return label ? micName(label) : null;
  }

  get track(): MediaStreamTrack | null {
    return this.stream?.getAudioTracks()[0] ?? null;
  }

  /** Opens the default input. Throws what getUserMedia throws. */
  async open(): Promise<MediaStream> {
    const { stream, key } = await this.acquire();
    this.use(stream, key);
    return stream;
  }

  /** Starts following the default (once the stream is wired up). */
  watch(): void {
    if (!this.closed) this.media.addEventListener("devicechange", this.changed);
  }

  setMuted(muted: boolean): void {
    this.muted = muted;
    for (const t of this.stream?.getAudioTracks() ?? []) t.enabled = !muted;
  }

  close(): void {
    this.closed = true;
    this.media.removeEventListener("devicechange", this.changed);
    this.track?.removeEventListener("ended", this.ended);
    for (const t of this.stream?.getTracks() ?? []) t.stop();
    this.stream = null;
  }

  /** Reopens the default if it moved to another device (or, `force`, the track ended). One at a time. */
  follow(force: boolean): Promise<void> {
    this.following = this.following.then(async () => {
      if (this.closed) return;
      if (!force && (await this.key()) === this.on) return;
      let next;
      try {
        next = await this.acquire();
      } catch {
        return; // no input now: keep what there is; the next devicechange tries again
      }
      if (this.closed) {
        for (const t of next.stream.getTracks()) t.stop();
        return;
      }
      for (const t of next.stream.getAudioTracks()) t.enabled = !this.muted;
      try {
        this.onSwap(next.stream);
      } catch {
        for (const t of next.stream.getTracks()) t.stop(); // the audio graph would not take it: keep the old one
        return;
      }
      const old = this.stream;
      old?.getAudioTracks()[0]?.removeEventListener("ended", this.ended);
      this.use(next.stream, next.key);
      for (const t of old?.getTracks() ?? []) t.stop();
    });
    return this.following;
  }

  private async key(): Promise<string | null> {
    try {
      return defaultKey(await this.media.enumerateDevices());
    } catch {
      return null;
    }
  }

  private async acquire(): Promise<{ stream: MediaStream; key: string | null }> {
    let devices: Device[] = [];
    try {
      devices = await this.media.enumerateDevices();
    } catch {
      // unknown: the browser's default
    }
    const stream = await this.media.getUserMedia({ audio: defaultInput(devices) ? { ...AUDIO, deviceId: { exact: "default" } } : AUDIO });
    // Labels and the default's entry are only complete once the browser may use the microphone.
    return { stream, key: (await this.key()) ?? defaultKey(devices) };
  }

  private use(stream: MediaStream, key: string | null): void {
    this.stream = stream;
    this.on = key;
    this.setMuted(this.muted);
    this.track?.addEventListener("ended", this.ended);
  }
}
