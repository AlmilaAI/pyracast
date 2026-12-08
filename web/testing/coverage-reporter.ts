import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import type {
    FullConfig,
    FullResult,
    Reporter,
    Suite,
    TestCase,
} from "@playwright/test/reporter";
import { measuredSources, uncountedScripts } from "./coverage-maps";
import { partFile } from "./coverage-shard";
import {
    browserCoverage,
    browserEntry,
    serverCoverage,
} from "./coverage-options";
import {
    baselineRecords,
    finalizeCoverage,
    partRecords,
    requireActiveSides,
    scriptRecords,
    type CoveragePartIdentity,
    type TestResultRecord,
} from "./merge-coverage";

function browserScriptErrors(): string[] {
    const build = {
        description: "that is not this build's output",
        urls: new Set<string>(),
    };
    const repository = {
        description: "that is not the repository's console script",
        urls: new Set<string>(),
    };
    for (const script of uncountedScripts()) {
        const group = browserEntry(script.url) ? build : repository;
        const kind =
            script.observed === null
                ? "whose text the browser did not give"
                : group.description;
        console.log(
            `Browser script ${kind}, not counted: ${JSON.stringify(script)}`,
        );
        if (script.observed !== null && script.executed)
            group.urls.add(script.url);
    }
    return [build, repository]
        .filter(({ urls }) => urls.size)
        .map(
            ({ description, urls }) =>
                `Code ${description} ran in the browser: ${[...urls].join(", ")}`,
        );
}

export type PartTestResults =
    | { recorded: true; results: TestResultRecord[] }
    | { recorded: false; test: string };

// A failed run still reports its part; a run that timed out or was interrupted did not finish it.
export function writesPartEvidence(status: FullResult["status"]): boolean {
    return status === "passed" || status === "failed";
}

// outcome() reads a test with no result, an interrupted attempt and a test that never ran as skipped.
function finished(test: TestCase): boolean {
    const statuses = test.results.map(({ status }) => status);
    return (
        statuses.length > 0 &&
        !statuses.includes("interrupted") &&
        (test.outcome() !== "skipped" || test.expectedStatus === "skipped")
    );
}

export function partTestResults(tests: TestCase[]): PartTestResults {
    const results: TestResultRecord[] = [];
    for (const test of tests) {
        if (!finished(test)) return { recorded: false, test: test.id };
        results.push({ id: test.id, outcome: test.outcome() });
    }
    return { recorded: true, results };
}

export default class CoverageReporter implements Reporter {
    private tests: TestCase[] = [];

    constructor(
        private readonly options: { part?: CoveragePartIdentity } = {},
    ) {}

    onBegin(_config: FullConfig, suite: Suite): void {
        this.tests = suite.allTests();
    }

    async onEnd(result?: FullResult): Promise<void> {
        const status = result?.status ?? "passed";
        const part = this.options.part;
        if (part ? !writesPartEvidence(status) : status !== "passed") return;
        const errors = browserScriptErrors();
        if (errors.length) throw new Error(errors.join("; "));
        const browser = await scriptRecords(browserCoverage());
        const server = await scriptRecords(serverCoverage());
        if (part) {
            requireActiveSides({ browser, server });
            const baseline = await baselineRecords(measuredSources());
            const tests = partTestResults(this.tests);
            if (!tests.recorded)
                throw new Error(`Web test did not finish: ${tests.test}`);
            const { results } = tests;
            const file = partFile(part.index);
            await mkdir(path.dirname(file), { recursive: true });
            await writeFile(
                file,
                JSON.stringify({
                    identity: part,
                    browser: partRecords(part.index, browser),
                    server: partRecords(part.index, server),
                    baseline: partRecords(part.index, baseline),
                    results,
                }),
            );
            return;
        }
        await finalizeCoverage({ browser, server });
        await writeFile("coverage/verified", "");
    }
}
