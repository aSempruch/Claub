import { expect, test, type Page } from "@playwright/test";
import { control, open, seedSmall } from "./helpers";

// Secret requests (2.18): an agent asks for a password or token. While it waits, a card with a masked field,
// Save and Skip is docked above the message box and the list shows one line for it; afterwards only that
// line, with the label and how it ended.

/** Everything the page keeps: localStorage, sessionStorage and every IndexedDB store, as one string. */
async function kept(page: Page): Promise<string> {
  return page.evaluate(async () => {
    const out: string[] = [JSON.stringify({ ...localStorage }), JSON.stringify({ ...sessionStorage })];
    for (const info of await indexedDB.databases()) {
      if (!info.name) continue;
      const db = await new Promise<IDBDatabase>((ok, fail) => {
        const r = indexedDB.open(info.name!);
        r.onsuccess = () => ok(r.result);
        r.onerror = () => fail(r.error);
      });
      for (const name of [...db.objectStoreNames]) {
        const all = await new Promise<unknown[]>((ok, fail) => {
          const r = db.transaction(name).objectStore(name).getAll();
          r.onsuccess = () => ok(r.result);
          r.onerror = () => fail(r.error);
        });
        out.push(name + JSON.stringify(all));
      }
      db.close();
    }
    return out.join("\n");
  });
}

test("a secret request: typed, saved, and then only its label and Entered", async ({ page }) => {
  const { plan } = await seedSmall();
  await open(page, `/#/c/${plan.id}`);
  await expect(page.locator('[data-pane="conv"] h2')).toHaveText("Plan the week");

  const made = await control.secret(plan.id, "GitHub token", "To push the release tag.");
  const card = page.locator('[data-secret="pending"]');
  await expect(card).toBeVisible();
  await expect(card.locator(".label")).toHaveText("GitHub token");
  await expect(card.locator(".reason")).toHaveText("To push the release tag.");
  await expect(card.locator(".expires")).toHaveText(/expires in (10|9) min/);
  const field = card.getByLabel("GitHub token");
  await expect(field).toHaveAttribute("type", "password");
  await expect(field).toHaveAttribute("autocomplete", "off");
  await expect(field).toHaveAttribute("spellcheck", "false");
  // The message box is empty and nothing else has the keys: the field takes them.
  await expect(field).toBeFocused();
  await expect(card.getByRole("button", { name: "Save" })).toBeDisabled();

  // Keys typed here are the secret, not commands (Space is the leader, j and k move).
  const value = "ghp_ j k Space gg :x";
  await field.pressSequentially(value);
  await expect(page.locator(".whichkey")).toHaveCount(0);
  await card.getByRole("button", { name: "Show" }).click();
  await expect(field).toHaveAttribute("type", "text");
  await expect(field).toHaveValue(value);
  await card.getByRole("button", { name: "Hide" }).click();
  await expect(field).toHaveAttribute("type", "password");
  await field.press("Enter");

  const line = page.locator('[data-secret="provided"]');
  await expect(line).toHaveText(/GitHub token\s*—\s*Entered/);
  await expect(page.locator('[data-secret="pending"]')).toHaveCount(0);
  await expect(page.locator('[data-secret="waiting"]')).toHaveCount(0);
  const got = await control.secretOf(made.secret.id);
  expect(got.secret.state).toBe("provided");
  expect(got.value).toBe(value);
  // Nothing of it stays in the page: not in its storage, not in its DOM.
  expect(await kept(page)).not.toContain("ghp_");
  expect(await page.content()).not.toContain("ghp_");
});

test("Skip declines a secret request", async ({ page }) => {
  const { plan } = await seedSmall();
  await open(page, `/#/c/${plan.id}`);
  const made = await control.secret(plan.id, "sudo password", "To install the printer driver.");
  const card = page.locator('[data-secret="pending"]');
  await expect(card).toBeVisible();
  await card.getByRole("button", { name: "Skip" }).click();
  await expect(page.locator('[data-secret="skipped"]')).toHaveText(/sudo password\s*—\s*Skipped/);
  const got = await control.secretOf(made.secret.id);
  expect(got.secret.state).toBe("skipped");
  expect(got.value).toBeNull();
});

test("a request answered elsewhere or out of time closes on its own", async ({ page }) => {
  const { plan } = await seedSmall();
  await open(page, `/#/c/${plan.id}`);
  // Answered on another device: the message changes and the card follows it.
  const other = await control.secret(plan.id, "Wi-Fi password", "To join the boat's network.");
  await expect(page.locator('[data-secret="pending"]')).toBeVisible();
  await control.post(`/secrets/${other.secret.id}`, { value: "from-the-phone" });
  await expect(page.locator('[data-secret="provided"]')).toHaveText(/Wi-Fi password\s*—\s*Entered/);

  // Nobody answered in time.
  await control.secret(plan.id, "API key", "For the weather tool.", 2);
  const card = page.locator('[data-secret="pending"]');
  await expect(card).toBeVisible();
  await expect(page.locator('[data-secret="expired"]')).toHaveText(/API key\s*—\s*Expired/, { timeout: 6000 });
  await expect(card).toHaveCount(0);
});

