import { expect, test, type Page } from "@playwright/test";
import { control, keys, open, pastRecent, row, seedSmall } from "./helpers.ts";
import { FAKE_URL } from "./ports.ts";

const home = (page: Page) => page.locator('[data-pane="home"]');
const cursor = (page: Page, pane: string) => page.locator(`[data-pane="${pane}"] .row.active`);
const topicByTitle = async (title: string) => (await control.topics()).find((t: { title: string }) => t.title === title);
const conversation = (id: string) => control.get(`/conversations/${id}`);
const log = async () => ((await (await fetch(`${FAKE_URL}/_test/log`)).text()) as string).split("\n").filter(Boolean).map((l) => JSON.parse(l));

/** Space, then the keys of a leader sequence. */
const leader = (page: Page, ...rest: string[]) => keys(page, "Space", ...rest);

/** Answers a prompt: what is typed replaces the value it opened with. */
async function answer(page: Page, text: string) {
  await expect(page.getByRole("dialog")).toBeVisible();
  await page.keyboard.type(text);
  await keys(page, "Enter");
  await expect(page.getByRole("dialog")).toHaveCount(0);
}

test("topic operations by keyboard: create, rename, colour, notify, lock, move, settings, log, close and reopen, reorder", async ({ page }) => {
  const s = await seedSmall();
  await open(page);
  await expect(cursor(page, "home")).toContainText("Compare index funds"); // Recent first, newest on top
  await pastRecent(page);
  await expect(cursor(page, "home")).toContainText("Main");

  await leader(page, "t", "n");
  await expect(page.getByRole("dialog", { name: "New topic in Main" })).toBeVisible();
  await answer(page, "Errands");
  await expect(cursor(page, "home")).toContainText("Errands");
  expect((await topicByTitle("Errands")).parent_id).toBe(s.id("Main"));

  await leader(page, "t", "r");
  await answer(page, "Chores");
  await expect(cursor(page, "home")).toContainText("Chores");
  const chores = await topicByTitle("Chores");

  await leader(page, "t", "p");
  await expect(page.getByRole("dialog", { name: "Colour of “Chores”" })).toBeVisible();
  await page.keyboard.type("teal");
  await keys(page, "Enter");
  await expect.poll(async () => (await topicByTitle("Chores")).settings.color).toBe("teal");

  await leader(page, "t", "v");
  await expect(page.locator(".pick.on")).toContainText("Everything"); // the inherited value is marked
  await page.keyboard.type("nothing");
  await keys(page, "Enter");
  await expect.poll(async () => (await topicByTitle("Chores")).settings.notify).toBe("none");

  await leader(page, "t", "l");
  await expect(cursor(page, "home").locator(".glyph")).toHaveCount(1);
  expect((await topicByTitle("Chores")).locked).toBe(true);

  await leader(page, "t", "m");
  const move = page.getByRole("dialog", { name: "Move “Chores” under" });
  await expect(move.locator(".pick", { hasText: "Main" }).first()).toContainText("its parent now");
  await page.keyboard.type("shopping");
  await keys(page, "Enter");
  await expect.poll(async () => (await topicByTitle("Chores")).parent_id).toBe(s.id("Shopping"));
  await expect(cursor(page, "home")).toContainText("Chores");
  await expect(cursor(page, "home").locator(".guide")).toHaveCount(1);

  // the settings panel: each value and where it comes from
  await leader(page, "t", "s");
  const panel = page.getByRole("dialog", { name: "Topic settings" });
  await expect(panel.locator(".dialoghead .path")).toHaveText("Shopping › Chores");
  await expect(panel.locator('[data-setting="color"] .from')).toHaveText("set here");
  await expect(panel.locator('[data-setting="notify"] button[aria-pressed="true"]')).toHaveText("Nothing");
  await expect(panel.locator('[data-setting="ceiling"] .from')).toHaveText("the default");
  await keys(page, "Escape");
  await expect(panel).toHaveCount(0);

  await leader(page, "t", "h");
  const history = page.getByRole("dialog", { name: "Topic log" });
  await expect(history.locator(".logentry").first()).toContainText("moved");
  await expect(history).toContainText("renamed");
  await expect(history).toContainText("Colour");
  await expect(history.locator(".logentry", { hasText: "created" })).toContainText("Errands");
  await keys(page, "Escape");

  // close: it leaves the tree; Space t c shows closed topics; reopen it from its own pane
  await leader(page, "t", "x");
  await expect(page.locator(".toast")).toContainText("Closed");
  await expect(row(page, "home", "Chores")).toHaveCount(0);
  expect((await topicByTitle("Chores")).state).toBe("closed");
  await leader(page, "t", "c");
  await expect(home(page).locator(".row.tree.topic.closed", { hasText: "Chores" })).toBeVisible();
  await leader(page, "f", "f");
  await page.keyboard.type("chores");
  await keys(page, "Enter");
  await expect(cursor(page, "home")).toContainText("Chores"); // found in the tree, where Space t acts on it
  await leader(page, "t", "x");
  await expect.poll(async () => (await topicByTitle("Chores")).state).toBe("open");
  await leader(page, "t", "c");

  // reorder among siblings: Research up, before Main
  await keys(page, "Control+h", "g", "g");
  await pastRecent(page);
  await keys(page, "]", "t");
  await expect(cursor(page, "home")).toContainText("Research");
  await leader(page, "t", "k");
  await expect(home(page).locator(".row.tree.topic > .title").first()).toHaveText("Research");
  await leader(page, "t", "j");
  await expect(home(page).locator(".row.tree.topic > .title").nth(1)).toHaveText("Research");
  expect(chores.id).toBeTruthy();
});

