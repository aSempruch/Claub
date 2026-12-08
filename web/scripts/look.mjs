// Ad-hoc: one screenshot of the running demo. node scripts/look.mjs <out.png> [width] [height] [scheme] [keys...]
import { chromium } from "@playwright/test";
const [out, w = "1440", h = "900", scheme = "dark", ...keys] = process.argv.slice(2);
const browser = await chromium.launch();
const page = await browser.newPage({ viewport: { width: +w, height: +h }, colorScheme: scheme, deviceScaleFactor: 2 });
page.on("console", (m) => { if (m.type() === "error" || m.type() === "warning") console.log("console:", m.text()); });
page.on("pageerror", (e) => console.log("pageerror:", e.message));
await page.goto(process.env.URL ?? "http://localhost:5199/");
await page.waitForSelector(".row.tree", { timeout: 5000 }).catch(async () => console.log("no rows:", (await page.content()).slice(0, 1500)));
for (const k of keys) {
  if (k.startsWith("wait:")) await page.waitForTimeout(+k.slice(5));
  else if (k.startsWith("type:")) await page.keyboard.type(k.slice(5));
  else await page.keyboard.press(k);
  await page.waitForTimeout(60);
}
await page.waitForTimeout(400);
await page.screenshot({ path: out });
await browser.close();
