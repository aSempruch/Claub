// Web Push for this browser: asking for permission, subscribing with the server's key
// (GET /push/webpush-key), and registering the subscription as a `webpush` device
// (PUT /devices/{id}). The service worker (public/sw.js) shows what is pushed.
//
// Everything the browser provides comes through `PushEnv`, so the logic runs in tests.
// A push is a hint: what the app shows always comes from the feed.
import type { Api } from "./data/api.ts";

const KEY_DEVICE = "claub.device";
const KEY_ON = "claub.push"; // "on" while this browser is registered
const KEY_SERVER = "claub.push.key"; // the server key the subscription was made with
const KEY_OFFER = "claub.push.offer"; // "no" once the installed app's offer on Home was dismissed

export interface SubscriptionLike {
  endpoint: string;
  toJSON(): { endpoint?: string; keys?: Record<string, string> };
  unsubscribe(): Promise<boolean>;
}

export interface RegistrationLike {
  pushManager: {
    getSubscription(): Promise<SubscriptionLike | null>;
    subscribe(options: { userVisibleOnly: boolean; applicationServerKey: Uint8Array<ArrayBuffer> }): Promise<SubscriptionLike>;
  };
  getNotifications(filter?: { tag?: string }): Promise<{ close(): void }[]>;
}

export interface PushEnv {
  storage: { getItem(key: string): string | null; setItem(key: string, value: string): void; removeItem(key: string): void };
  /** The browser has service workers, PushManager and Notification. */
  supported: boolean;
  /** An iPhone or iPad: Web Push there needs the app on the Home Screen (iOS 16.4 or later). */
  ios: boolean;
  /** Running as the installed app (from the Home Screen or the dock), not in a browser tab. */
  standalone: boolean;
  permission(): "default" | "granted" | "denied";
  requestPermission(): Promise<"default" | "granted" | "denied">;
  registration(): Promise<RegistrationLike>;
  userAgent: string;
  uuid(): string;
}

const memory = new Map<string, string>();
const fallbackStorage = {
  getItem: (k: string) => memory.get(k) ?? null,
  setItem: (k: string, v: string) => void memory.set(k, v),
  removeItem: (k: string) => void memory.delete(k),
};

/** An iPhone or iPad. iPadOS asks for desktop pages and says Macintosh; only its touch points tell it apart. */
export function isIos(): boolean {
  if (typeof navigator === "undefined") return false;
  return /iPhone|iPad|iPod/.test(navigator.userAgent) || (/Macintosh/.test(navigator.userAgent) && navigator.maxTouchPoints > 1);
}

/** Running as the installed app (from the Home Screen or the dock), not in a browser tab. */
export function isStandalone(): boolean {
  return typeof window !== "undefined" && (!!window.matchMedia?.("(display-mode: standalone)").matches || (navigator as { standalone?: boolean }).standalone === true);
}

/** The real browser. */
export function browserEnv(): PushEnv {
  let storage: PushEnv["storage"] = fallbackStorage;
  try {
    localStorage.getItem(KEY_DEVICE);
    storage = localStorage;
  } catch {
    // no storage (a private window): this session only
  }
  const supported = typeof navigator !== "undefined" && "serviceWorker" in navigator && typeof window !== "undefined" && "PushManager" in window && "Notification" in window;
  const ua = typeof navigator !== "undefined" ? navigator.userAgent : "";
  return {
    storage,
    supported,
    ios: isIos(),
    standalone: isStandalone(),
    permission: () => (supported ? Notification.permission : "denied"),
    requestPermission: () => Notification.requestPermission(),
    registration: () => navigator.serviceWorker.ready as unknown as Promise<RegistrationLike>,
    userAgent: ua,
    uuid: () => crypto.randomUUID(),
  };
}

let shared: PushEnv | null = null;
const env = () => (shared ??= browserEnv());

/** This browser's device id: made once, kept for good. Presence frames carry it whether or not push is on. */
export function deviceId(e: PushEnv = env()): string {
  let id = e.storage.getItem(KEY_DEVICE);
  if (!id) {
    id = e.uuid();
    e.storage.setItem(KEY_DEVICE, id);
  }
  return id;
}

/** "Chrome on macOS": what the device list calls this browser. */
export function deviceName(userAgent: string): string {
  // An app on an iPhone's Home Screen says no "Safari/", and every iOS browser is WebKit
  const browser = /Edg\/|EdgiOS\//.test(userAgent) ? "Edge" : /Firefox\/|FxiOS\//.test(userAgent) ? "Firefox" : /Chrome\/|CriOS\//.test(userAgent) ? "Chrome"
    : /Safari\//.test(userAgent) || /iPhone|iPad/.test(userAgent) ? "Safari" : "Browser";
  const system = /iPhone|iPad/.test(userAgent) ? "iOS" : /Android/.test(userAgent) ? "Android" : /Mac OS X/.test(userAgent) ? "macOS" : /Windows/.test(userAgent) ? "Windows" : /Linux/.test(userAgent) ? "Linux" : "";
  return system ? `${browser} on ${system}` : browser;
}

export interface PushState {
  text: string;
  on: boolean;
  canEnable: boolean;
}