test("topic operations with the mouse: the row menu, the settings panel's own buttons", async ({ page }) => {
  const s = await seedSmall();
  await open(page);
  const menu = async (title: string, item: string) => {
    await home(page).locator(".row.tree.topic", { hasText: title }).first().click({ button: "right" });
    await page.getByRole("menuitem", { name: item, exact: true }).click();
  };

  await menu("Main", "New child topic");
  await page.getByRole("dialog").locator("input").fill("Garden");
  await page.getByRole("button", { name: "Create" }).click();
  await expect(row(page, "home", "Garden")).toBeVisible();

  await menu("Garden", "Rename");
  await page.getByRole("dialog").locator("input").fill("Allotment");
  await page.getByRole("button", { name: "Rename", exact: true }).click();
  await expect(row(page, "home", "Allotment")).toBeVisible();

  await menu("Allotment", "Colour");
  await page.locator(".pick", { hasText: "pink" }).click();
  await expect.poll(async () => (await topicByTitle("Allotment")).settings.color).toBe("pink");

  await menu("Allotment", "Notify");
  await page.locator(".pick", { hasText: "Only what needs you" }).click();
  await expect.poll(async () => (await topicByTitle("Allotment")).settings.notify).toBe("needs_you");

  // the settings panel, from the topic details' own button
  await menu("Allotment", "Details");
  await page.locator('[data-pane="topic"]').getByRole("button", { name: "Topic settings (Space t s)" }).click();
  const panel = page.getByRole("dialog", { name: "Topic settings" });
  await panel.getByRole("button", { name: "blue" }).click();
  await expect.poll(async () => (await topicByTitle("Allotment")).settings.color).toBe("blue");
  await panel.getByRole("button", { name: "Clear Colour" }).click();
  await expect.poll(async () => (await topicByTitle("Allotment")).settings.color).toBeUndefined();
  await expect(panel.locator('[data-setting="color"] .from')).toHaveText("from Main"); // inherited again, from its parent
  await panel.locator('[data-setting="model"] input').fill("haiku");
  await panel.locator('[data-setting="model"] input').press("Enter");
  await expect.poll(async () => (await topicByTitle("Allotment")).settings.model).toBe("haiku");
  // connections: a checkbox per server the parent has, unfolding to its tools; each writes the topic's own grants
  const grants = panel.locator('[data-setting="grants"]');
  const notion = grants.locator('[data-connection="notion"]');
  const notionGrant = async () => ((await topicByTitle("Allotment")).settings.grants as Record<string, string[]> | undefined)?.notion;
  const was = await notion.isChecked();
  await notion.click();
  await expect(notion).toBeChecked({ checked: !was });
  // unchecked is [] (none of it), never a dropped key: a server of the user's own config is allowed unless named
  await expect.poll(notionGrant).toEqual(was ? [] : ["*"]);
  await expect(notion).toHaveJSProperty("indeterminate", false);
  await expect(grants.locator("[data-connection]")).toHaveCount(3);
  if (was) await notion.click();
  await expect.poll(notionGrant).toEqual(["*"]);
  await grants.getByRole("button", { name: "Show notion tools" }).click();
  await expect(grants.locator("[data-tool]")).toHaveCount(3);
  const search = grants.locator('[data-tool="search"]');
  await search.click();
  await expect.poll(notionGrant).toEqual(["fetch", "update_page"]);
  await expect(search).not.toBeChecked();
  await expect(notion).toHaveJSProperty("indeterminate", true);
  await search.press("Enter");
  await expect.poll(notionGrant).toEqual(["*"]);
  await expect(notion).toHaveJSProperty("indeterminate", false);
  await expect(notion).toBeChecked();
  await grants.getByRole("button", { name: "Show brokerage tools" }).click();
  await expect(grants).toContainText("tools appear after first use");
  await panel.getByRole("button", { name: "Clear Connections" }).click();
  await expect.poll(async () => (await topicByTitle("Allotment")).settings.grants).toBeUndefined();
  await panel.getByRole("button", { name: "Lock", exact: true }).click();
  await expect.poll(async () => (await topicByTitle("Allotment")).locked).toBe(true);

  await menu("Allotment", "Move");
  await page.locator(".pick", { hasText: "Research" }).first().click();
  await expect.poll(async () => (await topicByTitle("Allotment")).parent_id).toBe(s.id("Research"));

  await menu("Allotment", "Log");
  await expect(page.getByRole("dialog", { name: "Topic log" }).locator(".logentry").first()).toContainText("moved");
  await page.getByRole("button", { name: "Close", exact: true }).click();

  await menu("Allotment", "Close");
  await expect(row(page, "home", "Allotment")).toHaveCount(0);
  await home(page).locator(".row.action", { hasText: "Show closed" }).click();
  await menu("Allotment", "Reopen");
  await expect.poll(async () => (await topicByTitle("Allotment")).state).toBe("open");
});

