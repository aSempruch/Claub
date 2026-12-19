import { expect, test, type Page } from "@playwright/test";
import { keys, open, pastRecent, row, seedSmall } from "./helpers.ts";

const labels = (page: Page) => page.locator(".flash-layer .flash");
const cursor = (page: Page, pane: string) => page.locator(`[data-pane="${pane}"] .row.active`);

/** Every label with the character on screen just after its match, read from the highlight ranges. */
async function labelled(page: Page) {
  return page.evaluate(() => {
    const out: { label: string; match: string; next: string }[] = [];
    const reg = (CSS as unknown as { highlights: Map<string, Set<Range>> }).highlights;
    const ranges = [...(reg.get("flash-current") ?? []), ...(reg.get("flash-match") ?? [])];
    for (const el of document.querySelectorAll<HTMLElement>(".flash-layer .flash")) {
      const left = parseFloat(el.style.left), top = parseFloat(el.style.top);
      const r = ranges.find((x) => {
        const b = [...x.getClientRects()].at(-1)!;
        return Math.abs(b.right - left) < 0.5 && Math.abs(b.top - top) < 0.5;
      });
      if (!r) continue;
      const node = r.endContainer as Text;
      out.push({ label: el.textContent!, match: r.toString(), next: node.data.slice(r.endOffset, r.endOffset + 1) });
    }
    return out;
  });
}

test("s: type a title fragment, then its label; the label is never the next character", async ({ page }) => {
  await seedSmall();
  await open(page);

  await keys(page, "s");
  await expect(page.locator(".status .mode")).toHaveText("JUMP");
  await expect(labels(page)).toHaveCount(0); // nothing labelled before a character is typed

  await page.keyboard.type("in");
  await expect(page.locator(".status .flashprompt")).toHaveText("in");
  const first = await labelled(page);
  expect(first.length).toBeGreaterThan(2); // Main, Shopping, Investing, ...
  for (const l of first) {
    expect(l.match.toLowerCase()).toBe("in");
    if (l.next) expect(l.label.toLowerCase()).not.toBe(l.next.toLowerCase());
  }

  // a character that is a next character extends the search instead of jumping
  await page.keyboard.type("v");
  await expect(page.locator(".status .flashprompt")).toHaveText("inv");
  await expect(labels(page)).toHaveCount(2); // the Investing topic, and the path of its conversation in Recent
  // Backspace shortens the pattern again
  await keys(page, "Backspace");
  await expect(page.locator(".status .flashprompt")).toHaveText("in");
  await expect(labels(page)).toHaveCount(first.length);
  await page.keyboard.type("ves");
  const one = await labelled(page);
  expect(one).toHaveLength(2); // the topic, and the path of its conversation in Recent
  expect(one[0].match).toBe("Inves");
  await page.keyboard.type(one[0].label);
  await expect(page.locator(".status .mode")).toHaveText("NORMAL");
  await expect(cursor(page, "home")).toContainText("Investing");

  // Enter jumps to the first match; Esc cancels and leaves the cursor
  await keys(page, "s");
  await page.keyboard.type("shop");
  await keys(page, "Enter");
  await expect(cursor(page, "home")).toContainText("Shopping");
  await keys(page, "s");
  await page.keyboard.type("resea");
  await keys(page, "Escape");
  await expect(page.locator(".status .mode")).toHaveText("NORMAL");
  await expect(labels(page)).toHaveCount(0);
  await expect(cursor(page, "home")).toContainText("Shopping");

  // a character that matches nothing ends the jump
  await keys(page, "s");
  await page.keyboard.type("zzq");
  await expect(page.locator(".status .mode")).toHaveText("NORMAL");
});

test("s jumps across panes, into a conversation's text, and presses buttons", async ({ page }) => {
  await seedSmall();
  await open(page);
  // to the conversation by flash alone: Main, unfold it, the conversation's row, open it
  await pastRecent(page); // the nearest "main" is then the topic, not a path in Recent
  await keys(page, "s");
  await page.keyboard.type("main");
  await keys(page, "Enter", "l");
  await expect(row(page, "home", "Plan the week")).toBeVisible();
  await keys(page, "s");
  await page.keyboard.type("plan t");
  await keys(page, "Enter", "Enter", "Enter"); // the jump, the open, then into it
  await expect(page.locator(".convhead h2")).toHaveText("Plan the week");
  await expect(page.locator('[data-pane="conv"]')).toHaveClass(/focused/);
  await expect(row(page, "conv", "dentist")).toBeVisible();
  await keys(page, "Control+h");
  await expect(page.locator('[data-pane="home"]')).toHaveClass(/focused/);
  await expect(page.locator(".status .mode")).toHaveText("NORMAL");

  // a word inside the agent's message: the conversation pane gets the keys and shows it (no message is selected)
  await keys(page, "s");
  await page.keyboard.type("dentis");
  await expect(labels(page)).toHaveCount(1);
  await page.keyboard.type(await labels(page).innerText());
  await expect(page.locator('[data-pane="conv"]')).toHaveClass(/focused/);
  await expect(row(page, "conv", "dentist")).toBeInViewport();
  await expect(cursor(page, "conv")).toHaveCount(0);

  // a button's text: the jump presses it
  await keys(page, "s");
  await page.keyboard.type("ask");
  await expect(labels(page)).not.toHaveCount(0);
  await keys(page, "Enter");
  await expect(page.getByRole("dialog", { name: "Ask" })).toBeVisible();
});
