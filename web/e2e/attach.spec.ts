import { expect, test } from "@playwright/test";
import { open, seedSmall } from "./helpers";

// Attachments: the paperclip (or a paste, or a drop) uploads each file at once and shows it above the box;
// Send names the uploads, and the stored message lists them as links to the files.
test("files picked in the message box are uploaded, sent with the message and open from it", async ({ page }) => {
  const { plan } = await seedSmall();
  await open(page, `/#/c/${plan.id}`);
  await expect(page.locator('[data-pane="conv"] h2')).toHaveText("Plan the week");
  const box = page.locator("#message-box");
  const send = page.getByRole("button", { name: "Send" });
  await expect(send).toHaveCount(0); // nothing to send: the mic stands in its place
  await expect(page.getByRole("button", { name: "Dictate" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Take a photo" })).toHaveCount(0); // a phone's, not a mouse's

  await page.getByTestId("attach-input").setInputFiles([
    { name: "notes.txt", mimeType: "text/plain", buffer: Buffer.from("dentist at 9") },
    { name: "drop.me", mimeType: "text/plain", buffer: Buffer.from("x") },
  ]);
  const picked = page.getByLabel("Files to send");
  await expect(picked.locator(".pickedfile.ready")).toHaveCount(2);
  await picked.getByRole("button", { name: "Remove drop.me" }).click();
  await expect(picked.locator(".pickedfile")).toHaveText([/notes\.txt/]);

  await expect(send).toBeEnabled(); // a file alone is enough to send
  await box.fill("here are my notes");
  await box.press("Enter");
  await expect(picked).toHaveCount(0);
  const mine = page.locator('[data-pane="conv"] .row.msg.user', { hasText: "here are my notes" });
  const link = mine.getByRole("link", { name: "notes.txt" });
  await expect(link).toBeVisible();
  const href = await link.getAttribute("href");
  const file = await page.request.get(href!);
  expect(await file.text()).toBe("dentist at 9");
});

test("a file pasted into the box is attached", async ({ page }) => {
  const { plan } = await seedSmall();
  await open(page, `/#/c/${plan.id}`);
  const box = page.locator("#message-box");
  await box.focus();
  await box.evaluate((el) => {
    const data = new DataTransfer();
    data.items.add(new File(["png bytes"], "shot.png", { type: "image/png" }));
    el.dispatchEvent(new ClipboardEvent("paste", { clipboardData: data, bubbles: true, cancelable: true }));
  });
  await expect(page.getByLabel("Files to send").locator(".pickedfile.ready")).toHaveText([/shot\.png/]);
  await page.getByRole("button", { name: "Send" }).click();
  await expect(page.locator('[data-pane="conv"] .row.msg.user').getByRole("link", { name: "shot.png" })).toBeVisible();
});

// Excel, Word, Notes and Slack copy a picture of the selection beside its text; pasting that is the text
// (Alan, 2026-12-02: such pastes put nothing in the box). A real paste from the system clipboard.
test.describe("a real paste", () => {
  test.use({ permissions: ["clipboard-read", "clipboard-write"] });
  const copy = (page: import("@playwright/test").Page, text: string | null) =>
    page.evaluate(async (text) => {
      const c = document.createElement("canvas");
      c.width = c.height = 4;
      const items: Record<string, Blob> = { "image/png": await new Promise<Blob>((r) => c.toBlob((b) => r(b!), "image/png")) };
      if (text !== null) items["text/plain"] = new Blob([text], { type: "text/plain" });
      await navigator.clipboard.write([new ClipboardItem(items)]);
    }, text);

  test("of text with a picture of it pastes the text", async ({ page }) => {
    const { plan } = await seedSmall();
    await open(page, `/#/c/${plan.id}`);
    const box = page.locator("#message-box");
    await box.click();
    await copy(page, "Q3 totals\t12\t40");
    await page.keyboard.press("ControlOrMeta+v");
    await expect(box).toHaveValue("Q3 totals\t12\t40");
    await expect(page.locator(".pickedfile")).toHaveCount(0);
  });

  test("of only a picture attaches it", async ({ page }) => {
    const { plan } = await seedSmall();
    await open(page, `/#/c/${plan.id}`);
    const box = page.locator("#message-box");
    await box.click();
    await copy(page, null);
    await page.keyboard.press("ControlOrMeta+v");
    await expect(page.getByLabel("Files to send").locator(".pickedfile.ready")).toHaveCount(1);
    await expect(box).toHaveValue("");
  });
});

// Pictures show in the thread (Alan, 2026-12-13): an image attachment, his or the agent's, is a thumbnail;
// a click opens it large over the page, and Esc closes it. One that does not load is its name, as other files are.
test("an image attachment shows as a picture that opens large", async ({ page }) => {
  const { plan } = await seedSmall();
  await open(page, `/#/c/${plan.id}`);
  const png = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFBQIAX8jx0gAAAABJRU5ErkJggg==", "base64");
  await page.getByTestId("attach-input").setInputFiles([
    { name: "dot.png", mimeType: "image/png", buffer: png },
    { name: "broken.png", mimeType: "image/png", buffer: Buffer.from("not a png") },
  ]);
  await expect(page.getByLabel("Files to send").locator(".pickedfile.ready")).toHaveCount(2);
  await page.getByRole("button", { name: "Send" }).click();
  const mine = page.locator('[data-pane="conv"] .row.msg.user').last();
  const thumb = mine.getByRole("button", { name: "dot.png" });
  await expect(thumb.locator("img")).toBeVisible();
  expect(await thumb.locator("img").evaluate((img: HTMLImageElement) => img.naturalWidth)).toBe(1);
  await expect(mine.getByRole("link", { name: "broken.png" })).toBeVisible(); // did not load: a file chip

  await thumb.click();
  const viewer = page.getByRole("dialog", { name: "dot.png" });
  await expect(viewer.locator("img")).toBeVisible();
  await expect(viewer.getByRole("link", { name: "Download" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(viewer).toHaveCount(0);
});