test("a draft conversation starts on the model it names, typed or by the Model command (2.21)", async ({ page }) => {
  await seedSmall();
  await open(page);
  const start = async (text: string, pick: () => Promise<void>) => {
    await row(page, "home", "Research").getByRole("button", { name: "New conversation in Research" }).click();
    await expect(page.getByRole("textbox", { name: "Model", exact: true })).toHaveValue("");
    await pick();
    const request = page.waitForRequest((r) => r.method() === "POST" && r.url().endsWith("/app/v2/conversations"));
    await page.locator("#message-box").fill(text);
    await page.locator("#message-box").press("Enter");
    const sent = await request;
    const made = (await (await sent.response())!.json()).conversation;
    await expect(page.locator(".convhead h2")).not.toHaveText("New conversation");
    await expect(page.locator('[data-pane="home"] [data-key^="rec:"]', { hasText: text })).toBeVisible();
    expect((await conversation(made.id)).model_override).toBe(sent.postDataJSON().model_override ?? null);
    return sent.postDataJSON();
  };
  const field = page.getByRole("textbox", { name: "Model", exact: true });
  expect((await start("Plan it first", () => field.fill("opus"))).model_override).toBe("opus");
  expect((await start("Then do it", async () => {
    await page.locator("#message-box").press("Escape");
    await leader(page, "c", "o");
    await answer(page, "sonnet");
    await expect(field).toHaveValue("sonnet");
  })).model_override).toBe("sonnet");
  expect("model_override" in (await start("And the rest", async () => {}))).toBe(false);
});

