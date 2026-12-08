import { defineConfig } from "@playwright/test";
import { APP_URL } from "./e2e/ports.ts";

// `npm run screenshots`: the screens in dark and light, wide and phone (Chromium), and the iPhone (WebKit), from the demo seed.
export default defineConfig({
  testDir: "e2e",
  testMatch: "*.shots.ts",
  globalSetup: "./e2e/global-setup.ts",
  workers: 1,
  timeout: 120000,
  reporter: [["list"]],
  use: { baseURL: APP_URL, serviceWorkers: "block" },
  projects: [
    { name: "chromium", use: { browserName: "chromium" }, testIgnore: "phone.shots.ts" },
    { name: "iphone", use: { browserName: "webkit" }, testMatch: "phone.shots.ts" },
  ],
});
