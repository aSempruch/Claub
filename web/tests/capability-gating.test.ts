// What the app shows follows `Server.capabilities`: a control the server cannot serve is not drawn.
import { describe, expect, it } from "vitest";
import { NoPersistence } from "../src/data/db.ts";
import { App } from "../src/ui/app.ts";
import { conversationMenu, topicMenu } from "../src/ui/Home.tsx";
import { syncResponse } from "./fixtures.ts";

function appWith(capabilities: string[]): App {
  const app = new App(new NoPersistence());
  const sync = syncResponse();
  app.store.bootstrap({ ...sync, server: { ...sync.server, capabilities } });
  return app;
}

function labels(app: App, menu: typeof conversationMenu, id: string): string[] {
  menu(app, { clientX: 0, clientY: 0 } as MouseEvent, id);
  return app.overlay?.kind === "menu" ? app.overlay.items.map((i) => i.label) : [];
}

describe("capability gating", () => {
  it("leaves out the call controls of a server without calls", () => {
    const app = appWith([]);
    expect(labels(app, conversationMenu, "c1")).not.toContain("Voice model and effort");
    expect(labels(app, conversationMenu, "c1")).not.toContain("Call");
    expect(labels(app, topicMenu, "main")).not.toContain("Call");
    expect(app.canCall({ conversationId: "c1" })).toBe(false);
    expect(app.canCall({ topicId: "main" })).toBe(false);
    expect(app.offers("call")).toBe(false);
    expect(app.offers("conversation-voice-model")).toBe(false);
  });

  it("shows them on a server with calls", () => {
    const app = appWith(["calls"]);
    expect(labels(app, conversationMenu, "c1")).toEqual(expect.arrayContaining(["Voice model and effort", "Call"]));
    expect(app.canCall({ topicId: "main" })).toBe(true);
    expect(app.offers("conversation-voice-model")).toBe(true);
  });

  it("leaves out Instructions, Ask and dictation without their capabilities", () => {
    const bare = appWith([]);
    expect(labels(bare, topicMenu, "main")).not.toContain("Instructions");
    expect(bare.offers("topic-instructions")).toBe(false);
    expect(bare.offers("ask")).toBe(false);
    expect(bare.can("dictate")).toBe(false);
    expect(bare.can("subagents")).toBe(false);
    const full = appWith(["instructions", "route", "dictate", "subagents"]);
    expect(labels(full, topicMenu, "main")).toContain("Instructions");
    expect(full.offers("ask")).toBe(true);
    expect(full.can("dictate")).toBe(true);
  });
});
