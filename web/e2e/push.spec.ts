import { expect, test, type Page } from "@playwright/test";
import { control, keys, open, seedSmall } from "./helpers.ts";

// Headless Chromium has no push service and always says notifications are denied, so the permission and
// `PushManager.subscribe` are replaced by ones that answer as a browser where Alan says yes; the rest is the
// built app, its service worker and the fake. What the worker shows for a push is in tests/sw.test.ts.
async function stubPushService(page: Page) {
  await page.addInitScript(() => {
    let current: any = null;
    let permission = "default";
    Object.defineProperty(Notification, "permission", { get: () => permission });
    Notification.requestPermission = async () => (permission = "granted") as NotificationPermission;
    const make = (key: ArrayBuffer | Uint8Array) => {
      const endpoint = "https://fcm.googleapis.com/fcm/send/" + Math.random().toString(36).slice(2);
      (window as any).__subscribedWith = Array.from(new Uint8Array(key as ArrayBuffer)).length;
      return {
        endpoint,
        toJSON: () => ({ endpoint, keys: { p256dh: "BN" + "a".repeat(85), auth: "b".repeat(22) } }),
        unsubscribe: async () => { current = null; return true; },
      };
    };
    (PushManager.prototype as any).subscribe = async function (options: any) { return (current = make(options.applicationServerKey)); };
    (PushManager.prototype as any).getSubscription = async function () { return current; };
  });
}

const devices = async () => (await control.get("/devices")).devices as { id: string; kind: string; name: string }[];

test("Settings turns notifications on for this browser, lists it, and turns them off again", async ({ page }) => {
  await seedSmall();
  await stubPushService(page);
  await open(page);
  await keys(page, "Space", "u", "s");
  const settings = page.getByRole("dialog", { name: "Settings" });
  const row = settings.locator(".kv[data-push]");
  await expect(row).toContainText("Off.");
  await row.getByRole("button", { name: "Turn on" }).click();
  await expect(row).toContainText("On.");
  // subscribed with the server's key (65 bytes), and registered as a webpush device under this browser's id
  expect(await page.evaluate(() => (window as any).__subscribedWith)).toBe(65);
  const mine = await page.evaluate(() => localStorage.getItem("claub.device"));
  await expect.poll(devices).toEqual([expect.objectContaining({ id: mine, kind: "webpush", name: expect.stringContaining("Chrome") })]);
  await expect(settings.locator(".kv.device")).toContainText("(this browser)");

  // an agent message while this tab is elsewhere is pushed to this browser's device
  await page.evaluate(() => (window as any).claub.sync.setPresence({ device_id: localStorage.getItem("claub.device"), conversation_id: null, visible: false, active: false }));
  const topics: { id: string; title: string }[] = await control.topics();
  await control.post("/_test/agent_message", { topic_id: topics.find((t) => t.title === "Research")!.id, text: "The paper is out." });
  const pushes = (await control.get("/_test/pushes")).pushes as { device_id: string; payload: Record<string, string> }[];
  expect(pushes.map((p) => [p.device_id, p.payload.type, p.payload.body])).toEqual([[mine, "message", "The paper is out."]]);

  // Remove asks first: saying no keeps the device
  page.once("dialog", (d) => void d.dismiss());
  await settings.locator(".kv.device").getByRole("button", { name: /^Remove/ }).click();
  expect(await devices()).toHaveLength(1);
  page.once("dialog", (d) => { expect(d.message()).toContain("Stop notifications"); void d.accept(); });
  await settings.locator(".kv.device").getByRole("button", { name: /^Remove/ }).click();
  await expect(row).toContainText("Off.");
  await expect.poll(devices).toEqual([]);
  await row.getByRole("button", { name: "Turn on" }).click();
  await expect(row).toContainText("On.");

  await row.getByRole("button", { name: "Turn off" }).click();
  await expect(row).toContainText("Off.");
  await expect.poll(devices).toEqual([]);
  await expect(settings.locator(".kv", { hasText: "No device is registered" })).toBeVisible();
});