test("conversation operations by keyboard: rename, model, start over, trash and restore, move, make a topic", async ({ page }) => {
  const s = await seedSmall();
  await open(page, `/#/c/${s.plan.id}`);
  await expect(row(page, "conv", "Monday: dentist")).toBeVisible();

  await leader(page, "c", "r");
  await answer(page, "Week plan");
  await expect(page.locator(".convhead h2")).toHaveText("Week plan");

  await leader(page, "c", "o");
  await answer(page, "opus");
  await expect.poll(async () => (await conversation(s.plan.id)).model_override).toBe("opus");
  await leader(page, "c", "o");
  await answer(page, "-");
  await expect.poll(async () => (await conversation(s.plan.id)).model_override).toBeNull();

  // the voice model: the model pills (2.36), and Other model… for a name
  await leader(page, "c", "v");
  const voice = page.getByRole("dialog", { name: "Voice model and effort" });
  await voice.locator(".model-choices").getByRole("button", { name: "Sonnet 5" }).click();
  await expect.poll(async () => (await conversation(s.plan.id)).voice_model_override).toBe("sonnet");
  expect((await conversation(s.plan.id)).model_override).toBeNull();
  await voice.getByRole("button", { name: "Other model…" }).click();
  await answer(page, "-");
  await expect.poll(async () => (await conversation(s.plan.id)).voice_model_override).toBeNull();

  await leader(page, "c", "c");
  await expect(page.locator(".toast")).toContainText("Started over");
  expect((await log()).some((e) => e.method === "POST" && e.path === `/app/v2/conversations/${s.plan.id}/clear`)).toBe(true);

  await leader(page, "c", "x");
  await expect(page.locator(".toast")).toHaveText("Moved to trash.");
  await expect(page.locator(".convhead .chip")).toHaveText("trash");
  await expect(page.locator("#message-box")).toBeVisible(); // a message restores it
  await leader(page, "c", "x");
  await expect(page.locator(".toast")).toHaveText("Restored.");
  await expect(page.locator(".convhead .chip")).toHaveCount(0);
  expect((await conversation(s.plan.id)).trashed_at).toBeNull();

  await leader(page, "c", "m");
  await page.keyboard.type("shopping");
  await keys(page, "Enter");
  await expect(page.locator(".convhead .path")).toHaveText("Shopping");
  expect((await conversation(s.plan.id)).topic_id).toBe(s.id("Shopping"));

  await leader(page, "c", "p");
  await expect(page.getByRole("dialog", { name: "Make a topic of this conversation" }).locator("input")).toHaveValue("Week plan");
  await keys(page, "Enter");
  await expect(page.locator(".convhead .path")).toHaveText("Shopping › Week plan");
  const made = await topicByTitle("Week plan");
  expect(made.parent_id).toBe(s.id("Shopping"));
  expect((await conversation(s.plan.id)).topic_id).toBe(made.id);
});

