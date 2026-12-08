// The key engine: turns key presses into actions the way Neovim with which-key does. Keys of a
// sequence are tapped one after another (`<leader>ff` is Space, f, f); a count may come first
// (`5j`); after a short pause in the middle of a sequence a menu of what can follow is shown. It
// knows nothing of the DOM or of what the actions do.

export interface Binding {
  /** Vim notation: `gg`, `<leader>ff`, `<C-d>`, `]n`. */
  keys: string;
  action: string;
}

export interface KeyState {
  /** The keys of the sequence typed so far. */
  pending: string[];
  count: number | null;
  /** The pause passed: show what can follow. */
  menu: boolean;
}

export interface MenuEntry {
  key: string;
  /** An action id, or null when more keys follow (a group). */
  action: string | null;
  /** The sequence up to and including this key. */
  prefix: string[];
}

export interface EngineOptions {
  menuDelayMs?: number;
  onAction: (action: string, count: number | null) => void;
  onState?: (state: KeyState) => void;
  setTimer?: (fn: () => void, ms: number) => unknown;
  clearTimer?: (handle: unknown) => void;
}

/** `<leader>ff` to ["<leader>", "f", "f"]. */
export function parseKeys(keys: string): string[] {
  const out: string[] = [];
  for (let i = 0; i < keys.length; i++) {
    if (keys[i] === "<") {
      const end = keys.indexOf(">", i + 2);
      if (end > 0) {
        out.push(keys.slice(i, end + 1));
        i = end;
        continue;
      }
    }
    out.push(keys[i]);
  }
  return out;
}

export class KeyEngine {
  private bindings: { tokens: string[]; action: string }[];
  private opts: EngineOptions;
  private pending: string[] = [];
  private digits = "";
  private menu = false;
  private timer: unknown = null;

  constructor(bindings: Binding[], opts: EngineOptions) {
    this.bindings = bindings.map((b) => ({ tokens: parseKeys(b.keys), action: b.action }));
    this.opts = opts;
    for (const a of this.bindings) {
      for (const b of this.bindings) {
        if (a !== b && a.tokens.length <= b.tokens.length && a.tokens.every((t, i) => b.tokens[i] === t)) {
          throw new Error(`key bindings overlap: ${a.tokens.join("")} (${a.action}) and ${b.tokens.join("")} (${b.action})`);
        }
      }
    }
  }

  get state(): KeyState {
    return { pending: [...this.pending], count: this.digits ? Number(this.digits) : null, menu: this.menu };
  }

  /** A sequence or a count is under way: the next key belongs to it. */
  get busy(): boolean {
    return this.pending.length > 0 || this.digits !== "";
  }

  /** One key. True when the engine used it (the caller then stops the browser's own handling). */
  press(token: string): boolean {
    if (token === "<esc>" && this.busy) {
      this.reset();
      return true;
    }
    if (this.pending.length === 0 && /^[0-9]$/.test(token) && (this.digits !== "" || token !== "0")) {
      this.digits = (this.digits + token).slice(0, 4);
      this.emit();
      return true;
    }
    const tried = [...this.pending, token];
    const matches = this.bindings.filter((b) => tried.every((t, i) => b.tokens[i] === t));
    if (matches.length === 0) {
      const was = this.busy;
      this.reset();
      return was; // a wrong key ends the sequence and is swallowed; a stray key is not ours
    }
    const exact = matches.find((b) => b.tokens.length === tried.length);
    if (exact) {
      const count = this.digits ? Number(this.digits) : null;
      this.reset();
      this.opts.onAction(exact.action, count);
      return true;
    }
    this.pending = tried;
    this.arm();
    this.emit();
    return true;
  }

  /** Back one key in the menu (Backspace), as which-key does. */
  back(): boolean {
    if (!this.pending.length) return false;
    this.pending = this.pending.slice(0, -1);
    if (!this.pending.length) this.reset();
    else this.emit();
    return true;
  }

  reset(): void {
    const was = this.busy || this.menu;
    this.pending = [];
    this.digits = "";
    this.menu = false;
    this.disarm();
    if (was) this.emit();
  }

  /** What may follow the keys typed so far, in the bindings' order. */
  menuEntries(pending: string[] = this.pending): MenuEntry[] {
    const seen = new Map<string, MenuEntry>();
    for (const b of this.bindings) {
      if (b.tokens.length <= pending.length || !pending.every((t, i) => b.tokens[i] === t)) continue;
      const key = b.tokens[pending.length];
      const last = b.tokens.length === pending.length + 1;
      if (!seen.has(key)) seen.set(key, { key, action: last ? b.action : null, prefix: [...pending, key] });
    }
    return [...seen.values()];
  }

  private arm(): void {
    if (this.menu) return;
    this.disarm();
    const set = this.opts.setTimer ?? ((fn, ms) => setTimeout(fn, ms));
    this.timer = set(() => {
      this.timer = null;
      if (!this.pending.length) return;
      this.menu = true;
      this.emit();
    }, this.opts.menuDelayMs ?? 350);
  }

  private disarm(): void {
    if (this.timer === null) return;
    (this.opts.clearTimer ?? ((h) => clearTimeout(h as ReturnType<typeof setTimeout>)))(this.timer);
    this.timer = null;
  }

  private emit(): void {
    this.opts.onState?.(this.state);
  }
}

// ------------------------------------------------------------ from the browser's events

export interface KeyEventLike {
  key: string;
  ctrlKey: boolean;
  metaKey: boolean;
  altKey: boolean;
  shiftKey: boolean;
  isComposing?: boolean;
}

const NAMED: Record<string, string> = {
  " ": "<leader>", Escape: "<esc>", Enter: "<cr>", ArrowDown: "j", ArrowUp: "k", ArrowLeft: "h", ArrowRight: "l",
  Backspace: "<bs>", Tab: "<tab>",
};

/** The engine's name for a key press, or null for one that is not a command (Cmd and Option chords, bare modifiers). */
export function tokenOf(e: KeyEventLike): string | null {
  if (e.metaKey || e.altKey || e.isComposing) return null;
  if (["Shift", "Control", "Alt", "Meta", "CapsLock", "Dead", "Process"].includes(e.key)) return null;
  if (e.ctrlKey) {
    if (e.key === "[") return "<esc>"; // the same key as Esc in his editor
    if (e.key.length !== 1) return null;
    return e.shiftKey ? `<C-S-${e.key.toLowerCase()}>` : `<C-${e.key.toLowerCase()}>`;
  }
  if (NAMED[e.key]) return NAMED[e.key];
  return e.key.length === 1 ? e.key : null;
}

export interface TargetLike {
  tagName?: string;
  isContentEditable?: boolean;
  type?: string;
}

/** The event's target takes text: keys there are typing, not commands. */
export function isTyping(target: TargetLike | null | undefined): boolean {
  if (!target) return false;
  const tag = (target.tagName ?? "").toUpperCase();
  if (tag === "TEXTAREA" || tag === "SELECT" || target.isContentEditable) return true;
  if (tag === "INPUT") return !["checkbox", "radio", "button", "submit", "range", "color"].includes(target.type ?? "text");
  return false;
}
