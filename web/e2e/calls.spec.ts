// Calls in the tab, against the fake (which echoes a call's audio back) with Chromium's fake
// microphone: the audio really goes through getUserMedia, the worklet and the socket.
import { expect, test, type Page } from "@playwright/test";
import { control, keys, open, seedSmall } from "./helpers.ts";

test.use({
  launchOptions: { args: ["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream", "--autoplay-policy=no-user-gesture-required"] },
  permissions: ["microphone"],
});

const bar = (page: Page) => page.locator(".callbar");
const leader = (page: Page, ...rest: string[]) => keys(page, "Space", ...rest);
const counts = (page: Page) => page.evaluate(() => {
  const s = (window as unknown as { claub: { calls: { session: { framesSent: number; framesReceived: number } | null } } }).claub.calls.session;
  return s ? { sent: s.framesSent, received: s.framesReceived } : null;
});
const current = async () => (await control.get("/calls/current")).call;

test("a call in a conversation: start by key, audio both ways, mute, hang up", async ({ page }) => {
  const s = await seedSmall();
  await open(page, `/#/c/${s.plan.id}`);
  await expect(page.locator('[data-pane="conv"] h2')).toHaveText("Plan the week");
  await expect(bar(page)).toHaveCount(0);

  await leader(page, "v", "v");
  await expect(bar(page)).toHaveAttribute("data-call", "connected");
  await expect(bar(page)).toContainText("Plan the week");
  await expect(bar(page).locator("[data-who]")).toHaveCount(0); // no speaking/listening chip
  const call = await current();
  expect(call).toMatchObject({ conversation_id: s.plan.id, direction: "outgoing", state: "connected" });

  // 20 ms frames go up, and the fake's echo comes back down and is played
  await expect.poll(async () => (await counts(page))!.sent, { timeout: 5000 }).toBeGreaterThan(25);
  await expect.poll(async () => (await counts(page))!.received, { timeout: 5000 }).toBeGreaterThan(25);
  await expect(bar(page).locator("[data-timer]")).toHaveText(/^0:0[0-9]$/);

  // muted: nothing is sent
  await leader(page, "v", "m");
  await expect(bar(page).locator("button.mute")).toHaveAttribute("aria-pressed", "true");
  const at = (await counts(page))!.sent;
  await page.waitForTimeout(400);
  expect((await counts(page))!.sent - at).toBeLessThanOrEqual(1);
  await bar(page).getByRole("button", { name: "Unmute" }).click();
  await expect.poll(async () => (await counts(page))!.sent).toBeGreaterThan(at + 5);

  await bar(page).getByRole("button", { name: "Hang up" }).click();
  await expect(bar(page)).toHaveAttribute("data-call", "ended");
  await expect(bar(page)).toContainText("Call ended");
  expect(await counts(page)).toBeNull();
  await expect.poll(current).toBeNull();
  // the microphone is let go
  expect(await page.evaluate(() => (window as unknown as { claub: { calls: { session: unknown } } }).claub.calls.session)).toBeNull();
  await expect(page.locator('[data-pane="conv"] .row.kind-call', { hasText: "Call, 1 min" })).toBeVisible();
  await expect(bar(page)).toHaveCount(0, { timeout: 6000 });
});

