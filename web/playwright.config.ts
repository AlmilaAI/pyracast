import {
    defineConfig,
    devices,
    type PlaywrightTestConfig,
} from "@playwright/test";
import { partIdentity } from "./testing/merge-coverage";
import { coverageRun, serverOrigin, webServer } from "./tests/support/server";

const run = coverageRun();
const coverage = !!run;
const shard = process.env.PLAYWRIGHT_COVERAGE_PART;
const part = coverage && shard ? partIdentity(shard) : undefined;
const reporter: PlaywrightTestConfig["reporter"] = [["list"]];
if (coverage) reporter.push(["./testing/coverage-reporter.ts", { part }]);
if (part) reporter.push(["./testing/failure-reporter.ts", { part }]);
export default defineConfig({
    testDir: "./tests",
    fullyParallel: true,
    forbidOnly: !!process.env.CI,
    retries: process.env.CI ? 2 : 0,
    // A merge queue or main run accepts a pass on the retry: the pull request run already fails such a case.
    failOnFlakyTests:
        !!process.env.CI && !process.env.PLAYWRIGHT_ACCEPT_PASS_ON_RETRY,
    globalTimeout: 28 * 60_000,
    globalTeardown: coverage ? "./testing/server-coverage.ts" : undefined,
    reporter,
    outputDir: coverage ? "coverage/test-results" : "test-results",
    use: {
        baseURL: serverOrigin(coverage),
        trace: "retain-on-failure",
        serviceWorkers: "block",
    },
    projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
    webServer: webServer(run),
});
