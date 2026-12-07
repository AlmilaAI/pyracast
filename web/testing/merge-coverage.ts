import { shardNumbers } from "./coverage-shard";
import { existsSync } from "node:fs";
import { readFile, rm, writeFile } from "node:fs/promises";
import path from "node:path";
import {
    CoverageReport,
    type CoverageReportOptions,
} from "monocart-coverage-reports";
import {
    combineCoverage,
    executed,
    withoutFallback,
    type CoverageMap,
    type ScriptRecords,
} from "./coverage-combine";
import {
    coverageFigures,
    coverageShortfalls,
    frontendSourcePrefix,
    lcovUnder,
    type Floor,
} from "./coverage-floor";
import {
    baselineEntries,
    convertedText,
    hasExecutableJavaScript,
    measuredSources,
} from "./coverage-maps";
import {
    authoredSource,
    authoredText,
    baselineCoverage,
    combinedCoverage,
    consoleDirectory,
    scriptRecordKey,
} from "./coverage-options";

export async function scriptRecords(
    options: CoverageReportOptions,
    missingReportMessage?: string,
): Promise<ScriptRecords> {
    const file = path.join(options.outputDir!, "coverage-final.json");
    if (missingReportMessage) await rm(file, { force: true });
    await new CoverageReport(options).generate();
    if (!existsSync(file)) {
        if (missingReportMessage) throw new Error(missingReportMessage);
        return {};
    }
    const converted = JSON.parse(await readFile(file, "utf8")) as CoverageMap;
    const records: ScriptRecords = {};
    for (const [key, coverage] of Object.entries(converted)) {
        const [source, script] = scriptRecordKey(key)!;
        (records[source] ??= {})[script] = authoredSource(source)
            ? withoutFallback(coverage, convertedText(authoredText(source)!))
            : coverage;
    }
    return records;
}

function ran(records: ScriptRecords): boolean {
    return Object.entries(records).some(
        ([source, scripts]) =>
            authoredSource(source) && Object.values(scripts).some(executed),
    );
}

export async function baselineRecords(
    sources: string[],
): Promise<ScriptRecords> {
    const options = baselineCoverage();
    const entries = baselineEntries(sources);
    if (!entries.length) return {};
    await new CoverageReport(options).add(entries);
    return scriptRecords(
        options,
        "Baseline coverage converter did not write coverage-final.json",
    );
}

type CoverageSides = { browser: ScriptRecords; server: ScriptRecords };
type CoverageRecords = CoverageSides & { baseline: ScriptRecords };
type Result = { id: string; outcome: string };

type CoverageRunIdentity = {
    sha: string;
    runId: string;
};

export type CoveragePartIdentity = CoverageRunIdentity & {
    index: number;
    count: number;
};
export type CoveragePart = CoverageRecords & {
    identity: CoveragePartIdentity;
    results: Result[];
};

export function runIdentity(): CoverageRunIdentity {
    const { GITHUB_SHA: sha, GITHUB_RUN_ID: runId } = process.env;
    if (!sha || !runId)
        throw new Error("Coverage parts require a commit and run");
    return { sha, runId };
}

export function partIdentity(shard: string): CoveragePartIdentity {
    const numbers = shardNumbers(shard);
    return { ...runIdentity(), ...numbers };
}

export function partRecords(
    index: number,
    records: ScriptRecords,
): ScriptRecords {
    return Object.fromEntries(
        Object.entries(records).map(([source, scripts]) => [
            source,
            Object.fromEntries(
                Object.entries(scripts).map(([key, record]) => [
                    `${index}/${key}`,
                    record,
                ]),
            ),
        ]),
    );
}