test("the bar names the default microphone and follows it when the default moves, mid-call", async ({ page }) => {
  const s = await seedSmall();
  await open(page, `/#/c/${s.plan.id}`);
  const inputs = await page.evaluate(async () => (await navigator.mediaDevices.enumerateDevices()).filter((d) => d.kind === "audioinput").map((d) => d.deviceId));
  await leader(page, "v", "v");
  await expect(bar(page)).toHaveAttribute("data-call", "connected");
  // Chromium's fake devices list a `default` input, which the call opens; the bar drops "Default - "
  expect(inputs).toContain("default");
  const mic = bar(page).locator("[data-mic]");
  await expect(mic).toHaveText(/^Mic: (?!Default - )\S/);
  const before = await mic.textContent();
  // the meter moves with the frames sent (the fake microphone beeps), and is flat while muted
  const meter = bar(page).locator("[data-meter]");
  // the beep is short: watch for it closely
  const meterLights = () => page.waitForFunction(() => document.querySelector(".callbar [data-meter]")?.getAttribute("data-on") === "1", null, { polling: 20, timeout: 5000 });
  await meterLights();
  await leader(page, "v", "m");
  await expect(bar(page).locator("button.mute")).toHaveAttribute("aria-pressed", "true");
  await page.waitForTimeout(250); // what was sent just before muting fades
  for (let i = 0; i < 15; i++) {
    await page.waitForTimeout(100);
    expect(await meter.getAttribute("data-on")).toBe("");
  }
  const track = () => page.evaluate(() => {
    const w = window as unknown as { claub: { calls: { session: { audio: { mic: { track: MediaStreamTrack } } } } }; firstTrack?: MediaStreamTrack };
    const t = w.claub.calls.session.audio.mic.track;
    w.firstTrack ??= t;
    return { label: t.label, enabled: t.enabled, first: t === w.firstTrack, firstState: w.firstTrack.readyState };
  });
  expect(await track()).toMatchObject({ enabled: false, first: true, firstState: "live" });

  // The system default moves to another device: the browser's list says so and fires devicechange.
  await page.evaluate(() => {
    const md = navigator.mediaDevices;
    const real = md.enumerateDevices.bind(md);
    const realGum = md.getUserMedia.bind(md);
    md.enumerateDevices = async () => (await real()).map((d) => d.kind === "audioinput" && d.deviceId === "default"
      ? ({ kind: d.kind, deviceId: d.deviceId, groupId: "moved", label: "Default - Desk Mic", toJSON: () => ({}) } as MediaDeviceInfo) : d);
    md.getUserMedia = async (c) => {
      const stream = await realGum(c);
      Object.defineProperty(stream.getAudioTracks()[0], "label", { value: "Default - Desk Mic" });
      return stream;
    };
    md.dispatchEvent(new Event("devicechange"));
  });
  await expect(mic).toHaveText("Mic: Desk Mic");
  expect(before).not.toBe("Mic: Desk Mic");
  await expect(bar(page)).toHaveAttribute("data-call", "connected");
  // a new track, still muted; the old one is stopped
  expect(await track()).toEqual({ label: "Default - Desk Mic", enabled: false, first: false, firstState: "ended" });
  await leader(page, "v", "m");
  // the new track feeds the same worklet and socket: frames keep going up
  const at = (await counts(page))!.sent;
  await expect.poll(async () => (await counts(page))!.sent, { timeout: 5000 }).toBeGreaterThan(at + 20);
  await meterLights();
  await bar(page).getByRole("button", { name: "Hang up" }).click();
  await expect(bar(page)).toHaveAttribute("data-call", "ended");
});

test("a call in a topic makes a new conversation and opens it; Space v h hangs up", async ({ page }) => {
  const s = await seedSmall();
  await open(page, `/#/t/${s.id("Research")}`);
  // a topic's address puts the tree's cursor on it; its menu calls
  await expect(page.locator('[data-pane="home"] .row.cursor')).toContainText("Research");
  await page.locator('[data-pane="home"] .row.tree.topic', { hasText: "Research" }).click({ button: "right" });
  await page.getByRole("menuitem", { name: "Call", exact: true }).click();
  await expect(bar(page)).toHaveAttribute("data-call", "connected");
  const call = await current();
  expect(call.topic_id).toBe(s.id("Research"));
  await expect(page.locator('[data-pane="conv"] h2')).toHaveText("Call");
  await leader(page, "v", "h");
  await expect(bar(page)).toHaveAttribute("data-call", "ended");
  await expect.poll(current).toBeNull();
});

test("busy: a call already running elsewhere is refused in words; it does not ring here", async ({ page }) => {
  const s = await seedSmall();
  await open(page, `/#/c/${s.plan.id}`);
  await control.post("/calls", { conversation_id: s.funds.id }); // the phone calls
  await page.waitForTimeout(300);
  await expect(bar(page)).toHaveCount(0);
  await page.locator('[data-pane="conv"]').getByRole("button", { name: "Call (Space v v)" }).click();
  await expect(page.locator(".toast")).toHaveText("Another call is in progress, in Roth IRA.");
  await expect(bar(page)).toHaveCount(0);
});

