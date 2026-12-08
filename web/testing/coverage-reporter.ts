import { writeFile } from "node:fs/promises";
import type {
    FullConfig,
    FullResult,
    Reporter,
    Suite,
    TestCase,
} from "@playwright/test/reporter";
import { measuredSources, uncountedScripts } from "./coverage-maps";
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

export function partTestResults(tests: TestCase[]): PartTestResults {
    const results: TestResultRecord[] = [];
    for (const test of tests) {
        const status = test.results[0]?.status;
        if (
            test.results.length !== 1 ||
            (status !== "passed" && status !== "skipped")
        )
            return { recorded: false, test: test.id };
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
        if (result && result.status !== "passed") return;
        const errors = browserScriptErrors();
        if (errors.length) throw new Error(errors.join("; "));
        const browser = await scriptRecords(browserCoverage());
        const server = await scriptRecords(serverCoverage());
        const part = this.options.part;
        if (part) {
            requireActiveSides({ browser, server });
            const baseline = await baselineRecords(measuredSources());
            const tests = partTestResults(this.tests);
            if (!tests.recorded)
                throw new Error(
                    `Web test did not pass or skip once: ${tests.test}`,
                );
            const { results } = tests;
            await writeFile(
                "coverage/part.json",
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
