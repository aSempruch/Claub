// Claub's service worker: caches the app shell so the app opens without the network. It never
// touches /app/v2 (the data has its own local copy, in IndexedDB). The two placeholders below
// are filled in by the build (vite.config.ts).
const BUILD = "__BUILD__";
const SHELL = "__SHELL__";
const CACHE = "claub-shell-" + BUILD;

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE).then((cache) => (Array.isArray(SHELL) ? cache.addAll(SHELL) : undefined)).then(() => self.skipWaiting()),
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((names) => Promise.all(names.filter((n) => n.startsWith("claub-shell-") && n !== CACHE).map((n) => caches.delete(n))))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener("fetch", (event) => {
  const request = event.request;
  const url = new URL(request.url);
  if (request.method !== "GET" || url.origin !== self.location.origin) return;
  if (url.pathname.startsWith("/app/") || url.pathname.startsWith("/_test/")) return;
  if (request.mode === "navigate") {
    // The page: the network first (a new build shows at once), the cached shell when offline.
    event.respondWith(
      fetch(request).then((response) => {
        if (response.ok) caches.open(CACHE).then((cache) => cache.put("/", response.clone()));
        return response.clone();
      }).catch(() => caches.match("/", { cacheName: CACHE }).then((hit) => hit || Response.error())),
    );
    return;
  }
  // Built files have their hash in their name: the cache first.
  event.respondWith(caches.match(request, { cacheName: CACHE }).then((hit) => hit || fetch(request)));
});

// ---- Web Push (src/push.ts registers this browser). A push is a hint: the app shows what the
// feed says. A browser must show a notification for every push it is sent, so the server sends
// only what is to be shown (never a silent message or a cancel).
self.addEventListener("push", (event) => {
  let data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch (e) {
    data = {};
  }
  if ((data.type !== "message" && data.type !== "reminder") || !data.conversation_id || data.silent === "1") return;
  const where = data.topic_path || data.topic_title || "";
  const title = data.title || data.topic_title || "Claub";
  event.waitUntil(self.registration.showNotification(title, {
    // One notification per conversation: a newer push replaces the older one and alerts again.
    body: where && where !== title ? where + "\n" + (data.body || "") : data.body || "",
    tag: data.conversation_id, renotify: true, icon: "/icons/icon-192.png", badge: "/icons/icon-192.png",
    requireInteraction: data.type === "reminder" && data.step === "nag",
    data: { conversation_id: data.conversation_id, message_id: data.message_id || null, reminder_id: data.reminder_id || null },
  }));
});

// A click opens the conversation: in the app's window when there is one, else in a new one.
self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const id = event.notification.data && event.notification.data.conversation_id;
  const target = id ? "/#/c/" + id : "/";
  event.waitUntil(self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((clients) => {
    for (const client of clients) {
      if ("focus" in client) {
        if (id) client.postMessage({ type: "claub-open", conversation_id: id });
        return client.focus();
      }
    }
    return self.clients.openWindow(target);
  }));
});