test("one in the trash can be called; none in a closed topic", async ({ page }) => {
  const s = await seedSmall();
  await open(page, `/#/c/${s.plan.id}`);
  await control.post(`/conversations/${s.plan.id}/trash`, {});
  await expect(page.locator('[data-pane="conv"] .chip', { hasText: "trash" })).toBeVisible();
  await expect(page.locator('[data-pane="conv"]').getByRole("button", { name: "Call (Space v v)" })).toBeVisible();
  await control.post(`/topics/${s.id("Main")}/close`, {});
  await expect(page.getByRole("button", { name: "Call (Space v v)" })).toHaveCount(0);
  await leader(page, "v", "v");
  await expect(page.locator(".toast")).toHaveText("The topic is closed. Reopen it to call.");
});

test("an incoming call rings in the tab and is answered", async ({ page }) => {
  const s = await seedSmall();
  await open(page);
  const { call } = await control.post("/_test/call", { conversation_id: s.plan.id });
  await expect(bar(page)).toHaveAttribute("data-call", "ringing");
  await expect(bar(page)).toContainText("Incoming call");
  await expect(bar(page)).toContainText("Plan the week");
  expect(await counts(page)).toBeNull(); // no microphone, no socket while it rings
  await bar(page).getByRole("button", { name: "Answer" }).click();
  await expect(bar(page)).toHaveAttribute("data-call", "connected");
  await expect.poll(async () => (await counts(page))?.received ?? 0, { timeout: 5000 }).toBeGreaterThan(10);
  expect((await current()).state).toBe("connected");
  // the agent hangs up
  await control.post(`/_test/call/${call.id}/end`);
  await expect(bar(page)).toHaveAttribute("data-call", "ended");
  expect(await counts(page)).toBeNull();
});

test("an incoming call is declined by key, and one that ends before an answer stops ringing", async ({ page }) => {
  const s = await seedSmall();
  await open(page);
  await control.post("/_test/call", { conversation_id: s.plan.id });
  await expect(bar(page)).toHaveAttribute("data-call", "ringing");
  await leader(page, "v", "d");
  await expect(bar(page)).toHaveAttribute("data-call", "ended");
  await expect(bar(page)).toContainText("Declined");
  await expect.poll(current).toBeNull();

  await page.waitForTimeout(4500);
  const second = (await control.post("/_test/call", { conversation_id: s.funds.id })).call;
  await expect(bar(page)).toHaveAttribute("data-call", "ringing");
  await control.post(`/_test/call/${second.id}/end`); // rang out, or hung up, before an answer here
  await expect(bar(page)).toHaveAttribute("data-call", "ended");
  await expect(bar(page)).toContainText("No answer");
});