export function mergeEvidence(
    parts: CoveragePart[],
    expected: CoverageRunIdentity,
): CoverageRecords {
    const count = parts[0]?.identity.count;
    if (!count || !Number.isSafeInteger(count) || count < 2)
        throw new Error("Missing a valid web part count");
    const found = new Set<number>();
    for (const { identity } of parts) {
        const { index } = identity;
        if (
            !Number.isSafeInteger(index) ||
            index < 1 ||
            index > count ||
            found.has(index)
        )
            throw new Error(`Unexpected or repeated web part ${index}`);
        if (
            identity.count !== count ||
            identity.sha !== expected.sha ||
            identity.runId !== expected.runId
        )
            throw new Error(
                `Web part ${index} belongs to a different run or partition`,
            );
        found.add(index);
    }
    for (let index = 1; index <= count; index += 1) {
        if (!found.has(index)) throw new Error(`Missing web part ${index}`);
    }
    const records: CoverageRecords = { browser: {}, server: {}, baseline: {} };
    for (const part of parts) {
        for (const side of ["browser", "server", "baseline"] as const) {
            for (const [source, scripts] of Object.entries(part[side])) {
                const combined = (records[side][source] ??= {});
                for (const [key, record] of Object.entries(scripts)) {
                    if (
                        !key.startsWith(`${part.identity.index}/`) ||
                        key in combined
                    )
                        throw new Error(
                            `Invalid script key in web part ${part.identity.index}: ${key}`,
                        );
                    combined[key] = record;
                }
            }
        }
    }
    return records;
}

export function requireTestInventory(
    expected: string[],
    results: Result[],
): void {
    const missing = new Set(expected);
    if (!missing.size || missing.size !== expected.length)
        throw new Error("The web test list is empty or contains repeats");
    for (const { id, outcome } of results) {
        if (!missing.delete(id))
            throw new Error(`Unexpected or repeated web test: ${id}`);
        if (outcome !== "expected" && outcome !== "skipped")
            throw new Error(`Unsuccessful web test: ${id}`);
    }
    if (missing.size)
        throw new Error(`Missing web tests: ${[...missing].join(", ")}`);
}

export function requireActiveSides({ browser, server }: CoverageSides): void {
    const idle = Object.entries({ browser, "Next server": server })
        .filter(([, records]) => !ran(records))
        .map(([side]) => side);
    if (idle.length)
        throw new Error(
            `No mapped execution of an authored source in the coverage of: ${idle.join(", ")}`,
        );
}

function requireExecutableSourceCoverage(coverage: CoverageMap): void {
    const missing = Object.entries(coverage)
        .filter(
            ([source, record]) =>
                !Object.keys(record.s).length &&
                !Object.keys(record.f).length &&
                !Object.values(record.b).some((arms) => arms.length) &&
                (!authoredSource(source) || hasExecutableJavaScript(source)),
        )
        .map(([source]) => source);
    if (missing.length)
        throw new Error(
            `Missing coverage for executable sources: ${missing.join(", ")}`,
        );
}

export async function finalizeCoverage({
    browser,
    server,
    baseline,
}: CoverageSides & {
    baseline?: ScriptRecords;
}): Promise<void> {
    requireActiveSides({ browser, server });
    const sources = measuredSources();
    baseline ??= await baselineRecords(sources);
    const { coverage, statistics } = combineCoverage({
        sources,
        browser,
        server,
        baseline,
    });
    requireExecutableSourceCoverage(coverage);
    const report = new CoverageReport(combinedCoverage());
    await report.add(coverage);
    await report.generate();
    const lcov = (await readFile("coverage/lcov.info", "utf8")).replace(
        /^SF:(.+)$/gm,
        (_, file: string) => `SF:${file.trim().replaceAll("\\", "/")}`,
    );
    await writeFile("coverage/lcov.info", lcov);
    const measured = lcov
        .split("\n")
        .filter((line) => line.startsWith("SF:"))
        .map((line) => line.slice(3).trim());
    const unique = new Set(measured);
    if (
        measured.length !== unique.size ||
        measured.length !== sources.length ||
        sources.some((file) => !unique.has(file))
    ) {
        throw new Error("LCOV must contain every measured source exactly once");
    }
    console.log(
        `Measured frontend coverage: ${JSON.stringify(coverageFigures(lcovUnder(lcov, frontendSourcePrefix)))}`,
    );
    console.log(
        `Measured console script coverage: ${JSON.stringify(coverageFigures(lcovUnder(lcov, `${consoleDirectory}/`)))}`,
    );
    console.log(`Coverage union statistics: ${JSON.stringify(statistics)}`);
    const floor = JSON.parse(
        await readFile("coverage-floor.json", "utf8"),
    ) as Floor;
    const shortfalls = coverageShortfalls(lcov, floor);
    if (shortfalls.length)
        throw new Error(`Frontend coverage fell: ${shortfalls.join("; ")}`);
}
