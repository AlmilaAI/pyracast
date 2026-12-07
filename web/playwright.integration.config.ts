import { defineConfig } from "@playwright/test";

const origin = process.env.BROWSER_ORIGIN;
const port = process.env.BROWSER_WEB_PORT;
const outputDir = process.env.BROWSER_OUTPUT_DIR;
if (!origin || !port || !outputDir)
    throw new Error(
        "Run the integration specs through tests/e2e to seed the backend and prepare the browser server and output directory.",
    );

export default defineConfig({
    testDir: "./integration",
    outputDir,
    preserveOutput: "always",
    reporter: [["list"], ["./testing/failure-reporter.ts", { browser: true }]],
    workers: 1,
    forbidOnly: !!process.env.CI,
    // Below the 300 s spec timeout of tests/support/browser.py, so Playwright reports first.
    globalTimeout: 240_000,
    use: {
        baseURL: origin,
        browserName: "chromium",
        trace: "retain-on-failure",
        serviceWorkers: "block",
    },
    webServer: {
        command: `npm start -- --port ${port}`,
        env: { ...process.env, NEXT_TELEMETRY_DISABLED: "1" },
        url: `http://127.0.0.1:${port}`,
        reuseExistingServer: false,
        timeout: 120_000,
    },
});
