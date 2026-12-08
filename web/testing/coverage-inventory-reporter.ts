import { appendFileSync, existsSync } from "node:fs";
import { readdir, readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import type {
    FullConfig,
    FullResult,
    Reporter,
    Suite,
} from "@playwright/test/reporter";
import {
    coverageFigures,
    frontendSourcePrefix,
    lcovUnder,
} from "./coverage-floor";
import { literalText } from "./failure-reporter";
import {
    floorShortfalls,
    mergeEvidence,
    requireTestInventory,
    runIdentity,
    writeCoverageReport,
    type CoveragePart,
} from "./merge-coverage";

async function downloadedParts(
    root: string,
    count: number,
): Promise<CoveragePart[]> {
    // A download of zero artifacts succeeds and leaves no directory.
    if (!existsSync(root)) return [];
    const parts: CoveragePart[] = [];
    for (const entry of await readdir(root, { withFileTypes: true })) {
        const match = /^web-part-([1-9][0-9]*)$/.exec(entry.name);
        if (!entry.isDirectory() || !match)
            throw new Error(`Invalid web part artifact: ${entry.name}`);
        const part = JSON.parse(
            await readFile(path.join(root, entry.name, "part.json"), "utf8"),
        ) as CoveragePart;
        if (part.identity.index !== Number(match[1]))
            throw new Error(`Unexpected or repeated identity in ${entry.name}`);
        if (part.identity.index > count)
            throw new Error(`Invalid web part artifact: ${entry.name}`);
        const { sha, runId } = runIdentity();
        if (
            part.identity.count !== count ||
            part.identity.sha !== sha ||
            part.identity.runId !== runId
        )
            throw new Error(
                `Web part ${part.identity.index} belongs to a different run or partition`,
            );
        parts.push(part);
    }
    return parts;
}

function report(lines: string[], summaryLines = lines): void {
    console.log(lines.join("\n"));
    const summary = process.env.GITHUB_STEP_SUMMARY;
    if (summary)
        appendFileSync(
            summary,
            `\n### Web coverage\n\n${summaryLines.map(literalText).join("\n")}\n`,
            "utf8",
        );
}

export default class CoverageInventoryReporter implements Reporter {
    private expected: string[] = [];

    onBegin(_config: FullConfig, suite: Suite): void {
        this.expected = suite.allTests().map(({ id }) => id);
    }

    async onEnd(result: FullResult): Promise<void> {
        if (result.status !== "passed") return;
        const count = Number(process.env.COVERAGE_PART_COUNT);
        const parts = await downloadedParts(process.env.COVERAGE_PARTS!, count);
        const found = new Set(parts.map(({ identity }) => identity.index));
        const missing = Array.from(
            { length: count },
            (_, slot) => slot + 1,
        ).filter((index) => !found.has(index));
        if (missing.length) {
            report(
                missing.map(
                    (index) =>
                        `Web coverage not measured: part ${index} is incomplete (no evidence uploaded).`,
                ),
            );
            return;
        }
        const records = mergeEvidence(parts, runIdentity());
        const unsuccessful = requireTestInventory(
            this.expected,
            parts.flatMap(({ results }) => results),
        );
        const lcov = await writeCoverageReport(records);
        const output = process.env.GITHUB_OUTPUT;
        if (output)
            appendFileSync(
                output,
                `failed-tests=${unsuccessful.length}\n`,
                "utf8",
            );
        const shortfalls = await floorShortfalls(lcov);
        if (unsuccessful.length) {
            const { lines, branches, functions } = coverageFigures(
                lcovUnder(lcov, frontendSourcePrefix),
            );
            const red = `Web coverage lines ${lines} %, branches ${branches} %, functions ${functions} %, measured while ${unsuccessful.length} tests failed.`;
            report(
                [red, ...unsuccessful],
                [red, "", ...unsuccessful.map((test) => `- ${test}`)],
            );
        }
        if (shortfalls.length)
            throw new Error(`Frontend coverage fell: ${shortfalls.join("; ")}`);
        if (!unsuccessful.length) await writeFile("coverage/verified", "");
    }

    onError(error: { message?: string }): void {
        console.error(error.message);
    }
}