test("the voice model and effort: the menu sets them with the model and effort pills; holding the call button picks them and calls (2.36, 2.38)", async ({ page }) => {
  const s = await seedSmall();
  await open(page, `/#/c/${s.plan.id}`);
  const voiceModel = async () => (await control.get(`/conversations/${s.plan.id}`)).voice_model_override;
  const voiceEffort = async () => (await control.get(`/conversations/${s.plan.id}`)).voice_effort_override;
  await page.getByRole("button", { name: "Conversation menu" }).click();
  await page.getByRole("menuitem", { name: "Voice model and effort", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Voice model and effort" });
  await dialog.locator(".model-choices").getByRole("button", { name: "Sonnet 5" }).click();
  await expect.poll(voiceModel).toBe("sonnet");
  await expect(dialog.locator(".model-choices").getByRole("button", { pressed: true })).toHaveText(["Sonnet 5"]);
  // medium (dashed) until one is picked
  await expect(dialog.locator(".effort-choices").getByRole("button", { pressed: true })).toHaveText(["Med"]);
  await dialog.locator(".effort-choices").getByRole("button", { name: "High", exact: true }).click();
  await expect.poll(voiceEffort).toBe("high");
  await dialog.locator(".effort-choices").getByRole("button", { name: "Med" }).click();
  await expect.poll(voiceEffort).toBeNull();
  await dialog.getByRole("button", { name: "Done" }).click();
  await expect(dialog).toHaveCount(0);
  expect(await current()).toBeNull();

  // held: the same pills, and a pick is the call
  const button = page.locator('[data-pane="conv"]').getByRole("button", { name: "Call (Space v v)" });
  const box = (await button.boundingBox())!;
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  await page.mouse.down();
  const calling = page.getByRole("dialog", { name: "Call on" });
  await expect(calling).toBeVisible();
  await page.mouse.up();
  expect(await current()).toBeNull(); // the release that ends the hold is not a click
  await expect(calling.locator(".model-choices").getByRole("button", { pressed: true })).toHaveText(["Sonnet 5"]);
  await calling.locator(".effort-choices").getByRole("button", { name: "Low" }).click();
  expect(await current()).toBeNull(); // an effort only chooses
  await calling.locator(".model-choices").getByRole("button", { name: "Gemini 4 Neon" }).click();
  await expect(bar(page)).toHaveAttribute("data-call", "connected");
  expect((await current()).conversation_id).toBe(s.plan.id);
  expect(await voiceModel()).toBe("gemini-4-neon");
  expect(await voiceEffort()).toBe("low");
  await leader(page, "v", "h");
  await expect.poll(current).toBeNull();

  // a right click holds it too; "Other model…" calls on the one typed
  await expect(bar(page)).toHaveCount(0, { timeout: 6000 }); // the ended call's bar goes first
  await button.click({ button: "right" });
  await calling.getByRole("button", { name: "Other model…" }).click();
  await page.getByRole("dialog").locator("input").fill("haiku");
  await page.getByRole("button", { name: "Call", exact: true }).click();
  await expect(bar(page)).toHaveAttribute("data-call", "connected");
  expect(await voiceModel()).toBe("haiku");
  await leader(page, "v", "h");
  await expect.poll(current).toBeNull();
});

test("a topic's voice model and effort are set in its settings with the same pills, and its conversations' calls default to them (2.39)", async ({ page }) => {
  const s = await seedSmall();
  await open(page, `/#/c/${s.plan.id}`);
  const voice = async () => (await control.topicByTitle("Main")).settings.voice;
  await leader(page, "t", "s");
  const panel = page.getByRole("dialog", { name: "Topic settings" });
  const setting = panel.locator('[data-setting="voice"]');
  await setting.locator(".model-choices").getByRole("button", { name: "Sonnet 5" }).click();
  await expect.poll(voice).toEqual({ model: "sonnet" });
  // medium (dashed) until one is picked
  await expect(setting.locator(".effort-choices").getByRole("button", { pressed: true })).toHaveText(["Med"]);
  await setting.locator(".effort-choices").getByRole("button", { name: "High", exact: true }).click();
  await expect.poll(voice).toEqual({ model: "sonnet", effort: "high" });
  await expect(setting.locator(".from")).toHaveText("set here");
  await setting.locator("input").fill("haiku");
  await setting.locator("input").press("Enter");
  await expect.poll(voice).toEqual({ model: "haiku", effort: "high" });
  await panel.locator(".dialogfoot").getByRole("button", { name: "Close" }).click();

  // the conversation's voice picker: the topic's effort is the dashed default, and picking it names nothing
  await page.getByRole("button", { name: "Conversation menu" }).click();
  await page.getByRole("menuitem", { name: "Voice model and effort", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Voice model and effort" });
  await expect(dialog.locator(".effort-choices").getByRole("button", { pressed: true })).toHaveText(["High"]);
  await expect(dialog.locator(".effort-choices .topic")).toHaveText(["High"]);
  await dialog.getByRole("button", { name: "Done" }).click();

  // a click on the topic's own effort takes it out again; Clear takes the whole voice setting
  await leader(page, "t", "s");
  await setting.locator(".effort-choices").getByRole("button", { name: "High", exact: true }).click();
  await expect.poll(voice).toEqual({ model: "haiku" });
  await panel.getByRole("button", { name: "Clear Voice" }).click();
  await expect.poll(voice).toBeUndefined();
});
