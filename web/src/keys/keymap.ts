// Every key, from section 8 of the shared client design. One table: the engine reads the keys,
// the which-key menu and the help picker read the labels, and `ui/actions.ts` gives each id its
// meaning. An action with no keys is reachable from the help picker and with the mouse.

export interface KeyDef {
  id: string;
  keys: string[];
  label: string;
  section: "Moving" | "Next and previous" | "Finding" | "Pins" | "Conversation" | "Topic" | "Call" | "Acting" | "View";
  /** Takes a count (`5j`). */
  count?: boolean;
}

export const KEYMAP: KeyDef[] = [
  // Moving
  { id: "down", keys: ["j"], label: "Next row (in a conversation: scroll down)", section: "Moving", count: true },
  { id: "up", keys: ["k"], label: "Previous row (in a conversation: scroll up)", section: "Moving", count: true },
  { id: "first", keys: ["gg"], label: "First row (in a conversation: the top)", section: "Moving" },
  { id: "last", keys: ["G"], label: "Last row (in a conversation: the end)", section: "Moving" },
  { id: "half-down", keys: ["<C-d>"], label: "Half a pane down", section: "Moving" },
  { id: "half-up", keys: ["<C-u>"], label: "Half a pane up", section: "Moving" },
  { id: "page-down", keys: ["<C-f>"], label: "A full pane down", section: "Moving" },
  { id: "page-up", keys: ["<C-b>"], label: "A full pane up", section: "Moving" },
  { id: "screen-top", keys: [], label: "Top visible row", section: "Moving" },
  { id: "screen-middle", keys: ["M"], label: "Middle visible row", section: "Moving" },
  { id: "screen-bottom", keys: [], label: "Bottom visible row", section: "Moving" },
  { id: "scroll-middle", keys: ["zz"], label: "Scroll the row to the middle", section: "Moving" },
  { id: "scroll-top", keys: ["zt"], label: "Scroll the row to the top", section: "Moving" },
  { id: "scroll-bottom", keys: ["zb"], label: "Scroll the row to the bottom", section: "Moving" },
  { id: "pane-left", keys: ["<C-h>"], label: "Focus the pane to the left", section: "Moving" },
  { id: "pane-right", keys: ["<C-l>"], label: "Focus the pane to the right", section: "Moving" },
  { id: "focus-box", keys: ["<C-j>"], label: "Focus the message box", section: "Moving" },
  { id: "focus-messages", keys: ["<C-k>"], label: "Focus the messages", section: "Moving" },
  { id: "open", keys: ["<cr>"], label: "Open the row (an open conversation: go into it)", section: "Moving" },
  { id: "unfold", keys: ["l"], label: "Unfold the topic (a conversation: open it)", section: "Moving" },
  { id: "fold-or-parent", keys: ["h"], label: "Fold the topic, or go to its parent", section: "Moving" },
  { id: "fold-toggle", keys: ["za"], label: "Toggle the fold", section: "Moving" },
  { id: "fold-open", keys: ["zo"], label: "Open the fold", section: "Moving" },
  { id: "fold-close", keys: ["zc"], label: "Close the fold", section: "Moving" },
  { id: "fold-all", keys: ["zM"], label: "Fold everything", section: "Moving" },
  { id: "unfold-all", keys: ["zR"], label: "Unfold everything", section: "Moving" },
  { id: "parent", keys: ["-"], label: "Go to the parent topic", section: "Moving" },
  { id: "flash", keys: ["s"], label: "Flash jump: type the text, then its label", section: "Moving" },
  { id: "back", keys: ["<C-o>"], label: "Back through the places visited", section: "Moving" },
  { id: "forward", keys: ["<C-i>"], label: "Forward through the places visited", section: "Moving" },

  // Next and previous
  { id: "next-needs", keys: ["]n"], label: "Next conversation that needs you", section: "Next and previous" },
  { id: "prev-needs", keys: ["[n"], label: "Previous conversation that needs you", section: "Next and previous" },
  { id: "next-unread", keys: ["]u"], label: "Next unread conversation", section: "Next and previous" },
  { id: "prev-unread", keys: ["[u"], label: "Previous unread conversation", section: "Next and previous" },
  { id: "next-running", keys: ["]r"], label: "Next running conversation", section: "Next and previous" },
  { id: "prev-running", keys: ["[r"], label: "Previous running conversation", section: "Next and previous" },
  { id: "next-topic", keys: ["]t"], label: "Next sibling topic", section: "Next and previous" },
  { id: "prev-topic", keys: ["[t"], label: "Previous sibling topic", section: "Next and previous" },
  { id: "next-conversation", keys: ["]c"], label: "Next conversation in the topic", section: "Next and previous" },
  { id: "prev-conversation", keys: ["[c"], label: "Previous conversation in the topic", section: "Next and previous" },
  { id: "next-mine", keys: ["]m"], label: "Next message from you", section: "Next and previous" },
  { id: "prev-mine", keys: ["[m"], label: "Previous message from you", section: "Next and previous" },
  { id: "repeat", keys: [";"], label: "Repeat the last bracket move", section: "Next and previous" },
  { id: "repeat-back", keys: [","], label: "Repeat the last bracket move, backward", section: "Next and previous" },

  // Finding
  { id: "find-topic", keys: ["<leader>ff"], label: "Find a topic", section: "Finding" },
  { id: "find-live", keys: ["<leader>fb"], label: "Find among live conversations", section: "Finding" },
  { id: "find-conversation", keys: ["<leader>fc"], label: "Find any conversation", section: "Finding" },
  { id: "find-said", keys: ["<leader>fg"], label: "Search what was said", section: "Finding" },
  { id: "find-here", keys: ["<leader>f/"], label: "Search inside this conversation", section: "Finding" },
  { id: "find-recent", keys: ["<leader>fr"], label: "Recently opened conversations", section: "Finding" },
  { id: "help", keys: ["<leader>fh"], label: "Help: every key", section: "Finding" },
  { id: "filter", keys: ["/"], label: "Filter the pane's rows", section: "Finding" },
  { id: "filter-next", keys: ["n"], label: "Next match", section: "Finding" },
  { id: "filter-prev", keys: ["N"], label: "Previous match", section: "Finding" },

  // Pins
  { id: "pin-toggle", keys: ["<leader>ha"], label: "Pin or unpin", section: "Pins" },
  { id: "pin-1", keys: ["<leader>h1"], label: "Go to pin 1", section: "Pins" },
  { id: "pin-2", keys: ["<leader>h2"], label: "Go to pin 2", section: "Pins" },
  { id: "pin-3", keys: ["<leader>h3"], label: "Go to pin 3", section: "Pins" },
  { id: "pin-4", keys: ["<leader>h4"], label: "Go to pin 4", section: "Pins" },
  { id: "pin-list", keys: ["<leader>hh"], label: "The pin list: reorder or remove", section: "Pins" },
  { id: "pin-prev", keys: ["<C-S-p>"], label: "Previous pin", section: "Pins" },
  { id: "pin-next", keys: ["<C-S-n>"], label: "Next pin", section: "Pins" },

  // Acting
  { id: "insert", keys: ["i", "a"], label: "Write a message", section: "Acting" },
  { id: "escape", keys: ["<esc>"], label: "Leave the message box, close a menu, clear a filter", section: "Acting" },
  { id: "stop", keys: ["<C-c>"], label: "Stop the running turn", section: "Acting" },
  // A bare key, not under the leader: Alan presses it all day (2026-12-10). It starts and it stops (Stop and send).
  { id: "dictate", keys: ["d"], label: "Dictate: start, or stop and send", section: "Acting" },
  { id: "toggle-read", keys: ["<leader><leader>"], label: "Read or unread", section: "Acting" },
  { id: "needs-you", keys: ["<leader>xx"], label: "Jump to what needs you (in Recent)", section: "Acting" },
  { id: "ask", keys: ["<leader>a"], label: "Ask: Claub sends it where it belongs", section: "Acting" },
  { id: "mode-toggle", keys: ["<leader>m"], label: "Switch Home between the agents and system mode", section: "Acting" },
  // Shift-h and Shift-l switch tabs, as they switch buffers in his editor (Alan, 2026-12-02); vim's H and L lost their keys for it.
  { id: "mode-left", keys: ["H"], label: "The tab to the left (Agents)", section: "Acting" },
  { id: "mode-right", keys: ["L"], label: "The tab to the right (system mode)", section: "Acting" },
  { id: "reminder-done", keys: ["<leader>rd"], label: "Reminder: done", section: "Acting" },
  { id: "reminder-snooze", keys: ["<leader>rs"], label: "Reminder: snooze", section: "Acting" },
  { id: "pane-keys", keys: ["g?"], label: "Keys for this pane", section: "Acting" },

  // Conversation
  { id: "conversation-new", keys: ["<leader>cn"], label: "New conversation in this topic (on Home: Ask)", section: "Conversation" },
  { id: "conversation-rename", keys: ["<leader>cr"], label: "Rename the conversation", section: "Conversation" },
  { id: "conversation-move", keys: ["<leader>cm"], label: "Move the conversation to a topic", section: "Conversation" },
  { id: "conversation-promote", keys: ["<leader>cp"], label: "Make a topic of this conversation", section: "Conversation" },
  { id: "conversation-trash", keys: ["<leader>cx"], label: "Move the conversation to trash, or restore it", section: "Conversation" },
  { id: "conversation-compact", keys: ["<leader>ck"], label: "Compact the conversation's context", section: "Conversation" },
  { id: "conversation-clear", keys: ["<leader>cc"], label: "Start the conversation over (clear)", section: "Conversation" },
  { id: "conversation-model", keys: ["<leader>co"], label: "Model for this conversation (override)", section: "Conversation" },
  { id: "conversation-model-effort", keys: [], label: "Model and effort for this conversation (click its model in the header)", section: "Conversation" },
  { id: "conversation-effort", keys: ["<leader>ce"], label: "Effort level for this conversation (override)", section: "Conversation" },
  { id: "conversation-voice-model", keys: ["<leader>cv"], label: "Model and effort for this conversation's calls", section: "Conversation" },

  // Topic
  { id: "topic-new", keys: ["<leader>tn"], label: "New child topic", section: "Topic" },
  { id: "topic-rename", keys: ["<leader>tr"], label: "Rename the topic", section: "Topic" },
  { id: "topic-move", keys: ["<leader>tm"], label: "Move the topic", section: "Topic" },
  { id: "topic-up", keys: ["<leader>tk"], label: "Move the topic up", section: "Topic" },
  { id: "topic-down", keys: ["<leader>tj"], label: "Move the topic down", section: "Topic" },
  { id: "topic-settings", keys: ["<leader>ts"], label: "Topic settings", section: "Topic" },
  { id: "topic-details", keys: ["<leader>td"], label: "Topic details: schedules, older conversations, trash", section: "Topic" },
  { id: "topic-color", keys: ["<leader>tp"], label: "Topic colour", section: "Topic" },
  { id: "topic-notify", keys: ["<leader>tv"], label: "Notify level: everything, what needs you, nothing", section: "Topic" },
  { id: "topic-instructions", keys: ["<leader>ti"], label: "Topic instructions (TOPIC.md)", section: "Topic" },
  { id: "topic-log", keys: ["<leader>th"], label: "Topic log: what changed, by whom", section: "Topic" },
  { id: "topic-lock", keys: ["<leader>tl"], label: "Lock or unlock the topic", section: "Topic" },
  { id: "topic-close", keys: ["<leader>tx"], label: "Close or reopen the topic", section: "Topic" },
  { id: "show-closed", keys: ["<leader>tc"], label: "Show or hide closed topics", section: "Topic" },

  // Call (not in section 8, which has no calls on the web; `v` for voice, as `c` is the conversation)
  { id: "call", keys: ["<leader>vv"], label: "Call (a ringing call: answer)", section: "Call" },
  { id: "call-voice-model", keys: ["<leader>vc"], label: "Call on a model you pick (or hold the call button)", section: "Call" },
  { id: "call-mute", keys: ["<leader>vm"], label: "Mute or unmute", section: "Call" },
  { id: "call-hangup", keys: ["<leader>vh"], label: "Hang up (a ringing call: decline)", section: "Call" },
  { id: "call-decline", keys: ["<leader>vd"], label: "Decline the ringing call", section: "Call" },
  { id: "call-open", keys: ["<leader>vo"], label: "Open the call's conversation", section: "Call" },

  // View (not in section 8; his editor keeps its toggles under <leader>u)
  { id: "theme", keys: ["<leader>ut"], label: "Theme: system, dark, light", section: "View" },
  { id: "numbers", keys: ["<leader>un"], label: "Relative row numbers on or off", section: "View" },
  { id: "settings", keys: ["<leader>us"], label: "Settings", section: "View" },
];

