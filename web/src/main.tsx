import { render } from "preact";
import "@fontsource-variable/inter";
import "@fontsource-variable/jetbrains-mono";
import "./styles.css";
import { App } from "./ui/app.ts";
import { AppContext } from "./ui/hooks.ts";
import { Shell } from "./ui/Shell.tsx";
import { attentionWatcher, refreshPush } from "./push.ts";

const app = new App();
(window as unknown as { claub: App }).claub = app; // for the console, and for the browser tests
app.applyTheme();
render(<AppContext.Provider value={app}><Shell /></AppContext.Provider>, document.getElementById("app")!);

void app.sync.start().then(() => app.restoreStart());

// Notifications: this browser registers again once the server is known (its key or the subscription may have
// changed), a clicked notification opens its conversation, and one about a conversation that no longer needs
// attention is closed.
let refreshed = false;
const watch = attentionWatcher(() => app.store.conversations.values());
app.store.subscribe(() => {
  watch();
  if (!refreshed && app.store.server) {
    refreshed = true;
    void refreshPush(app.sync.api, app.store.server.capabilities).catch((e) => console.warn("claub: push was not refreshed", e));
  }
});
if ("serviceWorker" in navigator) {
  navigator.serviceWorker.addEventListener("message", (event) => {
    const data = event.data as { type?: string; conversation_id?: string } | null;
    if (data?.type === "claub-open" && data.conversation_id) app.openConversation(data.conversation_id, { focus: true });
  });
}
window.addEventListener("online", () => app.sync.reconnect());
// A call ends with the page (closed, reloaded, navigated away); leaving asks first while one runs.
window.addEventListener("pagehide", () => app.calls.pageHide());
window.addEventListener("beforeunload", (e) => {
  if (app.calls.session || app.dictations.queue.length) e.preventDefault();
});
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible") return;
  app.sync.reconnect();
  app.dictations.resume();
});

if ("serviceWorker" in navigator && import.meta.env.PROD) {
  window.addEventListener("load", () => void navigator.serviceWorker.register("/sw.js").catch((e) => console.warn("claub: no service worker", e)));
}
