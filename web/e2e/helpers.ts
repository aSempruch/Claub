import { expect, type Page } from "@playwright/test";
// @ts-expect-error plain JavaScript, shared with the demo
import { Control } from "../scripts/control.mjs";
import { FAKE_URL } from "./ports.ts";

export const control = new Control(FAKE_URL, "dev-token");

/** The fake's own tree (Main, Research, Shopping, Investing with Roth IRA and Taxes) plus two conversations. */
export async function seedSmall() {
  await control.reset();
  const topics: { id: string; title: string }[] = await control.topics();
  const id = (title: string) => topics.find((t) => t.title === title)!.id;
  const plan = await control.chat(id("Main"), "Plan the week", "Monday: dentist. Tuesday: taxes.", { title: "Plan the week" });
  const funds = await control.chat(id("Roth IRA"), "Compare index funds", "VT is the simplest choice.", { title: "Compare index funds" });
  return { id, plan, funds };
}

export async function open(page: Page, path = "/") {
  await page.goto(path);
  await expect(page.locator(".status .conn")).toHaveText("online");
}

/** A row of a pane by its text. On Home, the tree's rows: Recent repeats conversations the tree lists. */
export const row = (page: Page, pane: "home" | "topic" | "conv", text: string) =>
  page.locator(`[data-pane="${pane}"] .row${pane === "home" ? ':not([data-key^="rec:"])' : ""}`, { hasText: text });

/** From the top of Home, j past Recent's rows to the tree's first topic (where the cursor started before Recent). */
export async function pastRecent(page: Page) {
  const active = page.locator('[data-pane="home"] .row.active');
  await expect(active).toHaveCount(1);
  while (((await active.getAttribute("data-key")) ?? "").startsWith("rec:")) await page.keyboard.press("j");
}

/** Keys tapped one after another, as a person would. */
export async function keys(page: Page, ...list: string[]) {
  for (const k of list) await page.keyboard.press(k);
}