/** Names of the prefixes in the which-key menu. */
export const GROUPS: Record<string, string> = {
  "<leader>": "leader",
  "<leader>f": "find",
  "<leader>h": "pins",
  "<leader>c": "conversation",
  "<leader>t": "topic",
  "<leader>x": "needs you",
  "<leader>r": "reminder",
  "<leader>u": "view",
  "<leader>v": "call",
  g: "go",
  z: "folds and scrolling",
  "]": "next",
  "[": "previous",
};

export function bindings() {
  return KEYMAP.flatMap((d) => d.keys.map((keys) => ({ keys, action: d.id })));
}

const BY_ID = new Map(KEYMAP.map((d) => [d.id, d]));
export function keyDef(id: string): KeyDef | undefined {
  return BY_ID.get(id);
}

/** How a key is written for a person: Space for the leader, Ctrl-d, Enter. */
export function showKey(token: string): string {
  if (token === "<leader>") return "Space";
  if (token === "<cr>") return "Enter";
  if (token === "<esc>") return "Esc";
  const ctrl = /^<C-(S-)?(.)>$/.exec(token);
  if (ctrl) return `Ctrl-${ctrl[1] ? "Shift-" : ""}${ctrl[1] ? ctrl[2].toUpperCase() : ctrl[2]}`;
  return token;
}

export function showKeys(keys: string): string {
  return keys.replace(/<leader>/g, "Space ").replace(/<cr>/g, "Enter").replace(/<esc>/g, "Esc")
    .replace(/<C-S-(.)>/g, (_, k: string) => `Ctrl-Shift-${k.toUpperCase()}`).replace(/<C-(.)>/g, "Ctrl-$1").trim();
}
