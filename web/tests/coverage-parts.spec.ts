import { expect, test } from "@playwright/test";
import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";
import { shardNumbers } from "../testing/coverage-shard";
import {
    combineCoverage,
    type FileCoverage,
} from "../testing/coverage-combine";
import { partRecords, type CoveragePart } from "../testing/merge-coverage";
import { CoverageReport } from "monocart-coverage-reports";

const web = path.resolve(".");
const command = path.join(web, "testing", "combine-parts.mjs");
const run = { sha: "a".repeat(40), runId: "614" };
const source = "web/src/sample.ts";
const idle = "web/src/idle.ts";
const script = "generated.js";
const end = { line: 1, column: 30 };
const leftSpan = { start: { line: 1, column: 0 }, end };
const rightSpan = { start: { line: 1, column: 12 }, end };
const leftFn = { name: "left", decl: leftSpan, loc: leftSpan, line: 1 };
const rightFn = { name: "right", decl: rightSpan, loc: rightSpan, line: 1 };

for (const shard of [
    "-1/3",
    "1.5/3",
    "1/3/9",
    "1/9007199254740992",
    "1/1",
    "3/2",
]) {
    test(`shard parsing rejects ${shard}`, () => {
        expect(() => shardNumbers(shard)).toThrow("Invalid coverage part");
    });
}

function file(name: string, hits: number): FileCoverage {
    return {
        path: name,
        statementMap: { 0: leftSpan },
        s: { 0: hits },
        fnMap: {},
        f: {},
        branchMap: {},
        b: {},
    };
}

function fixture(root: string, artifactPath = "../artifacts") {
    const testPackage = createRequire(path.join(web, "package.json")).resolve(
        "@playwright/test",
    );
    const checkout = path.join(root, "web");
    const artifacts = path.resolve(checkout, artifactPath);
    mkdirSync(path.join(checkout, "src"), { recursive: true });
    mkdirSync(artifacts, { recursive: true });
    writeFileSync(
        path.join(checkout, "src/sample.ts"),
        "export const sample = 1;\n",
    );
    writeFileSync(
        path.join(checkout, "src/idle.ts"),
        "export const idle = 1;\n",
    );
    writeFileSync(
        path.join(checkout, "playwright.config.cjs"),
        'module.exports = { testMatch: "suite.spec.cjs" };',
    );
    writeFileSync(
        path.join(checkout, "suite.spec.cjs"),
        `const { test } = require(${JSON.stringify(testPackage)});
test("one", () => {}); test.skip("two", () => {});`,
    );
    const list = path.join(checkout, "list.cjs");
    writeFileSync(
        list,
        "module.exports = class { onBegin(_, suite) { console.log(JSON.stringify(suite.allTests().map(t => t.id))); } };",
    );
    const playwright = path.join(web, "node_modules/@playwright/test/cli.js");
    const env = {
        ...process.env,
        GITHUB_SHA: run.sha,
        GITHUB_RUN_ID: run.runId,
    };
    const capture = (script: string, ...args: string[]) =>
        spawnSync(
            process.execPath,
            ["--disable-warning=MODULE_TYPELESS_PACKAGE_JSON", script, ...args],
            { cwd: checkout, env, encoding: "utf8" },
        );
    const listed = capture(playwright, "test", "--list", `--reporter=${list}`);
    expect(listed.status, listed.stderr).toBe(0);
    const [one, two] = JSON.parse(listed.stdout.trim()) as [string, string];
    const left = {
        ...file(source, 1),
        fnMap: { 0: leftFn },
        f: { 0: 0 },
        branchMap: { 0: { type: "if", loc: leftSpan, locations: [leftSpan] } },
        b: { 0: [1] },
    };
    const right = {
        ...file(source, 1),
        fnMap: { 0: rightFn },
        f: { 0: 1 },
        branchMap: {
            0: { type: "if", loc: leftSpan, locations: [rightSpan, leftSpan] },
        },
        b: { 0: [1, 0] },
    };
    const server = {
        ...file(source, 1),
        fnMap: { 0: leftFn, 1: rightFn },
        f: { 0: 0, 1: 1 },
    };
    const parts: CoveragePart[] = [
        { browser: left, server, id: one, outcome: "expected" },
        {
            browser: right,
            server: file(source, 1),
            id: two,
            outcome: "skipped",
        },
    ].map(({ browser, server, id, outcome }, slot) => {
        const index = slot + 1;
        return {
            identity: { ...run, index, count: 2 },
            browser: partRecords(index, { [source]: { [script]: browser } }),
            server: partRecords(index, { [source]: { [script]: server } }),
            baseline: partRecords(index, {
                [idle]: { [script]: file(idle, 0) },
            }),
            results: [{ id, outcome }],
        };
    });
    const save = (
        part: CoveragePart,
        directory = `web-part-${part.identity.index}`,
    ) => {
        const folder = path.join(artifacts, directory);
        mkdirSync(folder);
        writeFileSync(path.join(folder, "part.json"), JSON.stringify(part));
    };
    const combine = (lines: number) => {
        writeFileSync(
            path.join(checkout, "coverage-floor.json"),
            JSON.stringify({ lines, branches: 0, functions: 0 }),
        );
        return capture(command, artifacts);
    };
    const report = () =>
        readFileSync(path.join(checkout, "coverage/lcov.info"), "utf8");
    const single = combineCoverage({
        sources: [source, idle],
        browser: { [source]: { left, right } },
        server: { [source]: { server, sibling: file(source, 1) } },
        baseline: { [idle]: { unexecuted: file(idle, 0) } },
    });
    return { parts, save, combine, report, single };
}

