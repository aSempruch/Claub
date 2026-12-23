import { defineConfig, devices } from "@playwright/test";
import { LARGE_TEXT } from "./e2e/devices.ts";
import { APP_URL } from "./e2e/ports.ts";

// The browser tests run the built app against the real fake process (protocol/v2/fake), both
// started by e2e/global-setup.ts on ports of their own (e2e/ports.ts). The desktop tests run in Chromium;
// e2e/phone.spec.ts runs on an iPhone 13, and on one with large text (e2e/devices.ts), in WebKit (`npx playwright install --with-deps webkit` once).
export default defineConfig({
  testDir: "e2e",
  testMatch: "*.spec.ts",
  globalSetup: "./e2e/global-setup.ts",
  workers: 1,
  fullyParallel: false,
  timeout: 30000,
  reporter: [["list"]],
  use: { baseURL: APP_URL, viewport: { width: 1440, height: 900 }, colorScheme: "dark", serviceWorkers: "allow" },
  projects: [
    { name: "chromium", use: { browserName: "chromium" }, testIgnore: "phone.spec.ts" },
    { name: "iphone", use: { ...devices["iPhone 13"], colorScheme: "dark" }, testMatch: "phone.spec.ts" },
    { name: "iphone-large-text", use: { ...devices["iPhone 13"], ...LARGE_TEXT, colorScheme: "dark" }, testMatch: "phone.spec.ts" },
  ],
});
