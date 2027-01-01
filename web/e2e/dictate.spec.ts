// Dictation (the composer's mic) against the fake, with Chromium's fake microphone playing a steady
// tone from a file, so every frame is voiced: the fake shows one more word of its transcript every
// 10 voiced frames and sends the whole of it as `final` after `end`.
import { mkdirSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { expect, test, type Page } from "@playwright/test";
import { control, keys, open, row, seedSmall } from "./helpers.ts";

/** One second of a 440 Hz tone, 16 kHz mono s16le, as a WAV file (Chromium loops it). */
function toneWav(): string {
  const rate = 16000, n = rate;
  const buf = Buffer.alloc(44 + n * 2);
  buf.write("RIFF", 0); buf.writeUInt32LE(36 + n * 2, 4); buf.write("WAVE", 8);
  buf.write("fmt ", 12); buf.writeUInt32LE(16, 16); buf.writeUInt16LE(1, 20); buf.writeUInt16LE(1, 22);
  buf.writeUInt32LE(rate, 24); buf.writeUInt32LE(rate * 2, 28); buf.writeUInt16LE(2, 32); buf.writeUInt16LE(16, 34);
  buf.write("data", 36); buf.writeUInt32LE(n * 2, 40);
  for (let i = 0; i < n; i++) buf.writeInt16LE(Math.round(Math.sin((2 * Math.PI * 440 * i) / rate) * 12000), 44 + i * 2);
  const dir = join(tmpdir(), "claub-e2e");
  mkdirSync(dir, { recursive: true });
  const path = join(dir, "tone.wav");
  writeFileSync(path, buf);
  return path;
}

test.use({
  launchOptions: { args: ["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream", `--use-file-for-fake-audio-capture=${toneWav()}`] },
  permissions: ["microphone"],
});

const TRANSCRIPT = "remind me to call the dentist about Tuesday";
const bar = (page: Page) => page.getByTestId("dictation");

test("dictating in a conversation: the words as Claub hears them, then Stop and send sends them all", async ({ page }) => {
  const s = await seedSmall();
  await control.post("/_test/voice", { transcript: TRANSCRIPT });
  await open(page, `/#/c/${s.plan.id}`);
  await expect(page.locator('[data-pane="conv"] h2')).toHaveText("Plan the week");

  // the mic stands in send's place while the box is empty, and beside send once it has text
  const mic = page.getByRole("button", { name: "Dictate" });
  await expect(mic).toBeVisible();
  await expect(page.getByRole("button", { name: "Send" })).toHaveCount(0);
  await page.locator("#message-box").fill("typed");
  await expect(mic).toBeVisible();
  await expect(page.getByRole("button", { name: "Send" })).toBeEnabled();
  await page.locator("#message-box").fill("");

  await mic.click();
  await expect(bar(page)).toBeVisible();
  await expect(page.locator("#message-box")).toHaveCount(0);
  await expect(page.getByTestId("dictation-status")).toHaveText("Listening");
  await expect(page.getByTestId("dictation")).toHaveAttribute("data-heard", /^remind me to/);

  // a dropped socket: the words are kept, a new socket carries on (resuming, the same dictation)
  const dropped = await control.post("/_test/dictate/drop");
  expect(dropped.dropped).toBe(1);
  await expect(page.getByTestId("dictation-status")).toHaveText("Listening");
  await expect(page.getByTestId("dictation")).toHaveAttribute("data-heard", /^remind me to call the/);

  await page.getByRole("button", { name: "Stop and send" }).click();
  await expect(bar(page)).toHaveCount(0);
  await expect(page.locator("#message-box")).toBeVisible();
  await expect(page.getByTestId("dictating")).toContainText("Transcribing…");
  await expect(page.getByTestId("dictating")).toHaveCount(0);
  await expect(row(page, "conv", TRANSCRIPT).first()).toBeVisible();
  const messages = (await control.get(`/conversations/${s.plan.id}/messages`)).messages;
  expect(messages.filter((m: { role: string; text: string }) => m.role === "user" && m.text === TRANSCRIPT)).toHaveLength(1);
});

test("files picked with an empty box: the mic stands beside send and the dictated words take the files", async ({ page }) => {
  const s = await seedSmall();
  await control.post("/_test/voice", { transcript: TRANSCRIPT });
  await open(page, `/#/c/${s.plan.id}`);
  await page.getByTestId("attach-input").setInputFiles({ name: "notes.txt", mimeType: "text/plain", buffer: Buffer.from("dentist at 9") });
  const picked = page.getByLabel("Files to send");
  await expect(picked.locator(".pickedfile.ready")).toHaveCount(1);
  await expect(page.getByRole("button", { name: "Send" })).toBeEnabled();
  const mic = page.getByRole("button", { name: "Dictate" });
  await expect(mic).toBeEnabled();

  await mic.click();
  await expect(page.getByTestId("dictation")).toHaveAttribute("data-heard", /^remind me/);
  await page.getByRole("button", { name: "Stop and send" }).click();
  const mine = page.locator('[data-pane="conv"] .row.msg.user', { hasText: TRANSCRIPT });
  await expect(mine.getByRole("link", { name: "notes.txt" })).toBeVisible();
  await expect(picked).toHaveCount(0);
  const messages = (await control.get(`/conversations/${s.plan.id}/messages`)).messages;
  const sent = messages.filter((m: { role: string; text: string }) => m.role === "user" && m.text === TRANSCRIPT);
  expect(sent).toHaveLength(1);
  expect(sent[0].attachments.map((a: { name: string }) => a.name)).toEqual(["notes.txt"]);
});

test("typed text, then dictation: the message is the text and the words; Cancel gives the text back", async ({ page }) => {
  const s = await seedSmall();
  await control.post("/_test/voice", { transcript: TRANSCRIPT });
  await open(page, `/#/c/${s.plan.id}`);
  const box = page.locator("#message-box");
  await box.fill("Pasted: https://example.com/a ");

  // Cancel: the typed text is back in the box, and in its saved draft
  await page.getByRole("button", { name: "Dictate" }).click();
  await expect(box).toHaveCount(0);
  await expect(page.getByTestId("dictation")).toHaveAttribute("data-heard", /^Pasted: https:\/\/example\.com\/a remind/);
  await page.getByRole("button", { name: "Cancel dictation" }).click();
  await expect(box).toHaveValue("Pasted: https://example.com/a ");

  await page.getByRole("button", { name: "Dictate" }).click();
  await expect(page.getByTestId("dictation")).toHaveAttribute("data-heard", /^Pasted: https:\/\/example\.com\/a remind me/);
  await page.getByRole("button", { name: "Stop and send" }).click();
  await expect(box).toHaveValue("");
  await expect(page.getByTestId("dictating")).toContainText("Pasted: https://example.com/a remind");
  const text = `Pasted: https://example.com/a ${TRANSCRIPT}`;
  await expect(row(page, "conv", text).first()).toBeVisible();
  const messages = (await control.get(`/conversations/${s.plan.id}/messages`)).messages;
  expect(messages.filter((m: { role: string; text: string }) => m.role === "user" && m.text === text)).toHaveLength(1);
  await page.reload();
  await expect(page.locator("#message-box")).toHaveValue(""); // its draft went with it
});

test("files attached while a dictation listens go with its words", async ({ page }) => {
  const s = await seedSmall();
  await control.post("/_test/voice", { transcript: TRANSCRIPT });
  await open(page, `/#/c/${s.plan.id}`);
  await page.getByRole("button", { name: "Dictate" }).click();
  await expect(page.getByTestId("dictation")).toHaveAttribute("data-heard", /^remind me/);
  await expect(bar(page).getByRole("button", { name: "Attach files" })).toBeVisible();
  await page.getByTestId("attach-input").setInputFiles({ name: "notes.txt", mimeType: "text/plain", buffer: Buffer.from("dentist at 9") });
  // a pasted file too, though there is no message box while it listens
  await page.evaluate(() => {
    const data = new DataTransfer();
    data.items.add(new File(["png bytes"], "shot.png", { type: "image/png" }));
    document.body.dispatchEvent(new ClipboardEvent("paste", { clipboardData: data, bubbles: true, cancelable: true }));
  });
  const picked = page.getByLabel("Files to send");
  await expect(picked.locator(".pickedfile")).toHaveText([/notes\.txt/, /shot\.png/]);
  await expect(bar(page)).toBeVisible();
  await page.getByRole("button", { name: "Stop and send" }).click();
  const mine = page.locator('[data-pane="conv"] .row.msg.user', { hasText: TRANSCRIPT });
  await expect(mine.getByRole("link", { name: "notes.txt" })).toBeVisible();
  await expect(picked).toHaveCount(0);
  const messages = (await control.get(`/conversations/${s.plan.id}/messages`)).messages;
  const sent = messages.filter((m: { role: string; text: string }) => m.role === "user" && m.text === TRANSCRIPT);
  expect(sent).toHaveLength(1);
  expect(sent[0].attachments.map((a: { name: string }) => a.name)).toEqual(["notes.txt", "shot.png"]);
});

test("Cancel drops the dictation and sends nothing", async ({ page }) => {
  const s = await seedSmall();
  await control.post("/_test/voice", { transcript: TRANSCRIPT });
  await open(page, `/#/c/${s.plan.id}`);
  await page.getByRole("button", { name: "Dictate" }).click();
  await expect(page.getByTestId("dictation")).toHaveAttribute("data-heard", /^remind/);
  await page.getByRole("button", { name: "Cancel dictation" }).click();
  await expect(bar(page)).toHaveCount(0);
  await expect(page.locator("#message-box")).toBeVisible();
  await page.waitForTimeout(1500);
  await expect(page.getByTestId("dictating")).toHaveCount(0);
  const messages = (await control.get(`/conversations/${s.plan.id}/messages`)).messages;
  expect(messages.some((m: { text: string }) => m.text.includes("dentist about"))).toBe(false);
});

test("Ask by dictation (on typed text): the dialog closes at Stop and send, and the routed message opens once it is in", async ({ page }) => {
  const s = await seedSmall();
  await control.post("/_test/voice", { transcript: TRANSCRIPT });
  await control.route({ topic_id: s.id("Main"), conversation_id: null, reason: "it is a reminder" });
  await open(page);
  await keys(page, "Space", "a");
  const ask = page.getByRole("dialog", { name: "Ask" });
  await page.keyboard.type("Note:");
  await ask.getByRole("button", { name: "Dictate" }).click();
  await expect(ask.getByTestId("dictation")).toHaveAttribute("data-heard", /^Note: remind me/);
  await ask.getByRole("button", { name: "Stop and send" }).click();
  await expect(ask).toHaveCount(0);
  await expect(page.locator("[data-routed]")).toContainText("sent to");
  await expect(row(page, "conv", `Note: ${TRANSCRIPT}`).first()).toBeVisible();
});

test("a new conversation's first message by dictation", async ({ page }) => {
  const s = await seedSmall();
  await control.post("/_test/voice", { transcript: TRANSCRIPT });
  await open(page);
  await row(page, "home", "Shopping").getByRole("button", { name: "New conversation in Shopping" }).click();
  await expect(page.locator('[data-pane="conv"] h2')).toHaveText("New conversation");
  await page.getByRole("button", { name: "Dictate" }).click();
  await expect(page.getByTestId("dictation")).toHaveAttribute("data-heard", /^remind/);
  await page.getByRole("button", { name: "Stop and send" }).click();
  await expect(page.getByTestId("dictating")).toBeVisible();
  await expect(row(page, "conv", TRANSCRIPT).first()).toBeVisible();
  const convs = (await control.get(`/conversations?scope=all&topic=${s.id("Shopping")}`)).conversations;
  expect(convs.some((c: { title: string }) => c.title.startsWith("remind me"))).toBe(true);
});

test("Enter in the conversation starts a dictation and stops it (Stop and send), from the keyboard alone", async ({ page }) => {
  const s = await seedSmall();
  await control.post("/_test/voice", { transcript: TRANSCRIPT });
  await open(page, `/#/c/${s.plan.id}`);
  await expect(page.locator('[data-pane="conv"] h2')).toHaveText("Plan the week");

  await page.locator("#message-box").focus();
  await page.keyboard.type("hi"); // in the box Enter sends what was typed
  await page.keyboard.press("Enter");
  await expect(page.locator("#message-box")).toHaveValue("");
  await expect(bar(page)).toHaveCount(0);
  await page.keyboard.press("Escape");

  await keys(page, "Enter");
  await expect(page.getByTestId("dictation")).toHaveAttribute("data-heard", /^remind me/);
  await keys(page, "Enter");
  await expect(bar(page)).toHaveCount(0);
  await expect(row(page, "conv", TRANSCRIPT).first()).toBeVisible();

  // in the box with nothing in it (no text, no files), Enter dictates too
  await page.locator("#message-box").focus();
  await keys(page, "Enter");
  await expect(page.getByTestId("dictation")).toHaveAttribute("data-heard", /^remind me/);
  await keys(page, "Enter");
  await expect(bar(page)).toHaveCount(0);
  await expect.poll(async () => ((await control.get(`/conversations/${s.plan.id}/messages`)).messages as { role: string; text: string }[])
    .filter((m) => m.role === "user" && m.text === TRANSCRIPT).length).toBe(2);
});

test("Enter in the box with a file picked sends the file, not a dictation", async ({ page }) => {
  const s = await seedSmall();
  await control.post("/_test/voice", { transcript: TRANSCRIPT });
  await open(page, `/#/c/${s.plan.id}`);
  await expect(page.locator('[data-pane="conv"] h2')).toHaveText("Plan the week");
  await page.getByTestId("attach-input").setInputFiles({ name: "notes.txt", mimeType: "text/plain", buffer: Buffer.from("hello") });
  await expect(page.getByLabel("Files to send").locator(".pickedfile.ready")).toHaveCount(1);
  await page.locator("#message-box").focus();
  await keys(page, "Enter");
  await expect(page.getByLabel("Files to send")).toHaveCount(0);
  await expect(bar(page)).toHaveCount(0);
});

test("Enter stops a listening dictation and sends it, unless a field or a button has the keys", async ({ page }) => {
  const s = await seedSmall();
  await control.post("/_test/voice", { transcript: TRANSCRIPT });
  await open(page, `/#/c/${s.plan.id}`);
  await expect(page.locator('[data-pane="conv"] h2')).toHaveText("Plan the week");

  await page.getByRole("button", { name: "Dictate" }).click();
  await expect(bar(page)).toHaveAttribute("data-heard", /^remind me/);
  // a focused button keeps Enter: on Cancel it cancels
  await page.getByRole("button", { name: "Cancel dictation" }).focus();
  await page.keyboard.press("Enter");
  await expect(bar(page)).toHaveCount(0);
  await expect(page.getByTestId("dictating")).toHaveCount(0);

  await page.getByRole("button", { name: "Dictate" }).click();
  await expect(bar(page)).toHaveAttribute("data-heard", /^remind me/);
  await page.keyboard.press("Enter");
  await expect(bar(page)).toHaveCount(0);
  await expect(row(page, "conv", TRANSCRIPT).first()).toBeVisible();
  const messages = (await control.get(`/conversations/${s.plan.id}/messages`)).messages;
  expect(messages.filter((m: { role: string; text: string }) => m.role === "user" && m.text === TRANSCRIPT)).toHaveLength(1);
});

// Alan, 2027-01-01: Esc cancels; a tap of Option no longer dictates.
test("Esc cancels a listening dictation and sends nothing; Option alone does nothing", async ({ page }) => {
  const s = await seedSmall();
  await control.post("/_test/voice", { transcript: TRANSCRIPT });
  await open(page, `/#/c/${s.plan.id}`);
  await expect(page.locator('[data-pane="conv"] h2')).toHaveText("Plan the week");

  await keys(page, "Alt");
  await page.waitForTimeout(300);
  await expect(bar(page)).toHaveCount(0);

  // started by Enter in the empty box
  await page.locator("#message-box").focus();
  await keys(page, "Enter");
  await expect(bar(page)).toHaveAttribute("data-heard", /^remind me/);
  await keys(page, "Alt"); // does not stop it either
  await expect(bar(page)).toHaveCount(1);
  // a key sequence under way takes the first Esc
  await keys(page, "Space", "Escape");
  await expect(bar(page)).toHaveCount(1);
  await keys(page, "Escape");
  await expect(bar(page)).toHaveCount(0);

  // after typed text, by the mic: the text comes back
  await page.locator("#message-box").fill("note:");
  await page.getByRole("button", { name: "Dictate" }).click();
  await expect(bar(page)).toHaveAttribute("data-heard", /^note: remind me/);
  await keys(page, "Escape");
  await expect(bar(page)).toHaveCount(0);
  await expect(page.locator("#message-box")).toHaveValue("note:");
  await expect(page.getByTestId("dictating")).toHaveCount(0);
  const messages = (await control.get(`/conversations/${s.plan.id}/messages`)).messages as { role: string; text: string }[];
  expect(messages.some((m) => m.role === "user" && m.text.includes("remind me"))).toBe(false);
});

test("Esc cancels Ask's dictation and keeps the dialog; a second Esc closes it", async ({ page }) => {
  await seedSmall();
  await control.post("/_test/voice", { transcript: TRANSCRIPT });
  await open(page);
  await keys(page, "Space", "a");
  const ask = page.getByRole("dialog", { name: "Ask" });
  await ask.getByRole("button", { name: "Dictate" }).click();
  await expect(ask.getByTestId("dictation")).toHaveAttribute("data-heard", /^remind me/);
  await keys(page, "Escape");
  await expect(bar(page)).toHaveCount(0);
  await expect(ask).toBeVisible();
  await keys(page, "Escape");
  await expect(ask).toHaveCount(0);
});

test("Enter sends Ask's dictation", async ({ page }) => {
  const s = await seedSmall();
  await control.post("/_test/voice", { transcript: TRANSCRIPT });
  await control.route({ topic_id: s.id("Main"), conversation_id: null, reason: "it is a reminder" });
  await open(page);
  await keys(page, "Space", "a");
  const ask = page.getByRole("dialog", { name: "Ask" });
  await ask.getByRole("button", { name: "Dictate" }).click();
  await expect(ask.getByTestId("dictation")).toHaveAttribute("data-heard", /^remind me/);
  await page.keyboard.press("Enter");
  await expect(ask).toHaveCount(0);
  await expect(row(page, "conv", TRANSCRIPT).first()).toBeVisible();
});

test("starting a dictation in another conversation while one listens sends that one and queues the next behind it", async ({ page }) => {
  const s = await seedSmall();
  await control.post("/_test/voice", { transcript: TRANSCRIPT });
  await open(page, `/#/c/${s.plan.id}`);
  await page.getByRole("button", { name: "Dictate" }).click();
  await expect(page.getByTestId("dictation")).toHaveAttribute("data-heard", /^remind me/);

  // Over to the other conversation: the first still listens there; the mic here starts the next.
  await page.locator('[data-pane="home"] .row', { hasText: "Compare index funds" }).first().click();
  await expect(page.locator('[data-pane="conv"] h2')).toHaveText("Compare index funds");
  await expect(bar(page)).toHaveCount(0);
  await page.getByRole("button", { name: "Dictate" }).click();
  await expect(bar(page)).toBeVisible();
  await expect(page.getByTestId("dictation")).toHaveAttribute("data-heard", /^remind me/);
  await page.getByRole("button", { name: "Stop and send" }).click();
  await expect(page.getByTestId("dictating")).toHaveCount(0);

  for (const id of [s.plan.id, s.funds.id]) {
    const messages = (await control.get(`/conversations/${id}/messages`)).messages;
    expect(messages.filter((m: { role: string; text: string }) => m.role === "user" && m.text.startsWith("remind me"))).toHaveLength(1);
  }
});

test("dictated into a running turn: the words are held at its end until it takes them in", async ({ page }) => {
  const s = await seedSmall();
  await control.post("/_test/voice", { transcript: TRANSCRIPT, transcribe_s: 3 });
  await open(page, `/#/c/${s.plan.id}`);
  await expect(row(page, "conv", "Monday: dentist")).toBeVisible();
  await control.script(s.plan.id, [
    { outcome: "reply", text: "Booked Thursday.", run_s: 16, activity: [{ say: "Searching first." }, { tool: "WebSearch", detail: "dentists near me" }, { say: "Checking your calendar." }, { tool: "Read", detail: "calendar/week.md" }] },
  ]);
  await keys(page, "i");
  await page.keyboard.type("find me a dentist");
  await keys(page, "Enter", "Escape");
  const live = page.locator("[data-live]");
  await expect(live.locator(".liveitem")).toHaveText(["WebSearchdentists near me"]);

  await page.getByRole("button", { name: "Dictate" }).click();
  await expect(page.getByTestId("dictation")).toHaveAttribute("data-heard", /^remind me to/);
  await page.getByRole("button", { name: "Stop and send" }).click();
  // transcribing: held at the end of the turn, not under the message that started it
  const waiting = live.getByTestId("dictating");
  await expect(waiting).toContainText("Transcribing…");
  await expect(page.locator(".thread > [data-testid=dictating]")).toHaveCount(0);
  await expect(live.locator("> [data-testid=dictating]:last-child")).toHaveCount(1);
  await page.screenshot({ path: "test-results/dictating-live.png" });

  // once Claub has the words they join the turn as any message sent into it does
  await expect(waiting).toHaveCount(0, { timeout: 10000 });
  await expect(live.locator("[data-steer] .bubble")).toHaveText(TRANSCRIPT);
  await expect(row(page, "conv", TRANSCRIPT)).toHaveCount(0);
});