test("conversation operations with the mouse: the conversation menu, the trash and the closed composer", async ({ page }) => {
  const s = await seedSmall();
  await open(page, `/#/c/${s.funds.id}`);
  const menu = async (item: string) => {
    await page.getByRole("button", { name: "Conversation menu" }).click();
    await page.getByRole("menuitem", { name: item, exact: true }).click();
  };
  await menu("Model and effort");
  await page.getByRole("dialog", { name: "Model and effort" }).getByRole("button", { name: "Other model…" }).click();
  await page.getByRole("dialog").locator("input").fill("sonnet");
  await page.getByRole("button", { name: "Set", exact: true }).click();
  await expect.poll(async () => (await conversation(s.funds.id)).model_override).toBe("sonnet");

  await menu("Compact context");
  await expect(page.locator(".compaction")).toContainText("Compacted");

  await menu("Start over");
  await expect(page.locator(".toast")).toContainText("Started over");

  await menu("Move to trash");
  await expect.poll(async () => (await conversation(s.funds.id)).trashed_at).not.toBeNull();
  await menu("Restore");
  await expect.poll(async () => (await conversation(s.funds.id)).trashed_at).toBeNull();
  await control.post(`/topics/${s.id("Roth IRA")}/close`);
  await expect(page.locator(".composer.closed")).toContainText("Its topic is closed.");
  await page.locator(".composer.closed").getByRole("button", { name: "Reopen the topic" }).click();
  await expect.poll(async () => (await conversation(s.funds.id)).closed).toBe(false);

  await menu("Move to topic");
  await page.locator(".pick", { hasText: "Taxes" }).click();
  await expect(page.locator(".convhead .path")).toHaveText("Investing › 🧾Taxes");

  await menu("Make a topic of this");
  await page.getByRole("dialog").locator("input").fill("Fund choice");
  await page.getByRole("button", { name: "Make topic" }).click();
  await expect(page.locator(".convhead .path")).toHaveText("Investing › 🧾Taxes › Fund choice");
  await expect(row(page, "home", "Fund choice")).toBeVisible();
});

// ------------------------------------------------------------ TOPIC.md

const API = `${FAKE_URL}/app/v2`;
const auth = { Authorization: "Bearer dev-token" };
async function readMd(topicId: string) {
  const r = await fetch(`${API}/topics/${topicId}/instructions`, { headers: auth });
  return { text: await r.text(), etag: r.headers.get("etag") };
}
async function writeMd(topicId: string, text: string) {
  const now = await readMd(topicId);
  const r = await fetch(`${API}/topics/${topicId}/instructions`, { method: "PUT", headers: { ...auth, "If-Match": now.etag!, "Content-Type": "text/markdown" }, body: text });
  expect(r.status).toBe(200);
}

test("TOPIC.md by keyboard: size against the cap, save with If-Match, and a change underneath shows both", async ({ page }) => {
  const s = await seedSmall();
  await writeMd(s.id("Main"), "Be brief.\n");
  await open(page);
  await expect(cursor(page, "home")).toContainText("Compare index funds"); // Recent first, newest on top
  await pastRecent(page);
  await expect(cursor(page, "home")).toContainText("Main");
  await leader(page, "t", "i");
  const editor = page.getByRole("dialog", { name: "Topic instructions" });
  const box = editor.locator("textarea");
  await expect(box).toHaveValue("Be brief.\n");
  await expect(box).toBeFocused();
  await expect(editor.locator(".size")).toHaveText("10 B of 4.0 KB");

  await page.keyboard.press("Control+End");
  await page.keyboard.type("Answer in English.\n");
  await keys(page, "Control+s");
  await expect(page.locator(".toast")).toHaveText("Instructions saved.");
  expect((await readMd(s.id("Main"))).text).toBe("Be brief.\nAnswer in English.\n");

  // someone else saves meanwhile: Save is refused (412) and both versions are shown
  await page.keyboard.type("Use metric units.\n");
  await writeMd(s.id("Main"), "Be brief.\nAnswer in Polish.\n");
  await keys(page, "Control+s");
  await expect(editor.locator(".conflict")).toContainText("Someone changed the instructions");
  await expect(editor.locator('[data-side="theirs"]')).toHaveText("Be brief.\nAnswer in Polish.\n");
  await expect(editor.locator('[data-side="mine"]')).toHaveText("Be brief.\nAnswer in English.\nUse metric units.\n");
  // Esc does not drop the choice silently
  await keys(page, "Escape");
  await expect(editor.locator(".dialogfoot")).toContainText("Esc again discards");
  await expect(editor.getByRole("button", { name: "Keep mine" })).toBeFocused();
  await keys(page, "Enter");
  await expect(page.locator(".toast")).toHaveText("Instructions saved.");
  expect((await readMd(s.id("Main"))).text).toBe("Be brief.\nAnswer in English.\nUse metric units.\n");
  await keys(page, "Escape");
  await expect(editor).toHaveCount(0);
});

