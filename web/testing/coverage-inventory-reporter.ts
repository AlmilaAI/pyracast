import { readdir, readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import type {
    FullConfig,
    FullResult,
    Reporter,
    Suite,
} from "@playwright/test/reporter";
import {
    finalizeCoverage,
    mergeEvidence,
    requireTestInventory,
    runIdentity,
    type CoveragePart,
} from "./merge-coverage";

export default class CoverageInventoryReporter implements Reporter {
    private expected: string[] = [];

    onBegin(_config: FullConfig, suite: Suite): void {
        this.expected = suite.allTests().map(({ id }) => id);
    }

    async onEnd(result: FullResult): Promise<void> {
        if (result.status !== "passed") return;
        const root = process.env.COVERAGE_PARTS!;
        const parts: CoveragePart[] = [];
        for (const entry of await readdir(root, { withFileTypes: true })) {
            const match = /^web-part-([1-9][0-9]*)$/.exec(entry.name);
            if (!entry.isDirectory() || !match)
                throw new Error(`Invalid web part artifact: ${entry.name}`);
            const part = JSON.parse(
                await readFile(
                    path.join(root, entry.name, "part.json"),
                    "utf8",
                ),
            ) as CoveragePart;
            if (part.identity.index !== Number(match[1]))
                throw new Error(
                    `Unexpected or repeated identity in ${entry.name}`,
                );
            parts.push(part);
        }
        const records = mergeEvidence(parts, runIdentity());
        requireTestInventory(
            this.expected,
            parts.flatMap(({ results }) => results),
        );
        await finalizeCoverage(records);
        await writeFile("coverage/verified", "");
    }

    onError(error: { message?: string }): void {
        console.error(error.message);
    }
}