test("the closer reports the same sibling functions and branch arms as one union", async () => {
    const root = test.info().outputPath("checkout");
    const { parts, save, combine, report, single } = fixture(root);
    for (const part of parts) save(part);
    const result = combine(0);
    expect(result.status, result.stdout + result.stderr).toBe(0);
    const local = new CoverageReport({
        outputDir: path.join(root, "single"),
        reports: ["lcovonly"],
    });
    await local.add(single.coverage);
    await local.generate();
    const figures = (lcov: string) =>
        lcov.match(/^(?:FNH|FNF|BRH|BRF|LH|LF):.*$/gm);
    const expected = readFileSync(path.join(root, "single/lcov.info"), "utf8");
    expect(figures(report())).toEqual(figures(expected));
    expect(result.stdout).toContain(
        `Coverage union statistics: ${JSON.stringify(single.statistics)}`,
    );
    expect(report()).toMatch(/^FNF:2\r?\nFNH:1$/m);
    expect(report()).toMatch(/^BRF:2\r?\nBRH:2$/m);
    const idleRecord = () =>
        report()
            .split("end_of_record")
            .find((record) => record.includes(`SF:${idle}`));
    expect(idleRecord()).toMatch(/^DA:1,0\r?\nLF:1\r?\nLH:0$/m);

    const below = combine(100);
    expect(below.status).toBe(1);
    expect(below.stderr + below.stdout).toContain("Frontend coverage fell");
    expect(idleRecord()).toMatch(/^DA:1,0\r?\nLF:1\r?\nLH:0$/m);
});

test("the closer refuses an executable source missing from both parts", () => {
    const { parts, save, combine } = fixture(
        test.info().outputPath("checkout"),
    );
    for (const part of parts) {
        delete part.baseline[idle];
        save(part);
    }

    const result = combine(100);
    expect(result.status, result.stdout + result.stderr).toBe(1);
    expect(result.stderr + result.stdout).toContain(
        `Missing coverage for executable sources: ${idle}`,
    );
});

for (const artifactPath of ["coverage", "coverage/parts", "."]) {
    test(`the closer preserves coverage when the artifact directory is ${artifactPath}`, () => {
        const root = test.info().outputPath("checkout");
        const { parts, save, combine } = fixture(root, artifactPath);
        const coverage = path.join(root, "web/coverage");
        mkdirSync(coverage, { recursive: true });
        const existingReport = path.join(coverage, "lcov.info");
        writeFileSync(existingReport, "existing report");
        for (const part of parts) save(part);

        const result = combine(0);
        expect(result.status).toBe(1);
        for (const part of parts) {
            const evidence = path.resolve(
                root,
                "web",
                artifactPath,
                `web-part-${part.identity.index}/part.json`,
            );
            expect(existsSync(evidence), `Part evidence at ${evidence}`).toBe(
                true,
            );
        }
        expect(readFileSync(existingReport, "utf8")).toBe("existing report");
        expect(result.stderr).toContain(
            "The artifact directory overlaps the coverage output directory",
        );
    });
}

test("the closer keeps a type-only source with no part record", () => {
    const root = test.info().outputPath("checkout");
    const { parts, save, combine, report } = fixture(root);
    writeFileSync(
        path.join(root, "web/src/types.ts"),
        "// Only types\nexport type Sample = { value: number };\n",
    );
    for (const part of parts) save(part);

    const result = combine(0);
    expect(result.status, result.stdout + result.stderr).toBe(0);
    const types = report()
        .split("end_of_record")
        .find((record) => record.includes("SF:web/src/types.ts"));
    expect(types).toMatch(/^LF:0$/m);
});

for (const [defect, message] of [
    ["missing part", "Missing web part 2"],
    ["doubled part", "Unexpected or repeated identity"],
    ["foreign part", "belongs to a different run or partition"],
    ["missing test", "Missing web tests"],
    ["doubled test", "Unexpected or repeated web test"],
    ["foreign test", "Unexpected or repeated web test"],
    ["failed test", "Unsuccessful web test"],
] as const) {
    test(`the coverage combine refuses a ${defect}`, () => {
        const {
            parts: [first, second],
            save,
            combine,
        } = fixture(test.info().outputPath("checkout"));
        if (!first || !second) throw new Error("Incomplete coverage fixture");
        save(first);
        if (defect === "foreign part") second.identity.runId = "other";
        if (defect === "missing test") second.results = [];
        if (defect === "doubled test") second.results.push(...first.results);
        if (defect === "foreign test")
            second.results.push({ id: "foreign", outcome: "expected" });
        if (defect === "failed test") second.results[0]!.outcome = "unexpected";
        if (defect === "doubled part") save(first, "web-part-3");
        if (defect !== "missing part") save(second);

        const result = combine(0);
        expect(result.status).toBe(1);
        expect(result.stderr + result.stdout).toContain(message);
    });
}