/** What Settings says about notifications in this browser. `capabilities` is the server's list. */
export function pushState(capabilities: readonly string[] | null | undefined, e: PushEnv = env()): PushState {
  const off = (text: string, canEnable = false): PushState => ({ text, on: false, canEnable });
  if (e.ios && !e.standalone) return off(IOS_INSTALL);
  if (!e.supported) return off(e.ios ? "Needs iOS 16.4 or later." : "This browser has no Web Push.");
  if (!capabilities) return off("Not connected.");
  if (!capabilities.includes("webpush")) return off("This server has no Web Push.");
  if (e.permission() === "denied") return off("Blocked in the browser's site settings.");
  if (e.permission() === "granted" && e.storage.getItem(KEY_ON) === "on") return { text: "On.", on: true, canEnable: false };
  return off("Off.", true);
}

/** In Safari on an iPhone: only an app on the Home Screen can be sent notifications. */
export const IOS_INSTALL = "On an iPhone, notifications come only to Claub on the Home Screen: tap Share, then Add to Home Screen, and open Claub from there.";

/**
 * Whether Home offers notifications: in the installed app (on a phone, where Settings is easy to miss), while
 * they can be turned on and the offer was not dismissed. The offer's button is a tap, as iOS requires.
 */
export function pushOffered(capabilities: readonly string[] | null | undefined, e: PushEnv = env()): boolean {
  return e.standalone && e.storage.getItem(KEY_OFFER) !== "no" && pushState(capabilities, e).canEnable;
}

/** "Not now" on Home's offer: Settings still has the switch. */
export function dismissPushOffer(e: PushEnv = env()): void {
  e.storage.setItem(KEY_OFFER, "no");
}

function keyBytes(key: string): Uint8Array<ArrayBuffer> {
  const padded = (key + "=".repeat((4 - (key.length % 4)) % 4)).replace(/-/g, "+").replace(/_/g, "/");
  const raw = atob(padded);
  const out = new Uint8Array(new ArrayBuffer(raw.length));
  for (let i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
  return out;
}

/** Subscribes with the server's key (again, when the key is another than the subscription's) and registers. */
async function register(api: Api, e: PushEnv): Promise<void> {
  const registration = await e.registration();
  const { key } = await api.get("/push/webpush-key", "WebPushKeyResponse");
  let subscription = await registration.pushManager.getSubscription();
  if (subscription && e.storage.getItem(KEY_SERVER) !== key) {
    // The instance has another key (its data was restored): the old subscription can no longer be pushed to.
    await subscription.unsubscribe();
    subscription = null;
  }
  subscription ??= await registration.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: keyBytes(key) });
  const sub = subscription.toJSON();
  await api.request("PUT", `/devices/${deviceId(e)}`, "Device", {
    body: { kind: "webpush", subscription: { endpoint: sub.endpoint, keys: sub.keys }, name: deviceName(e.userAgent), capabilities: [] },
  });
  e.storage.setItem(KEY_SERVER, key);
  e.storage.setItem(KEY_ON, "on");
}

/** Asks for permission, subscribes, and registers this browser as a `webpush` device. False when Alan said no. */
export async function enablePush(api: Api, e: PushEnv = env()): Promise<boolean> {
  if (!e.supported) return false;
  if ((await e.requestPermission()) !== "granted") return false;
  await register(api, e);
  return true;
}

/** Unsubscribes and removes this browser from the server's devices. */
export async function disablePush(api: Api, e: PushEnv = env()): Promise<void> {
  e.storage.removeItem(KEY_ON);
  e.storage.removeItem(KEY_SERVER);
  if (e.supported) {
    const subscription = await (await e.registration()).pushManager.getSubscription();
    if (subscription) await subscription.unsubscribe();
  }
  await api.request("DELETE", `/devices/${deviceId(e)}`, null);
}

/**
 * At start, once the server is known: a browser that is on registers again (the subscription or the
 * server's key may have changed since); one whose permission was taken away is removed.
 */
export async function refreshPush(api: Api, capabilities: readonly string[], e: PushEnv = env()): Promise<void> {
  if (!e.supported || e.storage.getItem(KEY_ON) !== "on" || !capabilities.includes("webpush")) return;
  if (e.permission() !== "granted") return disablePush(api, e);
  await register(api, e);
}

/** Closes this browser's notifications about a conversation (it was read, here or elsewhere). */
export async function closeNotifications(conversationId: string, e: PushEnv = env()): Promise<void> {
  if (!e.supported || e.storage.getItem(KEY_ON) !== "on") return;
  const registration = await e.registration();
  for (const n of await registration.getNotifications({ tag: conversationId })) n.close();
}

/**
 * Watches the conversations: when one that needed attention no longer does, its notifications here are
 * closed. Returns the function to call on every change of the store.
 */
export function attentionWatcher(conversations: () => Iterable<{ id: string; attention: string }>, e?: PushEnv): () => void {
  let wanting = new Set<string>();
  return () => {
    const now = new Set<string>();
    for (const c of conversations()) if (c.attention !== "none") now.add(c.id);
    for (const id of wanting) if (!now.has(id)) void closeNotifications(id, e ?? env()).catch(() => undefined);
    wanting = now;
  };
}
