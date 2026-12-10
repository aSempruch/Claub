// The files picked for a message not sent yet, per message box (a conversation id or `draft:<topic>`).
// Each is uploaded (`POST /uploads`) as soon as it is picked, so a refusal shows before the send; the
// send then names the uploads by id. They live only in memory: an upload nothing claims is dropped by
// the server after a day, and a reload starts the box without them.
//
// A dictation takes the files of its box at Stop and send (`claim`, 2026-12-10): they keep showing
// there, but a typed send leaves them alone, and its message goes once they are uploaded. The ones
// that went leave the box (`took`); a failed one stays there, the box's own again (`release`).
import type { Attachment, Limits } from "@protocol";

export interface Picked {
  key: string;
  name: string;
  size: number;
  state: "uploading" | "ready" | "failed";
  error: string | null;
  /** The server's record once uploaded. */
  attachment: Attachment | null;
  /** The dictation (its id) that sends it; none: the box's next send. */
  owner?: number;
}

export type Uploader = (file: Blob, name: string) => Promise<Attachment>;

const MiB = 1024 * 1024;

export function sizeText(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < MiB) return `${Math.round(bytes / 1024)} KB`;
  return `${(bytes / MiB).toFixed(bytes < 10 * MiB ? 1 : 0)} MB`;
}

/**
 * Whether a paste attaches its files rather than pasting its text. Apps like Excel, Word, Notes and
 * Slack put a picture of the selection on the clipboard beside its text; that paste is the text. A
 * paste is its files only when it carries no text, or the text is just the files' names (a copied
 * file in Finder).
 */
export function pastesFiles(text: string, names: string[]): boolean {
  if (names.length === 0) return false;
  const t = text.trim();
  if (!t) return true;
  const words = t.split(/\s*[\r\n]+\s*/);
  return words.length === names.length && words.every((w) => names.includes(w)) || t === names.join(" ");
}

export class Attaching {
  private boxes = new Map<string, Picked[]>();
  private counter = 0;
  constructor(private upload: Uploader, private limits: () => Limits | null, private changed: () => void) {}

  of(box: string): Picked[] {
    return this.boxes.get(box) ?? [];
  }

  /** Whether the box's files (a dictation's: `owner`) are all uploaded (none still going); failed ones are left out of a send. */
  settled(box: string, owner?: number): boolean {
    return !this.of(box).some((p) => p.owner === owner && p.state === "uploading");
  }

  /** The uploads a send from the box (a dictation's: `owner`) names. */
  ready(box: string, owner?: number): Attachment[] {
    return this.of(box).flatMap((p) => (p.owner === owner && p.state === "ready" && p.attachment ? [p.attachment] : []));
  }

  /** The dictation `owner` stopped: the box's files picked so far go with it. */
  claim(box: string, owner: number): void {
    this.update(box, (p) => (p.owner === undefined && p.state !== "failed" ? { ...p, owner } : p));
  }

  /** The dictation `owner` was sent: the files that went with it leave the box. */
  took(box: string, owner: number): void {
    this.set(box, this.of(box).filter((p) => !(p.owner === owner && p.state === "ready")));
  }

  /** The dictation `owner` is over: what is left of its files (failed, or it sent nothing) is the box's again. */
  release(box: string, owner: number): void {
    if (!this.of(box).some((p) => p.owner === owner)) return;
    this.update(box, (p) => (p.owner === owner ? { ...p, owner: undefined } : p));
  }

  /** Picks files for the box and starts uploading each; one over the limits fails at once, unsent. */
  add(box: string, files: Iterable<File>): void {
    const limits = this.limits();
    const list = [...this.of(box)];
    // A dictation's files go in its own message: the limits count the rest.
    const mine = (q: Picked) => q.state !== "failed" && q.owner === undefined;
    for (const file of files) {
      const p: Picked = { key: `f${++this.counter}`, name: file.name || "file", size: file.size, state: "uploading", error: null, attachment: null };
      const kept = list.filter(mine).length;
      if (limits && kept >= limits.message_files) {
        p.state = "failed";
        p.error = `A message takes at most ${limits.message_files} files.`;
      } else if (limits && file.size > limits.upload_bytes) {
        p.state = "failed";
        p.error = `Over ${sizeText(limits.upload_bytes)}.`;
      } else if (limits && list.reduce((n, q) => n + (mine(q) ? q.size : 0), 0) + file.size > limits.message_bytes) {
        p.state = "failed";
        p.error = `A message takes at most ${sizeText(limits.message_bytes)} of files.`;
      }
      list.push(p);
      if (p.state === "uploading") void this.start(box, p.key, file, p.name);
    }
    this.boxes.set(box, list);
    this.changed();
  }

  remove(box: string, key: string): void {
    this.set(box, this.of(box).filter((p) => p.key !== key));
  }

  /** The box was sent: its files go with the message (not those a dictation sends). */
  clear(box: string): void {
    if (!this.boxes.has(box)) return;
    this.set(box, this.of(box).filter((p) => p.owner !== undefined));
  }

  private update(box: string, f: (p: Picked) => Picked): void {
    if (!this.boxes.has(box)) return;
    this.set(box, this.of(box).map(f));
  }

  private set(box: string, list: Picked[]): void {
    if (list.length) this.boxes.set(box, list);
    else this.boxes.delete(box);
    this.changed();
  }

  private async start(box: string, key: string, file: Blob, name: string): Promise<void> {
    let patch: Partial<Picked>;
    try {
      patch = { state: "ready", attachment: await this.upload(file, name) };
    } catch (e) {
      patch = { state: "failed", error: e instanceof Error ? e.message : String(e) };
    }
    const list = this.boxes.get(box);
    if (!list?.some((p) => p.key === key)) return; // removed or sent meanwhile
    this.boxes.set(box, list.map((p) => (p.key === key ? { ...p, ...patch } : p)));
    this.changed();
  }
}
