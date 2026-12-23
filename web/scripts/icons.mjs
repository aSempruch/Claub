// Draws the PNG icons from public/icons/icon.svg and maskable.svg (run once, after changing them).
import { chromium } from "@playwright/test";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

const dir = fileURLToPath(new URL("../public/icons/", import.meta.url));
const browser = await chromium.launch();
for (const [name, size, maskable] of [["icon-192.png", 192, false], ["icon-512.png", 512, false], ["maskable-512.png", 512, true], ["apple-touch-icon.png", 180, true]]) {
  const page = await browser.newPage({ viewport: { width: size, height: size } });
  // A maskable icon fills the square (the launcher cuts its own shape, and iOS fills transparent corners with white); maskable.svg keeps the drawing in the safe middle.
  const svg = readFileSync(dir + (maskable ? "maskable.svg" : "icon.svg"), "utf8");
  await page.setContent(`<body style="margin:0;background:transparent"><div style="width:100vw;height:100vh">${svg}</div></body>`);
  await page.screenshot({ path: dir + name, omitBackground: !maskable });
  await page.close();
}
await browser.close();
