// The phone layout, on an iPhone 13 (390×844, WebKit, touch) and on one with large text (320 wide, devices.ts): one
// pane at a time, driven by taps. The `iphone` and `iphone-large-text` projects of playwright.config.ts run this file; the desktop tests run in Chromium at 1440 wide.
import { expect, test, type Locator, type Page } from "@playwright/test";
import { IOS_INSTALL } from "../src/push.ts";
import { control, open, row, seedSmall } from "./helpers.ts";

/** Nothing on the page is wider than the screen: the page itself never scrolls sideways. */
async function noSideways(page: Page) {
  const over = await page.evaluate(() => {
    const width = document.documentElement.clientWidth;
    const out: string[] = [];
    if (document.documentElement.scrollWidth > width) out.push(`page ${document.documentElement.scrollWidth}`);
    // a pane's list scrolls up and down only (its overflow-x computes to auto, so the walk below would excuse it)
    for (const el of document.querySelectorAll("[data-scroller]")) if (el.scrollWidth > el.clientWidth) out.push(`list ${el.scrollWidth}`);
    for (const el of document.querySelectorAll(".shell *")) {
      const r = el.getBoundingClientRect();
      if (r.width === 0 || r.right <= width + 0.5) continue;
      // inside a block that scrolls sideways itself (code, a table, the pins) is fine
      let p = el.parentElement, scrolls = false;
      while (p && !scrolls) {
        const o = getComputedStyle(p).overflowX;
        scrolls = (o === "auto" || o === "scroll" || o === "hidden") && p.getBoundingClientRect().right <= width + 0.5;
        p = p.parentElement;
      }
      if (!scrolls) out.push(`${el.tagName}.${el.className} ${Math.round(r.right)}`);
    }
    return out;
  });
  expect(over).toEqual([]);
}

/** None of these stand on each other (a waveform over the paperclip, 2026-12-22). */
async function noOverlap(parts: Locator) {
  const over = await parts.evaluateAll((els) => {
    const boxes = els.map((el) => ({ name: el.getAttribute("aria-label") ?? el.className, r: el.getBoundingClientRect() })).filter(({ r }) => r.width > 0);
    const out: string[] = [];
    boxes.forEach((a, i) => boxes.slice(i + 1).forEach((b) => {
      const x = Math.min(a.r.right, b.r.right) - Math.max(a.r.left, b.r.left), y = Math.min(a.r.bottom, b.r.bottom) - Math.max(a.r.top, b.r.top);
      if (x > 0.5 && y > 0.5) out.push(`${a.name} over ${b.name} by ${Math.round(x)}`);
    }));
    return out;
  });
  expect(over).toEqual([]);
}

async function longPress(page: Page, target: Locator) {
  const box = (await target.boundingBox())!;
  const at = { identifier: 1, clientX: box.x + box.width / 2, clientY: box.y + box.height / 2 };
  await target.dispatchEvent("touchstart", { touches: [at], changedTouches: [at], targetTouches: [at] });
  await page.waitForTimeout(650);
  await target.dispatchEvent("touchend", { touches: [], changedTouches: [at], targetTouches: [] });
}

