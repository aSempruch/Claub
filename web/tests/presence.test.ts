import { describe, expect, it } from "vitest";
import { ACTIVE_RESEND_MS, presenceTracker } from "../src/model/presence.ts";

function rig(conversationId: string | null = "c1") {
  const state = { now: 1_000_000, visible: true, focused: true };
  const sent: { conversation_id: string | null; visible: boolean; active: boolean }[] = [];
  const tracker = presenceTracker(conversationId, { now: () => state.now, visible: () => state.visible, focused: () => state.focused, send: (f) => void sent.push(f) });
  return { state, sent, tracker };
}

describe("presence: when the server is told", () => {
  it("says active on arriving, and not again on the minute unless Alan touched since", () => {
    const r = rig();
    r.tracker.send();
    r.state.now += 60000;
    r.tracker.send();
    expect(r.sent).toEqual([{ conversation_id: "c1", visible: true, active: true }, { conversation_id: "c1", visible: true, active: false }]);
  });

  it("a touch after he was idle is told at once, so a reply is held from that moment", () => {
    const r = rig();
    r.tracker.send();
    r.state.now += 60000;
    r.tracker.send(); // idle
    r.tracker.touch();
    expect(r.sent.at(-1)).toEqual({ conversation_id: "c1", visible: true, active: true });
    expect(r.sent).toHaveLength(3);
  });

  it("while he keeps touching it is said again every 10 seconds, not on every key", () => {
    const r = rig();
    r.tracker.send();
    for (let i = 0; i < 5; i++) r.tracker.touch();
    expect(r.sent).toHaveLength(1);
    r.state.now += ACTIVE_RESEND_MS - 1;
    r.tracker.touch();
    expect(r.sent).toHaveLength(1);
    r.state.now += 1;
    r.tracker.touch();
    expect(r.sent).toHaveLength(2);
    expect(r.sent[1].active).toBe(true);
  });

  it("losing focus or being hidden is told as not active, and coming back is a touch", () => {
    const r = rig();
    r.tracker.send();
    r.tracker.touch(); // a key just before he switches windows
    r.state.focused = false;
    r.tracker.send(); // blur
    expect(r.sent.at(-1)).toEqual({ conversation_id: "c1", visible: true, active: false });
    r.state.visible = false;
    r.tracker.send();
    expect(r.sent.at(-1)).toEqual({ conversation_id: "c1", visible: false, active: false });
    r.state.visible = true;
    r.state.focused = true;
    r.tracker.touch(); // focus
    expect(r.sent.at(-1)).toEqual({ conversation_id: "c1", visible: true, active: true });
  });
});