test("TOPIC.md with the mouse: over the cap it cannot be saved; the server's 413 is shown; Use theirs", async ({ page }) => {
  const s = await seedSmall();
  await open(page);
  await home(page).locator(".row.tree.topic", { hasText: "Research" }).click({ button: "right" });
  await page.getByRole("menuitem", { name: "Instructions" }).click();
  const editor = page.getByRole("dialog", { name: "Topic instructions" });
  const box = editor.locator("textarea");
  await expect(box).toHaveValue("");
  await box.fill("x".repeat(5000));
  await expect(editor.locator(".size")).toHaveText("4.9 KB of 4.0 KB");
  await expect(editor.locator(".size")).toHaveClass(/over/);
  await expect(editor.getByRole("button", { name: "Save" })).toBeDisabled();

  // a size this client allows but the server refuses: its words are shown, nothing is lost
  await page.route("**/topics/*/instructions", (route) => route.request().method() === "PUT"
    ? route.fulfill({ status: 413, contentType: "application/json", body: JSON.stringify({ error: "too_large", message: "TOPIC.md is at most 4096 bytes" }) })
    : route.continue());
  await box.fill("Notes on research.\n");
  await editor.getByRole("button", { name: "Save" }).click();
  await expect(editor.getByRole("alert")).toHaveText("Too large: TOPIC.md is at most 4096 bytes");
  await expect(box).toHaveValue("Notes on research.\n");
  await page.unroute("**/topics/*/instructions");

  await writeMd(s.id("Research"), "Cite sources.\n");
  await editor.getByRole("button", { name: "Save" }).click();
  await editor.getByRole("button", { name: "Use theirs" }).click();
  await expect(box).toHaveValue("Cite sources.\n");
  await editor.getByRole("button", { name: "Close" }).click();
  await expect(editor).toHaveCount(0);
});

test("Older (N) and Trash (N) show only when the topic has some, with their counts; one is restored from the trash", async ({ page }) => {
  const s = await seedSmall();
  await control.chat(s.id("Main"), "Pack for the trip", "Passport, charger.", { title: "Pack for the trip" });
  await open(page, `/#/t/${s.id("Main")}`);
  await leader(page, "t", "d"); // the address put the tree's cursor on Main; its details hold the older ones and the trash
  const topicPane = page.locator('[data-pane="topic"]');
  await expect(row(page, "topic", "Plan the week")).toBeVisible();
  await expect(topicPane.locator(".row", { hasText: "Older" })).toHaveCount(0);
  await expect(topicPane.locator(".row", { hasText: "Trash" })).toHaveCount(0);
  await control.post(`/conversations/${s.plan.id}/trash`);
  await expect(row(page, "topic", "Trash (1)")).toBeVisible();
  await expect(topicPane.locator(".row", { hasText: "Older" })).toHaveCount(0);
  await control.post("/_test/clock", { advance_s: 25 * 3600 });
  await expect(row(page, "topic", "Older (1)")).toBeVisible();
  await expect(row(page, "topic", "Pack for the trip")).toHaveCount(0);
  await row(page, "topic", "Older (1)").click();
  await expect(row(page, "topic", "Pack for the trip")).toBeVisible();
  await expect(row(page, "topic", "Plan the week")).toHaveCount(0);
  await expect(topicPane.locator(".row", { hasText: "Older" })).toHaveCount(0);
  await row(page, "topic", "Trash (1)").click();
  await expect(row(page, "topic", "Plan the week")).toBeVisible();
  await expect(row(page, "topic", "Plan the week").locator(".chip")).toHaveText("trash");
  await row(page, "topic", "Plan the week").click({ button: "right" });
  await page.getByRole("menuitem", { name: "Restore" }).click();
  await expect(row(page, "topic", "Plan the week").locator(".chip")).toHaveCount(0);
  await expect(topicPane.locator(".row", { hasText: "Trash" })).toHaveCount(0);
});