test("Home fills the screen; a tapped conversation opens alone; Back and the back gesture return to Home", async ({ page }) => {
  const s = await seedSmall();
  await open(page);
  const home = page.locator('[data-pane="home"]');
  await expect(home).toBeVisible();
  expect((await home.boundingBox())!.width).toBe(page.viewportSize()!.width);
  await expect(page.locator('[data-pane="conv"]')).toHaveCount(0);
  await noSideways(page);

  await row(page, "home", "Main").first().tap();
  await row(page, "home", "Plan the week").first().tap();
  const conv = page.locator('[data-pane="conv"]');
  await expect(conv).toBeVisible();
  await expect(home).toHaveCount(0);
  expect((await conv.boundingBox())!.width).toBe(page.viewportSize()!.width);
  await expect(conv.locator(".row.msg.agent")).toContainText("Monday: dentist");
  await expect(page).toHaveURL(new RegExp(`#/c/${s.plan.id}$`));

  await page.getByRole("button", { name: "Back" }).tap();
  await expect(home).toBeVisible();
  await expect(conv).toHaveCount(0);

  // the browser's back (the iOS edge swipe) returns from the conversation to Home, not out of the app
  await row(page, "home", "Plan the week").first().tap();
  await expect(conv).toBeVisible();
  await page.goBack();
  await expect(home).toBeVisible();
  await expect(conv).toHaveCount(0);
  await expect(page).toHaveURL(/#\/$/);
  // and opening it again works as before; a reload keeps the conversation, and back still returns to Home
  await row(page, "home", "Plan the week").first().tap();
  await expect(conv).toBeVisible();
  await page.reload();
  await expect(conv).toBeVisible();
  await expect(page).toHaveURL(new RegExp(`#/c/${s.plan.id}$`));
  await page.goBack();
  await expect(home).toBeVisible();
  await expect(conv).toHaveCount(0);
});

test("a message is sent with the send button; Return makes a new line; the box sits at the foot of the screen", async ({ page }) => {
  const s = await seedSmall();
  await control.script(s.plan.id, [{ outcome: "reply", text: "Noted: the gym on Wednesday.", run_s: 1.5, activity: [{ tool: "Read", detail: "notes/week.md" }] }]);
  await open(page, `/#/c/${s.plan.id}`);
  const box = page.getByRole("textbox", { name: "Message" });
  await box.tap();
  // 16px, so iOS does not zoom in on it
  expect(await box.evaluate((el) => getComputedStyle(el).fontSize)).toBe("16px");
  await page.keyboard.type("Wednesday:");
  await page.keyboard.press("Enter");
  await page.keyboard.type("gym");
  await expect(box).toHaveValue("Wednesday:\ngym");
  const composer = (await page.locator(".composer").boundingBox())!;
  expect(composer.y + composer.height).toBeGreaterThan(page.viewportSize()!.height - 60);
  const send = page.getByRole("button", { name: "Send" });
  expect((await send.boundingBox())!.height).toBeGreaterThanOrEqual(44);
  await send.tap();
  await expect(page.locator('[data-pane="conv"] .row.msg.user').last()).toContainText("gym");
  // the running turn shows at the thread's end, and the button stops it
  await expect(page.locator("[data-live]")).toBeVisible();
  await expect(page.getByRole("button", { name: "Stop" })).toBeVisible();
  await expect(page.locator('[data-pane="conv"] .row.msg.agent').last()).toContainText("the gym on Wednesday", { timeout: 10000 });
});

test("the empty box's hint is one line that shrinks to fit beside every button, and never scrolls", async ({ page }) => {
  const s = await seedSmall();
  await control.script(s.plan.id, [{ outcome: "reply", text: "Done.", run_s: 20 }]);
  await open(page, `/#/c/${s.plan.id}`);
  const box = page.locator("#message-box");
  /** The hint's own width at the size it is drawn, against the box's; and whether the box scrolls or grew. */
  const fits = async () => {
    const m = await box.evaluate((el: HTMLTextAreaElement) => {
      const size = parseFloat(getComputedStyle(el, "::placeholder").fontSize);
      const ink = document.createElement("canvas").getContext("2d")!;
      ink.font = `${size}px ${getComputedStyle(el).fontFamily}`;
      return { size, hint: ink.measureText(el.placeholder).width, width: el.clientWidth, height: el.clientHeight, scroll: el.scrollHeight };
    });
    if (process.env.SHOT) console.log(JSON.stringify(m));
    expect(m.hint).toBeLessThanOrEqual(m.width);
    expect(m.scroll).toBeLessThanOrEqual(m.height);
    expect(m.height).toBeLessThanOrEqual(44);
    await noSideways(page);
    return m.size;
  };
  expect(await fits()).toBe(16); // idle: room for its full size
  // a turn runs and a message waits for it: Stop, Send now and the mic stand beside the box
  for (const text of ["start", "and this"]) {
    await box.fill(text);
    await page.getByRole("button", { name: "Send", exact: true }).tap();
    await expect(page.getByRole("button", { name: "Stop" })).toBeVisible();
  }
  await expect(page.getByRole("button", { name: "Send now" })).toBeVisible();
  await expect(box).toHaveValue("");
  await fits();
  if (process.env.SHOT) await page.screenshot({ path: `${process.env.SHOT}-${page.viewportSize()!.width}.png` });
});

test("long code and tool lines scroll inside their own blocks; the page never scrolls sideways", async ({ page }) => {
  const s = await seedSmall();
  const long = "x".repeat(300);
  await control.say(s.plan.id, "Show me the command", "Run this:\n\n```\n" + `curl -s https://example.com/${long} | jq .` + "\n```\n\nand `" + long + "` too.\n\n| a | b | c |\n|---|---|---|\n| " + long + " | " + long + " | c |",
    { activity: [{ tool: "Bash", detail: `ls /${long}` }] });
  await control.script(s.plan.id, [{ outcome: "reply", text: "ok", run_s: 4, activity: [{ tool: "Bash", detail: `find / -name ${long}` }] }]);
  await open(page, `/#/c/${s.plan.id}`);
  await page.getByRole("textbox", { name: "Message" }).fill("go");
  await page.getByRole("button", { name: "Send" }).tap();
  await expect(page.locator("[data-live] .liveitem").first()).toBeVisible();
  await expect(page.locator(".md pre").first()).toBeVisible();
  await noSideways(page);
  const pre = page.locator(".md pre").first();
  expect(await pre.evaluate((el) => el.scrollWidth > el.clientWidth)).toBe(true);
});

// 2026-12-22, Alan: the steps capsule and the compaction divider kept their text on one line and pushed the page sideways.
test("a finished turn's steps, a compaction and notices wrap instead of widening the page", async ({ page }) => {
  const s = await seedSmall();
  const steps = "Ran 24 commands, read 11 files, edited 6 files, searched the web 3 times, used 2 subagents";
  const compacted = "Compacted while idle · context 42% → 11%";
  const notice = (kind: string, text: string) =>
    control.post("/_test/agent_message", { conversation_id: s.plan.id, role: "notice", kind, text });
  await notice("activity", steps);
  await notice("compaction", compacted);
  await notice("wake", "Woke after Claub restarted · continuation set 1:04 AM");
  await notice("note", `Moved to /${"deep/".repeat(3)}${"x".repeat(80)}`);
  await notice("failure", `Agent stalled: ${"y".repeat(80)}`);
  await open(page, `/#/c/${s.plan.id}`);
  const conv = page.locator('[data-pane="conv"]');
  await expect(conv.locator(".fold-summary").last()).toHaveText(steps);
  await expect(conv.locator(".compaction .label")).toHaveText(compacted);
  await expect(conv.locator(".row.kind-failure .notice")).toBeVisible();
  await noSideways(page);
  // the whole summary can be read, not cut off
  expect(await conv.locator(".fold-summary").last().evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
});

test("the pinned links are a slim strip above the messages", async ({ page }) => {
  const s = await seedSmall();
  await control.pinnedLinks(s.plan.id, [{ url: "https://example.com/a", title: "Design notes" }, { url: "https://example.com/b", title: "The pull request" }]);
  await open(page, `/#/c/${s.plan.id}`);
  const strip = page.locator(".pinnedlinks");
  await expect(strip.locator(".pinlink")).toHaveCount(2);
  expect((await strip.boundingBox())!.height).toBeLessThanOrEqual(40);
  await noSideways(page);
});

test("a machine's title is never broken inside a word", async ({ page }) => {
  await seedSmall();
  await control.machine("playground", "Playground");
  await control.machine("smedia-faculty", "sMedia Faculty");
  await open(page);
  await page.evaluate(() => document.fonts.ready);
  for (const title of ["Playground", "sMedia Faculty"]) {
    await page.getByRole("tab", { name: title }).tap();
    const link = page.locator(".panehead h1.systemtitle .link");
    await expect(link).toHaveText(title);
    const broken = await link.evaluate((el) => {
      const text = [...el.childNodes].find((n) => n.nodeType === Node.TEXT_NODE)!;
      return [...text.nodeValue!.matchAll(/\S+/g)].filter((m) => {
        const r = document.createRange();
        r.setStart(text, m.index); r.setEnd(text, m.index + m[0].length);
        return r.getClientRects().length > 1;
      }).map((m) => m[0]);
    });
    expect(broken).toEqual([]);
    await noSideways(page);
  }
});

test("a tapped tool step shows all of its command, not six lines of it", async ({ page }) => {
  const s = await seedSmall();
  const command = "cd claub; " + Array.from({ length: 40 }, (_, i) => `sed -n '${i},${i + 30}p' bot/src/file${i}.py`).join("; ") + "; echo END";
  await control.script(s.plan.id, [{ outcome: "reply", text: "ok", run_s: 16, activity: [{ tool: "Bash", detail: command }] }]);
  await open(page, `/#/c/${s.plan.id}`);
  await page.getByRole("textbox", { name: "Message" }).fill("go");
  await page.getByRole("button", { name: "Send" }).tap();
  const step = page.locator("[data-live] .liveitem").first();
  await expect(step).toBeVisible();
  await step.tap();
  await expect(step).toHaveClass(/whole/);
  const detail = step.locator(".step-detail");
  await expect(detail).toHaveText(command);
  expect(await detail.evaluate((el) => el.scrollHeight <= el.clientHeight + 1)).toBe(true); // nothing clipped
  await noSideways(page);
  await page.screenshot({ path: "test-results/phone-whole-command.png" });
});

test("a picture sent into a running turn sits at the right among its steps", async ({ page }) => {
  const s = await seedSmall();
  await control.script(s.plan.id, [{ outcome: "reply", text: "ok", run_s: 16, activity: [{ say: "Looking." }, { tool: "Read", detail: "notes.md" }, { say: "Still looking." }] }]);
  await open(page, `/#/c/${s.plan.id}`);
  await page.getByRole("textbox", { name: "Message" }).fill("look");
  await page.getByRole("button", { name: "Send" }).tap();
  await expect(page.locator("[data-live] .liveitem").first()).toBeVisible();
  const png = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFBQIAX8jx0gAAAABJRU5ErkJggg==", "base64");
  await page.getByTestId("attach-input").setInputFiles({ name: "layout.png", mimeType: "image/png", buffer: png });
  await expect(page.getByLabel("Files to send").locator(".pickedfile.ready")).toHaveCount(1);
  await page.getByRole("button", { name: "Send" }).tap();
  const thumb = page.locator("[data-live] [data-steer]").getByRole("button", { name: "layout.png" });
  await expect(thumb.locator("img")).toBeVisible();
  const screen = page.viewportSize()!.width;
  const right = async () => { const box = (await thumb.boundingBox())!; return box.x + box.width; };
  await expect(page.locator("[data-live] [data-held]")).toBeVisible(); // not read yet
  expect(await right()).toBeGreaterThan(screen * 0.8); // Alan's side, like his other messages
  await noSideways(page);
  await page.screenshot({ path: "test-results/phone-steer-held.png" });
  await expect(page.locator("[data-live] .steps [data-steer]")).toBeVisible({ timeout: 10000 });
  expect(await right()).toBeGreaterThan(screen * 0.8);
  await noSideways(page);
  await page.screenshot({ path: "test-results/phone-steer-picture.png" });
});

test("a secret request is docked above the message box, fits the screen and stays in view", async ({ page }) => {
  const s = await seedSmall();
  const long = Array.from({ length: 12 }, (_, i) => `Line ${i + 1} of a long answer.`).join("\n\n");
  for (let i = 0; i < 3; i++) await control.say(s.plan.id, `question ${i}`, long);
  await open(page, `/#/c/${s.plan.id}`);
  const label = "A rather long label for the token the deploy needs";
  const made = await control.secret(s.plan.id, label, "To push the release tag to the repository. ".repeat(6).trim());
  const card = page.locator('[data-secret-dock] [data-secret="pending"]');
  await expect(card).toBeVisible();
  const field = card.getByLabel(label);
  // Not focused unasked: that would open the keyboard.
  await expect(field).not.toBeFocused();
  expect(await field.evaluate((el) => getComputedStyle(el).fontSize)).toBe("16px");
  const c = (await card.boundingBox())!, box = (await page.locator(".composer").boundingBox())!;
  expect(c.y + c.height).toBeLessThanOrEqual(box.y + 1);
  expect(c.y).toBeGreaterThan(page.viewportSize()!.height / 3);
  await noSideways(page);
  const scroller = page.locator('[data-pane="conv"] [data-scroller]');
  await scroller.evaluate((el) => { el.scrollTop = 0; el.dispatchEvent(new Event("scroll")); });
  await expect(card).toBeInViewport({ ratio: 1 });
  await expect(page.locator(".composer")).toBeInViewport({ ratio: 1 });
  await field.tap();
  await field.fill("ghp_phone");
  await card.getByRole("button", { name: "Save" }).tap();
  await expect(page.locator("[data-secret-dock]")).toHaveCount(0);
  await expect(page.locator('[data-secret="provided"]')).toContainText("Entered");
  expect((await control.secretOf(made.secret.id)).value).toBe("ghp_phone");
});

// A phone's camera (Alan, 2026-12-19): the camera button opens it straight away (an image input with `capture`);
// the photo is attached like any picked file.
test("Take a photo opens the camera and attaches the photo", async ({ page }) => {
  const s = await seedSmall();
  await open(page, `/#/c/${s.plan.id}`);
  const camera = page.getByRole("button", { name: "Take a photo" });
  await expect(camera).toBeVisible();
  expect((await camera.boundingBox())!.height).toBeGreaterThanOrEqual(44);
  const input = page.getByTestId("camera-input");
  await expect(input).toHaveAttribute("accept", "image/*");
  await expect(input).toHaveAttribute("capture", "environment");
  const chooser = page.waitForEvent("filechooser");
  await camera.tap();
  const png = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFBQIAX8jx0gAAAABJRU5ErkJggg==", "base64");
  await (await chooser).setFiles({ name: "image.jpg", mimeType: "image/png", buffer: png });
  await expect(page.getByLabel("Files to send").locator(".pickedfile.ready")).toHaveCount(1);
  await page.getByRole("button", { name: "Send" }).tap();
  await expect(page.locator('[data-pane="conv"] .row.msg.user').last().getByRole("button", { name: "image.jpg" }).locator("img")).toBeVisible();
  await noSideways(page);
  await page.screenshot({ path: "test-results/phone-camera.png" });
});

test("the topic's and the conversation's menus open by touch, as a sheet that fits", async ({ page }) => {
  await seedSmall();
  await open(page);
  await longPress(page, row(page, "home", "Research").first());
  const menu = page.getByRole("menu");
  await expect(menu).toBeVisible();
  await expect(page.locator('[data-pane="home"]')).toBeVisible(); // the long press did not open the topic
  const sheet = (await menu.boundingBox())!;
  expect(sheet.x).toBe(0);
  expect(sheet.width).toBe(page.viewportSize()!.width);
  expect(sheet.y + sheet.height).toBeLessThanOrEqual(page.viewportSize()!.height + 0.5);
  expect((await menu.getByRole("menuitem").first().boundingBox())!.height).toBeGreaterThanOrEqual(44);
  await noSideways(page);
  await menu.getByRole("menuitem", { name: "Details" }).tap();
  await expect(page.locator('[data-pane="topic"]')).toBeVisible();
  await expect(page.locator('[data-pane="home"]')).toHaveCount(0);
  await page.getByRole("button", { name: "Back" }).first().tap();
  await expect(page.locator('[data-pane="home"]')).toBeVisible();

  await row(page, "home", "Main").first().tap();
  await row(page, "home", "Plan the week").first().tap();
  await page.getByRole("button", { name: "Conversation menu" }).tap();
  await expect(menu).toBeVisible();
  await menu.getByRole("menuitem", { name: "Rename" }).tap();
  const dialog = page.getByRole("dialog");
  await dialog.locator("input").fill("Plan the month");
  await dialog.getByRole("button", { name: "Rename" }).tap();
  await expect(page.locator('[data-pane="conv"] h2')).toHaveText("Plan the month");
});

test("a new conversation from a topic's plus, with a file attached", async ({ page }) => {
  await seedSmall();
  await control.script(null, [{ outcome: "reply", text: "Got the list.", run_s: 0.2 }]);
  await open(page);
  const plus = page.getByRole("button", { name: "New conversation in Shopping" });
  expect((await plus.boundingBox())!.width).toBeGreaterThanOrEqual(44);
  await plus.tap();
  await expect(page.locator('[data-pane="conv"]')).toBeVisible();
  await page.getByTestId("attach-input").setInputFiles({ name: "list.txt", mimeType: "text/plain", buffer: Buffer.from("milk\neggs\n") });
  await expect(page.locator(".pickedfile")).toContainText("list.txt");
  await page.getByRole("textbox", { name: "Message" }).fill("Here is the list");
  await page.getByRole("button", { name: "Send" }).tap();
  await expect(page.locator('[data-pane="conv"] .row.msg.agent').last()).toContainText("Got the list.");
  await expect(page.locator('[data-pane="conv"] .row.msg.user .attachments')).toContainText("list.txt");
});

test("Search opens full screen and closes by a tap", async ({ page }) => {
  await seedSmall();
  await open(page);
  await page.getByRole("button", { name: "Search (Space f)" }).tap();
  const picker = page.locator(".picker");
  await expect(picker).toBeVisible();
  await page.keyboard.type("roth");
  await expect(page.locator(".pick").first()).toContainText("Roth IRA");
  await noSideways(page);
  await page.locator(".pick").first().tap();
  await expect(picker).toHaveCount(0);
  await expect(page.locator(".convhead h2")).toHaveText("New conversation"); // a found topic starts one there
  await expect(page.locator(".convhead")).toContainText("Roth IRA");
  await page.getByRole("button", { name: "Back" }).tap();

  await page.getByRole("button", { name: "Search (Space f)" }).tap();
  await page.getByRole("button", { name: "Close" }).tap();
  await expect(picker).toHaveCount(0);
});

test("in Safari's tab Settings says how to get notifications on an iPhone; the installed app offers them on Home", async ({ page }) => {
  await seedSmall();
  await open(page);
  await expect(page.locator("[data-push-offer]")).toHaveCount(0);
  await page.getByRole("button", { name: "Settings" }).tap();
  const settings = page.getByRole("dialog", { name: "Settings" });
  await expect(settings.locator(".kv[data-push]")).toContainText(IOS_INSTALL);
  await expect(settings.getByRole("button", { name: "Turn on" })).toHaveCount(0);
  await noSideways(page);
  await settings.getByRole("button", { name: "Close" }).tap();

  // From the Home Screen (iOS 16.4+): the push service answers as one where the person says yes.
  await page.addInitScript(() => {
    Object.defineProperty(Navigator.prototype, "standalone", { get: () => true, configurable: true });
    let permission = "default";
    let current: any = null;
    const w = window as any;
    if (!("Notification" in w)) w.Notification = function Notification() {};
    Object.defineProperty(w.Notification, "permission", { get: () => permission, configurable: true });
    w.Notification.requestPermission = async () => (permission = "granted");
    if (!("PushManager" in w)) w.PushManager = function PushManager() {};
    w.PushManager.prototype.subscribe = async () => {
      const endpoint = "https://web.push.apple.com/" + Math.random().toString(36).slice(2);
      return (current = { endpoint, toJSON: () => ({ endpoint, keys: { p256dh: "BN" + "a".repeat(85), auth: "b".repeat(22) } }), unsubscribe: async () => true });
    };
    w.PushManager.prototype.getSubscription = async () => current;
    // this WebKit's registrations have no push manager of their own
    const manager = new w.PushManager();
    Object.defineProperty(ServiceWorkerRegistration.prototype, "pushManager", { get: () => manager, configurable: true });
    if (!("getNotifications" in ServiceWorkerRegistration.prototype)) (ServiceWorkerRegistration.prototype as any).getNotifications = async () => [];
  });
  await page.route("**/sw.js", (r) => r.fulfill({ contentType: "text/javascript", body: "" }));
  await page.reload();
  await expect(page.locator(".status .conn")).toHaveText("online");
  const offer = page.locator("[data-push-offer]");
  if (!(await page.evaluate(() => "serviceWorker" in navigator))) test.skip(true, "this WebKit has no service workers");
  await expect(offer).toBeVisible();
  await noSideways(page);
  await offer.getByRole("button", { name: "Turn on notifications" }).tap();
  await expect(offer).toHaveCount(0);
  await expect.poll(async () => (await control.get("/devices")).devices.map((d: { kind: string; name: string }) => `${d.kind} ${d.name}`)).toEqual(["webpush Safari on iOS"]);
});

test.describe(() => {
  // the service worker's own fetches would pass Access's answer by page.route
  test.use({ serviceWorkers: "block" });
  test("when the Access session ends, a bar says signed out and a tap reloads the page to sign in again", async ({ page }) => {
    const s = await seedSmall();
    await open(page, `/#/c/${s.plan.id}`);
    await expect(page.locator("[data-signed-out]")).toHaveCount(0);
    // Access answers every request with its own page (WebKit's route cannot answer with the redirect to its
    // login; that one is tests/api.test.ts)
    await page.route("**/app/v2/**", (r) => r.fulfill({ status: 403, contentType: "text/html", body: "<html><title>Forbidden</title>Cloudflare Access</html>" }));
    await page.getByRole("textbox", { name: "Message" }).fill("still there?");
    await page.getByRole("button", { name: "Send" }).tap();
    const bar = page.locator("[data-signed-out]");
    await expect(bar).toHaveText("Signed out. Tap to sign in again.");
    await noSideways(page);
    // signed in again (here: Access lets the requests through), the tap's reload finds the app online
    await page.unroute("**/app/v2/**");
    await bar.tap();
    await expect(page.locator(".status .conn")).toHaveText("online");
    await expect(page).toHaveURL(new RegExp(`#/c/${s.plan.id}$`));
    await expect(bar).toHaveCount(0);
    await expect(page.locator('[data-pane="conv"] .row.msg.user').last()).toContainText("still there?");
  });
});

test.describe("dictation on the phone", () => {
  test.use({ permissions: ["microphone"] });

  test("the mic stands in send's place, the bar fits the screen, and Stop and send sends the words", async ({ page }) => {
    const s = await seedSmall();
    await control.post("/_test/voice", { transcript: "remind me to call the dentist about Tuesday" });
    await open(page, `/#/c/${s.plan.id}`);
    const mic = page.getByRole("button", { name: "Dictate" });
    await expect(mic).toBeVisible();
    const size = (await mic.boundingBox())!;
    expect(size.width).toBeGreaterThanOrEqual(44);
    await mic.tap();
    const bar = page.getByTestId("dictation");
    await expect(bar).toBeVisible();
    await expect(page.getByTestId("dictation-status")).toHaveText("Listening");
    await expect((await page.getByRole("button", { name: "Stop and send" }).boundingBox())!.width).toBeGreaterThanOrEqual(44);
    await noSideways(page);
    // the camera's tap area overlaps the paperclip's on purpose (styles.css, .attachbtn), so the paperclip stands for both
    const parts = bar.locator('.dictcancel, .dictlabel, .dictwave, .attachbtn[aria-label="Attach files"], .sendbtn');
    await noOverlap(parts);
    // the longest thing it says, while the connection is down
    await page.getByTestId("dictation-status").evaluate((el) => { el.firstChild!.nodeValue = "Connecting · your words are kept"; });
    await noOverlap(parts);
    await page.getByTestId("dictation-status").evaluate((el) => { el.firstChild!.nodeValue = "Listening"; });
    await expect(page.getByTestId("dictation")).toHaveAttribute("data-heard", /^remind me to/); // WebKit's mock microphone is a tone
    await page.getByRole("button", { name: "Stop and send" }).tap();
    await expect(bar).toHaveCount(0);
    await expect(page.locator("#message-box")).toBeVisible();
    await expect(row(page, "conv", "remind me to call the dentist about Tuesday").first()).toBeVisible();
  });
});

test("on a long reply, the up button puts Alan's message, and the reply's start, at the top", async ({ page }) => {
  const s = await seedSmall();
  const long = Array.from({ length: 40 }, (_, i) => `Line ${i + 1} of a long answer.`).join("\n\n");
  await control.say(s.plan.id, "Tell me everything", long);
  await open(page, `/#/c/${s.plan.id}`);
  const box = page.locator('[data-pane="conv"] [data-scroller]');
  await expect.poll(() => box.evaluate((el) => el.scrollHeight - el.scrollTop - el.clientHeight)).toBeLessThan(2);
  const up = page.getByTestId("to-start");
  await expect(up).toBeVisible();
  await up.tap();
  const asked = row(page, "conv", "Tell me everything").first();
  await expect.poll(async () => {
    const [b, a] = [(await box.boundingBox())!, (await asked.boundingBox())!];
    return Math.round(a.y - b.y);
  }).toBeLessThan(20);
  await expect.poll(async () => (await asked.boundingBox())!.y >= (await box.boundingBox())!.y).toBe(true);
  await expect(up).toHaveCount(0);
  // a short reply in full view: no button
  await page.getByRole("button", { name: "Back" }).tap();
  await page.locator('[data-pane="home"] .row', { hasText: "Compare index funds" }).first().tap();
  await expect(row(page, "conv", "VT is the simplest choice.").first()).toBeVisible();
  await expect(page.getByTestId("to-start")).toHaveCount(0);
});

// 2026-12-17, on Alan's phone: a day-old stamp ("Wed Dec 16, 22:57") beside a reply squeezed it into the left
// half, a bubble whose stamp wrapped sat at the left, a long path ran over the model, call and menu, and the usage
// meter was at the strip's left end where he wants it at the right.
test("a message's time is on its own line under it; the model is under the title; the meter is at the right", async ({ page }) => {
  const s = await seedSmall();
  await control.machine("playground", "Playground"); // the tab strip and its meter
  const deep = await control.post("/topics", { parent_id: s.id("Roth IRA"), title: "Index funds with a long name" });
  const deeper = await control.post("/topics", { parent_id: deep.id, title: "Accumulating world funds" });
  const c = await control.chat(deeper.id, "Compare total expense ratios of the accumulating world funds for me please",
    "VWCE 0.22%, IWDA 0.20%, SWRD 0.12%, FWRA 0.15%. SWRD and FWRA are the cheap ones; FWRA also holds emerging markets.",
    { title: "Total expense ratios" });
  await open(page, `/#/c/${c.id}`);
  const reply = page.locator('[data-pane="conv"] .row.msg.agent').first();
  await expect(reply).toBeVisible();
  const [rowBox, text, when] = await Promise.all([reply.boundingBox(), reply.locator(".agent").boundingBox(), reply.locator(".when").boundingBox()]);
  expect(text!.width).toBeGreaterThan(rowBox!.width * 0.85);
  expect(when!.y).toBeGreaterThanOrEqual(text!.y + text!.height - 1);
  const mine = page.locator('[data-pane="conv"] .row.msg.user').first();
  const [mineBox, bubble, mineWhen] = await Promise.all([mine.boundingBox(), mine.locator(".bubble").boundingBox(), mine.locator(".when").boundingBox()]);
  expect(mineBox!.x + mineBox!.width - (bubble!.x + bubble!.width)).toBeLessThan(30); // at the right
  expect(mineWhen!.y).toBeGreaterThanOrEqual(bubble!.y + bubble!.height - 1);
  // the model and context sit on their own line under the title, so the title runs to the call and menu buttons
  // (Alan, 2026-12-19: on a phone they fought over one row and the title was cut to a word)
  const [title, model, menu] = await Promise.all([page.locator(".convhead h2").boundingBox(),
    page.locator(".convhead .modelinfo").boundingBox(), page.getByRole("button", { name: "Conversation menu" }).boundingBox()]);
  expect(model!.y).toBeGreaterThanOrEqual(title!.y + title!.height - 1);
  // (with large text even the whole line is too short for this title, and it ends in an ellipsis)
  if (page.viewportSize()!.width >= 390) await expect(page.locator(".convhead h2")).toHaveJSProperty("scrollWidth", await page.locator(".convhead h2").evaluate((el) => el.clientWidth));
  const column = (await page.locator(".convhead .convtitle").boundingBox())!;
  expect(menu!.x - (column.x + column.width)).toBeLessThan(80); // only the call button between them
  await noSideways(page);
  // the usage meter at the tab strip's right end, after the tabs
  await page.getByRole("button", { name: "Back" }).tap();
  const strip = page.locator("nav.modetabs");
  await expect(strip.locator(".usage")).toBeVisible();
  const [tabs, meter, nav] = await Promise.all([strip.locator(".modetablist").boundingBox(), strip.locator(".usage").boundingBox(), strip.boundingBox()]);
  expect(meter!.x).toBeGreaterThan(tabs!.x + tabs!.width - 1);
  expect(nav!.x + nav!.width - (meter!.x + meter!.width)).toBeLessThan(16);
});

// 2026-12-23, a pass over every screen at the large-text size.
/** Each button's words are on one line and inside the screen, wherever the dialog or bar puts it (a dialog clips what sticks
 *  out, so the page's own width does not tell). */
async function buttonsFit(buttons: Locator) {
  const width = buttons.page().viewportSize()!.width;
  expect(await buttons.count()).toBeGreaterThan(0);
  const bad = await buttons.evaluateAll((els, width) => els.filter((el) => {
    const b = el.getBoundingClientRect();
    return b.left < 0 || b.right > width || b.height > 46 || el.scrollWidth > el.clientWidth + 1;
  }).map((el) => el.textContent), width);
  expect(bad).toEqual([]);
}
const unclipped = (el: Element) => el.scrollWidth <= el.clientWidth && el.clientWidth > 0;

test("a reply and a subagent's card use the screen's width, inside its margins", async ({ page }) => {
  const s = await seedSmall();
  await control.say(s.plan.id, "Tell me more", "Tuesday is for the taxes and Wednesday for the gym. ".repeat(6));
  await control.subagent(s.plan.id, "Audit the tax export", "List them.", { model: "gemini-4-neon" });
  await open(page, `/#/c/${s.plan.id}`);
  const width = page.viewportSize()!.width;
  const reply = (await page.locator(".row.msg.agent .agent").last().boundingBox())!;
  expect(reply.x).toBeLessThanOrEqual(16);
  expect(width - (reply.x + reply.width)).toBeLessThanOrEqual(16);
  const card = page.locator(".subagentcard");
  expect(await card.locator(".desc").evaluate(unclipped)).toBe(true);
  const box = (await card.boundingBox())!;
  expect(box.x).toBeGreaterThanOrEqual(8);
  expect(box.x + box.width).toBeLessThanOrEqual(width - 8);
  await noSideways(page);
});

test("a topic's page shows the topic's name", async ({ page }) => {
  await seedSmall();
  await open(page);
  await longPress(page, row(page, "home", "Investing").first());
  await page.getByRole("menuitem", { name: "Details" }).tap();
  await row(page, "topic", "Roth IRA").first().waitFor();
  await longPress(page, row(page, "topic", "Roth IRA").first());
  await page.getByRole("menuitem", { name: "Details" }).tap();
  const title = page.locator('[data-pane="topic"] .panehead h2');
  await expect(title).toHaveText("Roth IRA");
  expect(await title.evaluate(unclipped)).toBe(true);
});

test("Ask's buttons and every effort of a new conversation fit the screen", async ({ page }) => {
  await seedSmall();
  await control.post("/_test/voice", { transcript: "hello" });
  await open(page);
  await page.getByRole("button", { name: "Ask" }).tap();
  const dialog = page.getByRole("dialog", { name: "Ask" });
  await expect(dialog.getByRole("button", { name: "Dictate" })).toBeVisible();
  await buttonsFit(dialog.locator(".dialogfoot button"));
  await dialog.getByRole("button", { name: "Cancel" }).tap();
  await page.getByRole("button", { name: "New conversation in Shopping" }).tap();
  const efforts = page.locator(".startsin .effort-choices");
  await page.evaluate(() => document.fonts.ready);
  await buttonsFit(efforts.locator("button"));
  expect(await efforts.evaluate(unclipped)).toBe(true);
});

test("holding the call button opens its sheet at the foot of the screen, every effort in view", async ({ page }) => {
  const s = await seedSmall();
  const tall = page.viewportSize()!.height;
  for (const width of [page.viewportSize()!.width, 360]) {
    await page.setViewportSize({ width, height: tall });
    await open(page, `/#/c/${s.plan.id}`);
    await page.locator('[data-pane="conv"] .panehead').getByRole("button", { name: /call/i }).dispatchEvent("contextmenu");
    const sheet = page.getByRole("dialog", { name: "Call on" });
    await expect(sheet).toBeVisible();
    await page.evaluate(() => document.fonts.ready);
    const at = (await sheet.boundingBox())!;
    expect(Math.round(at.y + at.height)).toBe(tall);
    const efforts = sheet.locator(".effort-choices");
    await buttonsFit(efforts.locator("button"));
    expect(await efforts.evaluate(unclipped)).toBe(true);
    expect((await efforts.boundingBox())!.height).toBeLessThan(44); // one row
    await page.reload();
  }
});

test("a call that rings has Decline beside Answer", async ({ page }) => {
  const s = await seedSmall();
  await open(page, `/#/c/${s.plan.id}`);
  const { call } = await control.post("/_test/call", { conversation_id: s.plan.id });
  const bar = page.locator(".callbar.ringing");
  await expect(bar).toBeVisible();
  await buttonsFit(bar.locator(".pill").filter({ visible: true }));
  const [no, yes] = [(await bar.locator(".decline").boundingBox())!, (await bar.locator(".answer").boundingBox())!];
  expect(no.y).toBe(yes.y);
  await noSideways(page);
  await control.post(`/_test/call/${call.id}/end`);
});

// Alan, 2026-12-29: a new reply opened at its end, and he always had to scroll back to where it starts.
test("a reply that waited unread is opened at its start; once read, at the end", async ({ page }) => {
  const s = await seedSmall();
  const long = Array.from({ length: 40 }, (_, i) => `Line ${i + 1} of a long answer.`).join("\n\n");
  await open(page);
  await control.say(s.plan.id, "Tell me everything", long, { read: false });
  const box = page.locator('[data-pane="conv"] [data-scroller]');
  const fromTop = async () => {
    const [b, r] = [(await box.boundingBox())!, (await row(page, "conv", "Line 1 of a long answer.").first().boundingBox())!];
    return Math.round(r.y - b.y);
  };
  const gap = () => box.evaluate((el) => el.scrollHeight - el.scrollTop - el.clientHeight);
  const go = () => page.locator('[data-pane="home"] .row', { hasText: "Plan the week" }).first().tap();
  await go();
  await expect.poll(fromTop).toBe(8);
  await page.waitForTimeout(500); // the read mark and its redraws leave it there
  expect(await fromTop()).toBe(8);
  await page.getByRole("button", { name: "Back" }).tap();
  await go();
  await expect.poll(gap).toBeLessThan(2);

  // One that comes while the end is on screen is followed as before.
  await control.say(s.plan.id, "And again", long.replaceAll("long", "second"), { read: false });
  await expect(row(page, "conv", "Line 40 of a second answer.")).toHaveCount(1);
  await expect.poll(gap).toBeLessThan(2);

  // One that came while the page was hidden is started at when it comes back (a tapped notification on a phone).
  const hide = (hidden: boolean) => page.evaluate((h) => {
    Object.defineProperty(document, "visibilityState", { configurable: true, get: () => (h ? "hidden" : "visible") });
    document.dispatchEvent(new Event("visibilitychange"));
  }, hidden);
  await hide(true);
  await control.say(s.plan.id, "Once more", long.replaceAll("long", "third"), { read: false });
  await expect(row(page, "conv", "Line 40 of a third answer.")).toHaveCount(1);
  await hide(false);
  await expect.poll(async () => Math.round((await row(page, "conv", "Line 1 of a third answer.").first().boundingBox())!.y - (await box.boundingBox())!.y)).toBe(8);
});

async function liveActivity(page: Page) {
  const { plan } = await seedSmall();
  await control.script(plan.id, [{ outcome: "reply", text: "ok", run_s: 20, activity: [] }]);
  let emit!: (frame: object) => void;
  await page.routeWebSocket("**/app/v2/events*", (socket) => {
    const server = socket.connectToServer();
    socket.onMessage((message) => server.send(message));
    server.onMessage((message) => socket.send(message));
    emit = (frame) => socket.send(JSON.stringify(frame));
  });
  await open(page, `/#/c/${plan.id}`);
  await page.getByRole("textbox", { name: "Message" }).fill("look");
  await page.getByRole("button", { name: "Send" }).tap();
  const live = page.locator("[data-live]");
  await expect(live).toBeVisible();
  const turn = { conversation_id: plan.id, turn_id: (await control.get(`/conversations/${plan.id}`)).turn_id };
  return { live, turn, emit };
}

test("automatic compaction replaces working and leaves a divider in the live steps", async ({ page }) => {
  const { live, turn, emit } = await liveActivity(page);
  emit({ ...turn, type: "turn_status", status: "Thinking…", phase: "thinking" });
  await expect(live).toContainText("Thinking…");
  emit({ ...turn, type: "turn_status", status: "Compacting context…", phase: "compaction" });
  await expect(live).toContainText("Compacting context…");
  emit({ ...turn, type: "turn_status", status: null });
  emit({ ...turn, type: "activity", reset: false, running: [], items: [{
    id: "a_compact", kind: "narration", tool: null, server: null, label: null, detail: null, changing: false,
    subagent: false, text: "Context compacted", compaction: "completed", at: Date.now() / 1000,
  }] });
  await expect(live.locator(".compaction")).toHaveText("Context compacted");
  await expect(live).not.toContainText("Compacting context…");
  await expect(live).toContainText("Waiting for the next step…");
  await noSideways(page);
  await page.screenshot({ path: `test-results/compact-${page.viewportSize()!.width}.png` });
});

test("tool descriptions collapse to a preview and expand to the original command", async ({ page }) => {
  const { live, turn, emit } = await liveActivity(page);
  const detail = "printf '  test  '\n" + "echo ok";
  emit({ ...turn, type: "activity", reset: false, running: [], items: [{
    id: "a_cmd", kind: "tool", tool: "Bash", server: null, label: "Bash", detail, changing: false,
    subagent: false, text: null, description: "Check terminal output", at: Date.now() / 1000,
  }] });
  const row = live.locator(".liveitem").filter({ hasText: "Bash" });
  await expect(row.locator(".step-detail")).toHaveText("Check terminal output");
  await page.screenshot({ path: `test-results/description-${page.viewportSize()!.width}.png` });
  await row.tap();
  expect(await row.locator(".step-detail").textContent()).toBe(detail);
  await noSideways(page);
  await row.tap();
  await expect(row.locator(".step-detail")).toHaveText("Check terminal output");
});
