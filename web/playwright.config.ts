import { createHash } from "node:crypto";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";
import {
    defineConfig,
    devices,
    type PlaywrightTestConfig,
} from "@playwright/test";
import { partIdentity } from "./testing/merge-coverage";
import { coverageRun, serverOrigin, webServer } from "./tests/support/server";

// Exercise the complete register on a fresh install, including append-only migrations.
if (!process.env.PYRACAST_MARKET_RULES_DIR) {
    const dir = mkdtempSync(path.join(tmpdir(), "market-rules-"));
    process.on("exit", () => rmSync(dir, { recursive: true, force: true }));
    const load = (name: string) =>
        JSON.parse(
            readFileSync(
                path.resolve(
                    __dirname,
                    "../src/pyracast/market_rules/migrations",
                    name,
                ),
                "utf8",
            ),
        );
    const decisions = [
        ...load("TR.json").decisions,
        ...load("price_limits.json"),
    ];
    const checksum = createHash("sha256")
        .update(JSON.stringify(decisions))
        .digest("hex");
    writeFileSync(
        path.join(dir, "TR.json"),
        JSON.stringify({ revision: decisions.length, decisions, checksum }),
    );
    process.env.PYRACAST_MARKET_RULES_DIR = dir;
}

// bundle.json is never committed; compile it once in the coordinator process before workers load specs.
if (!process.env.PYRACAST_CONTENT_DIR && !process.env.TEST_WORKER_INDEX) {
    const built = spawnSync("npm", ["run", "--silent", "content:build"], {
        cwd: __dirname,
        stdio: "inherit",
    });
    if (built.status !== 0) {
        throw new Error("Failed to build local content bundle for Playwright");
    }
}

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