test("an answer to a request that closed meanwhile shows how it ended", async ({ page }) => {
  const { plan } = await seedSmall();
  await open(page, `/#/c/${plan.id}`);
  const made = await control.secret(plan.id, "Bank PIN", "To read the statement.");
  const card = page.locator('[data-secret="pending"]');
  await expect(card).toBeVisible();
  // Hold the page's copy back: the server closes it, the card has not heard yet.
  await page.route("**/app/v2/secrets/**", async (route) => {
    await control.post(`/secrets/${made.secret.id}`, { value: null });
    await route.continue();
  });
  await card.getByLabel("Bank PIN").fill("1234");
  await card.getByRole("button", { name: "Save" }).click();
  await expect(page.locator('[data-secret="skipped"]')).toContainText("Skipped");
  expect((await control.secretOf(made.secret.id)).value).toBeNull();
});

test("a waiting request is docked above the message box, in view however far the list is scrolled", async ({ page }) => {
  await page.setViewportSize({ width: 900, height: 620 });
  const { plan } = await seedSmall();
  const long = Array.from({ length: 12 }, (_, i) => `Line ${i + 1} of a long answer.`).join("\n\n");
  for (let i = 0; i < 3; i++) await control.say(plan.id, `question ${i}`, long);
  await open(page, `/#/c/${plan.id}`);
  const first = await control.secret(plan.id, "GitHub token", "To push the release tag.");
  await control.secret(plan.id, "sudo password", "To install the printer driver.");

  const dock = page.locator("[data-secret-dock]");
  const card = dock.locator('[data-secret="pending"]');
  // Not in the scrolling list: below it, right above the message box. The oldest first, with the count.
  await expect(card).toHaveCount(1);
  await expect(card.locator(".label")).toHaveText("GitHub token");
  await expect(card.locator(".count")).toHaveText("1 of 2");
  await expect(page.locator('[data-pane="conv"] [data-scroller] [data-secret="pending"]')).toHaveCount(0);
  const composer = page.locator('[data-pane="conv"] .composer');
  const cardBox = (await card.boundingBox())!, boxBox = (await composer.boundingBox())!;
  expect(cardBox.y + cardBox.height).toBeLessThanOrEqual(boxBox.y + 1);
  expect(boxBox.y - (cardBox.y + cardBox.height)).toBeLessThan(24);

  // In the list, each is one line pointing below.
  const inline = page.locator('[data-pane="conv"] [data-scroller] [data-secret="waiting"]');
  await expect(inline).toHaveCount(2);
  await expect(inline.first()).toHaveText(/GitHub token\s*—\s*waiting · answer below/);

  // Scrolled to the top of the list, the card is still in view, and so is the message box.
  const scroller = page.locator('[data-pane="conv"] [data-scroller]');
  await scroller.evaluate((el) => { el.scrollTop = 0; el.dispatchEvent(new Event("scroll")); });
  expect(await scroller.evaluate((el) => el.scrollTop)).toBe(0);
  await expect(inline.last()).not.toBeInViewport();
  await expect(card).toBeInViewport({ ratio: 1 });
  await expect(composer).toBeInViewport({ ratio: 1 });

  // Its line in the list takes the keys to the card's field.
  await inline.first().scrollIntoViewIfNeeded();
  await card.getByLabel("GitHub token").blur();
  await expect(card.getByLabel("GitHub token")).not.toBeFocused();
  await inline.first().click();
  await expect(card.getByLabel("GitHub token")).toBeFocused();

  // Answered: the next one takes the dock, and the first one's line says how it ended.
  await card.getByLabel("GitHub token").fill("ghp_dock");
  await card.getByRole("button", { name: "Save" }).click();
  await expect(card.locator(".label")).toHaveText("sudo password");
  await expect(card.locator(".count")).toHaveCount(0);
  await expect(page.locator('[data-secret="provided"]')).toHaveText(/GitHub token\s*—\s*Entered/);
  await expect(inline).toHaveCount(1);
  expect((await control.secretOf(first.secret.id)).value).toBe("ghp_dock");

  await card.getByRole("button", { name: "Skip" }).click();
  await expect(dock).toHaveCount(0);
  await expect(inline).toHaveCount(0);
  await expect(page.locator('[data-secret="skipped"]')).toHaveText(/sudo password\s*—\s*Skipped/);
});

test("a request under another server key takes nothing until the key is trusted", async ({ page }) => {
  const { plan } = await seedSmall();
  await open(page, `/#/c/${plan.id}`);
  await control.secret(plan.id, "First", "");
  const card = page.locator('[data-secret="pending"]');
  await card.getByLabel("First").fill("one");
  await card.getByRole("button", { name: "Save" }).click();
  await expect(page.locator('[data-secret="provided"]')).toHaveCount(1);

  const made = await control.secret(plan.id, "Second", "", undefined, true);
  await expect(card.locator(".secretkey")).toContainText(/was [0-9a-f]{4}( [0-9a-f]{4}){3} · now [0-9a-f]{4}/);
  await expect(card.getByLabel("Second")).toBeDisabled();
  await expect(card.getByRole("button", { name: "Save" })).toHaveCount(0);
  await card.getByRole("button", { name: "Trust new key" }).click();
  await card.getByLabel("Second").fill("two");
  await card.getByRole("button", { name: "Save" }).click();
  await expect(page.locator('[data-secret="provided"]')).toHaveCount(2);
  expect((await control.secretOf(made.secret.id)).value).toBe("two");
});