test("a busy topic lists only its last four hours in the tree; Show older adds five at a time, then the older ones", async ({ page }) => {
  const s = await seedSmall();
  const main = s.id("Main");
  for (const n of [1, 2, 3, 4, 5, 6, 7]) await control.chat(main, `Earlier ${n}`, "ok", { title: `Earlier ${n}` });
  await control.post("/_test/clock", { advance_s: 5 * 3600 });
  for (const n of [1, 2, 3]) await control.chat(main, `Recent ${n}`, "ok", { title: `Recent ${n}` });
  await open(page);
  const home = page.locator('[data-pane="home"]');
  await home.locator(".row.tree.topic", { hasText: "Main" }).locator("button.arrow").click();
  await expect(row(page, "home", "Recent 3")).toBeVisible();
  const earlier = home.locator(".row.tree.conv", { hasText: /Earlier \d/ });
  await expect(earlier).toHaveCount(0);
  // the seed's own Main conversations are older than four hours too: they are left out with the seven
  const more = home.locator(".row.tree.conv.older .title");
  await expect(more).toHaveText(/^Show older \(\d+\)$/);
  const left = Number(/\((\d+)\)/.exec((await more.innerText()))![1]);
  expect(left).toBeGreaterThanOrEqual(7);
  await more.click();
  await expect(earlier).toHaveCount(5);
  await expect(more).toHaveText(`Show older (${left - 5})`);
  await more.click();
  await expect(earlier).toHaveCount(7);
  // a new conversation from the plus beside the title lands in the tree at once
  await home.locator(".row.tree.topic", { hasText: "Main" }).getByRole("button", { name: "New conversation in Main" }).click();
  await page.locator("#message-box").fill("Fresh one");
  await page.locator("#message-box").press("Enter");
  await expect(page.locator(".convhead h2")).not.toHaveText("New conversation");
  await expect(home.locator(".row.tree.conv", { hasText: "Fresh one" })).toBeVisible();
});

test("model pickers show the pinned models, the rest behind More, and Settings chooses which are pinned (2.24)", async ({ page }) => {
  await seedSmall();
  await open(page);
  await row(page, "home", "Research").getByRole("button", { name: "New conversation in Research" }).click();
  const choices = page.locator(".draft-models .model-choices");
  await expect(choices.getByRole("button")).toHaveText(["Opus 5.5", "Sonnet 5", "Gemini 4 Neon", "More (6)"]);
  // with nothing picked, what the draft will run on (the topic's model and effort) shows chosen
  await expect(choices.getByRole("button", { pressed: true })).toHaveText(["Opus 5.5"]);
  const efforts = page.locator('[aria-label="Effort"] .effort-choices');
  await expect(efforts.getByRole("button", { pressed: true })).toHaveCount(1);
  await choices.getByRole("button", { name: "Opus 5.5" }).click();
  await expect(choices.getByRole("button", { pressed: true })).toHaveText(["Opus 5.5"]);
  await choices.getByRole("button", { name: "More (6)" }).click();
  await expect(choices.getByRole("button", { name: "Haiku 4.5" })).toBeVisible();
  // expanded, every model scrolls in a bounded box rather than running off the screen
  await expect(choices).toHaveCSS("overflow-y", "auto");
  await choices.getByRole("button", { name: "Haiku 4.5" }).click();
  await choices.getByRole("button", { name: "Fewer" }).click();
  // the current choice stays in view though not pinned
  await expect(choices.getByRole("button")).toHaveText(["Opus 5.5", "Sonnet 5", "Gemini 4 Neon", "Haiku 4.5", "More (5)"]);
  await expect(choices.getByRole("button", { pressed: true })).toHaveText(["Haiku 4.5"]);

  await page.locator("#message-box").press("Escape");
  await keys(page, "Space", "u", "s");
  const pinned = page.getByRole("dialog", { name: "Settings" }).locator(".pinned-models");
  // like every picker: the pinned ones, the rest behind More, expanded in a bounded box that scrolls
  await expect(pinned.getByRole("button")).toHaveText(["Opus 5.5", "Sonnet 5", "Gemini 4 Neon", "More models (6)", "Reorder", "Default"]);
  await pinned.getByRole("button", { name: "More models (6)" }).click();
  await expect(pinned.locator(".model-choices")).toHaveCSS("overflow-y", "auto");
  await pinned.getByRole("button", { name: "Sonnet 5" }).click();
  await expect.poll(async () => (await control.get("/settings")).pinned_models).toEqual(["opus", "gemini-4-neon"]);
  await pinned.getByRole("button", { name: "Gemini 4 Carbon" }).click();
  await expect.poll(async () => (await control.get("/settings")).pinned_models).toEqual(["opus", "gemini-4-neon", "gemini-4-carbon"]);
  await expect(pinned.getByRole("button", { pressed: true })).toHaveText(["Opus 5.5", "Gemini 4 Neon", "Gemini 4 Carbon"]);
  await pinned.getByRole("button", { name: "Default" }).click();
  await expect.poll(async () => (await control.get("/settings")).pinned_models).toEqual(["opus", "sonnet", "gemini-4-neon"]);
});

