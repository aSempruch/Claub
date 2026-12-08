import { createContext } from "preact";
import { useContext, useEffect, useLayoutEffect, useRef, useState } from "preact/hooks";
import type { App } from "./app.ts";

export const AppContext = createContext<App>(null as unknown as App);

/** The app, redrawing this component whenever anything changes. */
export function useApp(): App {
  const app = useContext(AppContext);
  const [, set] = useState(0);
  const drawn = useRef(0);
  drawn.current = app.store.version;
  useLayoutEffect(() => {
    // Whatever changed between this component's first draw and now would otherwise be missed
    // (a start from the local copy can finish before the first frame).
    if (app.store.version !== drawn.current) set((n) => n + 1);
    return app.store.subscribe(() => set((n) => n + 1));
  }, [app]);
  return app;
}

/**
 * Redraws this component as a conversation's live reply grows. Such a delta redraws nothing else
 * (`Store.subscribeLive`); the start of a reply, its end and everything else come through `useApp`.
 */
export function useLiveReply(app: App, conversationId: string): void {
  const [, set] = useState(0);
  useEffect(() => app.store.subscribeLive(conversationId, () => set((n) => n + 1)), [app, conversationId]);
}

/** Redraws on a clock, for times that count ("working · 42s"). */
export function useTick(ms: number, on = true): void {
  const [, set] = useState(0);
  useEffect(() => {
    if (!on) return;
    const t = setInterval(() => set((n) => n + 1), ms);
    return () => clearInterval(t);
  }, [ms, on]);
}