test("Settings puts the pinned models in order, and the pickers follow it", async ({ page }) => {
  await seedSmall();
  await open(page);
  await keys(page, "Space", "u", "s");
  const settings = page.getByRole("dialog", { name: "Settings" });
  await settings.getByRole("button", { name: "Reorder" }).click();
  const rows = settings.locator(".pinned-order");
  await expect(rows).toHaveText([/^Opus 5\.5/, /^Sonnet 5/, /^Gemini 4 Neon/]);
  await expect(rows.first().getByTitle("Move up")).toBeDisabled();
  await expect(rows.last().getByTitle("Move down")).toBeDisabled();
  // two quick moves add up
  const up = settings.locator('.pinned-order[data-model="gemini-4-neon"]').getByTitle("Move up");
  await up.click();
  await up.click();
  await expect(rows).toHaveText([/^Gemini 4 Neon/, /^Opus 5\.5/, /^Sonnet 5/]);
  await expect.poll(async () => (await control.get("/settings")).pinned_models).toEqual(["gemini-4-neon", "opus", "sonnet"]);
  await settings.getByRole("button", { name: "Done" }).click();
  await expect(settings.locator(".pinned-models").getByRole("button", { pressed: true })).toHaveText(["Gemini 4 Neon", "Opus 5.5", "Sonnet 5"]);
  await page.keyboard.press("Escape");
  await row(page, "home", "Research").getByRole("button", { name: "New conversation in Research" }).click();
  await expect(page.locator(".draft-models .model-choices").getByRole("button")).toHaveText(["Gemini 4 Neon", "Opus 5.5", "Sonnet 5", "More (6)"]);
  await control.patch("/settings", { pinned_models: null });
});

// Enter on a conversation shows it beside the list and leaves the cursor there; Enter on it again goes in (Alan, 2026-12-19).
test("Enter on a conversation row opens it beside the list; Enter again goes into it", async ({ page }) => {
  await seedSmall();
  await open(page);
  const conv = page.locator('[data-pane="conv"]');
  await expect(cursor(page, "home")).toContainText("Compare index funds");
  await keys(page, "Enter");
  await expect(conv.locator(".row.msg", { hasText: "VT is the simplest choice." })).toBeVisible();
  await expect(conv).not.toHaveClass(/focused/);
  await expect(cursor(page, "home")).toContainText("Compare index funds");

  await keys(page, "j");
  await expect(cursor(page, "home")).not.toContainText("Compare index funds"); // j still moves in the list
  await expect(conv).not.toHaveClass(/focused/);
  await keys(page, "k");
  await expect(cursor(page, "home")).toContainText("Compare index funds");

  await keys(page, "Enter");
  await expect(conv).toHaveClass(/focused/);
});
