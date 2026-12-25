import { expect, test, type CDPSession } from "@playwright/test";
import { spawn, spawnSync } from "node:child_process";
import {
    copyFileSync,
    existsSync,
    mkdirSync,
    mkdtempSync,
    readFileSync,
    rmSync,
    symlinkSync,
    writeFileSync,
} from "node:fs";
import { connect, createServer, type AddressInfo, type Server } from "node:net";
import os from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";
import {
    CoverageReport,
    type CoverageReportOptions,
} from "monocart-coverage-reports";
import { config as proxyConfig } from "@/proxy";
import {
    byCodeUnit,
    combineCoverage,
    executed,
    type FileCoverage,
    type ScriptRecords,
} from "../testing/coverage-combine";
import {
    addBrowserCoverage,
    authoredEnd,
    preparedEntry,
    serverMap,
    startBrowserCoverage,
} from "../testing/coverage-maps";
import {
    authoredFile,
    browserCoverage,
    browserEntry,
    combinedCoverage,
    consoleScripts,
    distDir,
    identityUrl,
    reportKey,
    serverCoverage,
    serverEntry,
    serverOutput,
} from "../testing/coverage-options";
import { coverageFigures } from "../testing/coverage-floor";
import CoverageReporter from "../testing/coverage-reporter";
import FailureReporter from "../testing/failure-reporter";
import { baselineRecords, scriptRecords } from "../testing/merge-coverage";
import type {
    FullConfig,
    Reporter,
    Suite,
    TestCase,
    TestResult,
    WorkerInfo,
} from "@playwright/test/reporter";
import {
    ingestServerSnapshot,
    runSnapshot,
    serverProcess,
} from "../testing/server-coverage";
import {
    coverageOrigin,
    coverageReadinessPath,
    coverageRun,
    serverOrigin,
    serverSnapshots,
    webServer,
} from "./support/server";

const wholeScript = (source: string, count = 1) => [
    {
        functionName: "",
        isBlockCoverage: true,
        ranges: [{ startOffset: 0, endOffset: source.length, count }],
    },
];

function lcovRecords(lcov: string): Map<string, string> {
    const records = new Map<string, string>();
    for (const record of lcov.split("end_of_record")) {
        const file = /^SF:(.+)$/m.exec(record)?.[1];
        if (file) records.set(file.trim(), record);
    }
    return records;
}

const lineRecords = (record: string | undefined) =>
    (record ?? "").split("\n").filter((line) => line.startsWith("DA:"));

async function inCheckout(
    files: Record<string, string>,
    run: (web: string) => Promise<void> | void,
): Promise<void> {
    const original = process.cwd();
    const distDirectory = process.env.NEXT_DIST_DIR;
    const temporary = mkdtempSync(path.join(os.tmpdir(), "pyracast-cov-"));
    try {
        const web = path.join(temporary, "web");
        mkdirSync(web);
        for (const [file, text] of Object.entries(files)) {
            mkdirSync(path.dirname(path.join(web, file)), { recursive: true });
            writeFileSync(path.join(web, file), text);
        }
        process.chdir(web);
        process.env.NEXT_DIST_DIR = ".next";
        await run(web);
    } finally {
        process.chdir(original);
        if (distDirectory === undefined) delete process.env.NEXT_DIST_DIR;
        else process.env.NEXT_DIST_DIR = distDirectory;
        rmSync(temporary, { recursive: true, force: true });
    }
}

const span = (line: number, column: number, endLine: number, end: number) => ({
    start: { line, column },
    end: { line: endLine, column: end },
});

function file(
    name: string,
    statements: [ReturnType<typeof span>, number][],
    functions: number[] = [],
    branches: [number, number][][] = [],
): FileCoverage {
    return {
        path: name,
        statementMap: Object.fromEntries(statements.map(([s], i) => [i, s])),
        s: Object.fromEntries(statements.map(([, count], i) => [i, count])),
        fnMap: Object.fromEntries(
            functions.map((_, i) => [
                i,
                {
                    name: `f${i}`,
                    decl: span(20 + i, 0, 20 + i, 9),
                    loc: span(20 + i, 9, 20 + i, 30),
                },
            ]),
        ),
        f: Object.fromEntries(functions.map((count, i) => [i, count])),
        branchMap: Object.fromEntries(
            branches.map((arms, i) => [
                i,
                {
                    type: "SwitchStatement",
                    loc: span(40 + i, 0, 40 + i, 50),
                    locations: arms.map(([line]) => span(line, 4, line, 11)),
                },
            ]),
        ),
        b: Object.fromEntries(
            branches.map((arms, i) => [i, arms.map(([, count]) => count)]),
        ),
    };
}

function lineHits(coverage: FileCoverage): Record<number, number> {
    const lines: Record<number, number> = {};
    for (const [key, location] of Object.entries(coverage.statementMap))
        lines[location.start.line] = Math.max(
            lines[location.start.line] ?? 0,
            coverage.s[key] ?? 0,
        );
    return lines;
}

function armHits(coverage: FileCoverage): Record<number, number> {
    const arms: Record<number, number> = {};
    for (const [key, branch] of Object.entries(coverage.branchMap)) {
        const { locations } = branch as {
            locations: ReturnType<typeof span>[];
        };
        locations.forEach((location, arm) => {
            arms[location.start.line] =
                (arms[location.start.line] ?? 0) + coverage.b[key]![arm]!;
        });
    }
    return arms;
}

function only(records: Record<string, FileCoverage> | undefined) {
    const all = Object.values(records ?? {});
    expect(all).toHaveLength(1);
    return all[0]!;
}

const inlineReference = (map: object) =>
    `//# sourceMappingURL=data:application/json;base64,${Buffer.from(JSON.stringify(map)).toString("base64")}`;

const flatMap = (source: string, content: string, mappings = "AAAA") => ({
    version: 3,
    sources: [source],
    sourcesContent: [content],
    names: [],
    mappings,
});

test("map names are authored only as files under the physical src root or Turbopack project sources", () => {
    const source = path.resolve("src", "lib", "api.ts");
    const physical = authoredFile(pathToFileURL(source).href);
    expect(physical).toBeDefined();
    for (const name of [
        pathToFileURL(source).href,
        "turbopack:///[project]/src/lib/api.ts",
    ]) {
        expect(authoredFile(name), name).toBe(physical);
        expect(reportKey(authoredFile(name)!), name).toBe("web/src/lib/api.ts");
    }
    for (const name of [
        "web/src/lib/api.ts",
        "src/lib/api.ts",
        "../../../../src/lib/api.ts",
        source,
        "turbopack/[project]/src/lib/api.ts",
        "turbopack:///[project]/node_modules/next/src/lib/api.ts",
        "turbopack:///[project]/src/../src/lib/missing.ts",
        "webpack://other/src/lib/api.ts",
        pathToFileURL(path.resolve("src", "lib", "schema.d.ts")).href,
        pathToFileURL(path.resolve("src", "lib", "missing.ts")).href,
        pathToFileURL(path.resolve("vendor", "src", "lib", "api.ts")).href,
    ]) {
        expect(authoredFile(name), name).toBeUndefined();
    }
});

test("a checkout reached through a link gives the keys of its physical path", () => {
    const original = process.cwd();
    const temporary = mkdtempSync(path.join(os.tmpdir(), "pyracast-link-"));
    const distDirectory = process.env.NEXT_DIST_DIR;
    try {
        const physical = path.join(temporary, "src", "pyracast", "web");
        const chunk = path.join(physical, ".next", "server", "chunks", "a.js");
        mkdirSync(path.join(physical, "src", "lib"), { recursive: true });
        mkdirSync(path.dirname(chunk), { recursive: true });
        writeFileSync(path.join(physical, "src", "lib", "a.ts"), "a;\n");
        writeFileSync(chunk, "a;\n");
        const link = path.join(temporary, "link");
        symlinkSync(path.dirname(physical), link, "junction");
        process.chdir(path.join(link, "web"));
        process.env.NEXT_DIST_DIR = ".next";
        for (const root of [physical, path.join(link, "web")]) {
            const name = pathToFileURL(
                path.join(root, "src", "lib", "a.ts"),
            ).href;
            expect(reportKey(authoredFile(name)!), name).toBe(
                "web/src/lib/a.ts",
            );
            const script = pathToFileURL(
                path.join(root, ".next", "server", "chunks", "a.js"),
            ).href;
            expect(serverEntry(script), script).toBe(true);
        }
        expect(
            reportKey(authoredFile("turbopack:///[project]/src/lib/a.ts")!),
        ).toBe("web/src/lib/a.ts");
        expect(
            authoredFile(
                pathToFileURL(path.join(temporary, "src", "lib", "a.ts")).href,
            ),
        ).toBeUndefined();
    } finally {
        process.chdir(original);
        if (distDirectory === undefined) delete process.env.NEXT_DIST_DIR;
        else process.env.NEXT_DIST_DIR = distDirectory;
        rmSync(temporary, { recursive: true, force: true });
    }
});

test("coverage measures this run's browser chunks and the Next server bundles only", () => {
    const server = serverOutput();
    const lookAlike = pathToFileURL(
        path.resolve("node_modules/demo/_next/static/fake.js"),
    ).href;
    expect(browserEntry(`${coverageOrigin}/_next/static/chunks/app.js`)).toBe(
        true,
    );
    for (const url of [
        "http://127.0.0.1:3100/_next/static/chunks/app.js",
        "https://example.com/_next/static/chunks/app.js",
        `${coverageOrigin}/app/_next/static/chunks/app.js`,
        lookAlike,
        "",
    ]) {
        expect(browserEntry(url), url).toBe(false);
    }
    for (const url of [
        pathToFileURL(path.join(server, "chunks", "ssr", "page.js")).href,
        pathToFileURL(path.join(server, "app", "layout.js")).href,
    ]) {
        expect(serverEntry(url), url).toBe(true);
    }
    for (const url of [
        lookAlike,
        `${coverageOrigin}/_next/static/chunks/app.js`,
        pathToFileURL(path.resolve("node_modules/next/dist/server/next.js"))
            .href,
        pathToFileURL(`${server}-other${path.sep}page.js`).href,
        pathToFileURL(path.join(server, "..", "page.js")).href,
        "node:internal/main/run_main_module",
        "file://remote-host/page.js",
        "",
    ]) {
        expect(serverEntry(url), url).toBe(false);
    }
});

test("the coverage server records into this run's directory and is ready without running authored server code", () => {
    const server = webServer("run-1");
    expect(server.url).toBe(`${coverageOrigin}${coverageReadinessPath}`);
    expect(server.env.NODE_V8_COVERAGE).toBe(
        path.resolve("coverage", "v8", "run-1"),
    );
    expect(serverSnapshots("run-1")).toBe(server.env.NODE_V8_COVERAGE);
    expect(existsSync(path.join("public", coverageReadinessPath))).toBe(true);
    const [matcher] = proxyConfig.matcher;
    expect(new RegExp(`^${matcher}$`).test(coverageReadinessPath)).toBe(false);
    expect(new RegExp(`^${matcher}$`).test("/app/")).toBe(true);
});

test("the mocked suite's server moves to PLAYWRIGHT_WEB_PORT and stays on 3100 without it", () => {
    expect(serverOrigin(false, {})).toBe("http://127.0.0.1:3100");
    expect(serverOrigin(false, { PLAYWRIGHT_WEB_PORT: "" })).toBe(
        "http://127.0.0.1:3100",
    );
    expect(webServer(undefined, {}).command).toBe("npm run dev -- --port 3100");
    const moved = { PLAYWRIGHT_WEB_PORT: "3200" };
    expect(serverOrigin(false, moved)).toBe("http://127.0.0.1:3200");
    const dev = webServer(undefined, moved);
    expect(dev.url).toBe("http://127.0.0.1:3200");
    expect(dev.command).toBe("npm run dev -- --port 3200");
    const production = webServer(undefined, { ...moved, CI: "true" });
    expect(production.url).toBe("http://127.0.0.1:3200");
    expect(production.command).toBe("npm start -- --port 3200");
    for (const port of ["abc", "80", "65536", " 3200"]) {
        expect(
            () => serverOrigin(false, { PLAYWRIGHT_WEB_PORT: port }),
            port,
        ).toThrow(
            "PLAYWRIGHT_WEB_PORT must be a port number from 1024 to 65535",
        );
    }
    expect(serverOrigin(true, moved)).toBe(coverageOrigin);
    expect(webServer("run-1", moved).url).toBe(
        `${coverageOrigin}${coverageReadinessPath}`,
    );
});

test("coverage mode refuses to start without the wrapper's run identifier", () => {
    expect(() => coverageRun({ PLAYWRIGHT_COVERAGE: "1" })).toThrow(
        "testing/run-coverage.mjs",
    );
    expect(
        coverageRun({
            PLAYWRIGHT_COVERAGE: "1",
            PLAYWRIGHT_COVERAGE_RUN: "run-1",
        }),
    ).toBe("run-1");
    expect(coverageRun({ PLAYWRIGHT_COVERAGE_RUN: "run-1" })).toBeUndefined();
});

function productionBuildConfig(coverage: boolean) {
    const env = {
        ...process.env,
        PLAYWRIGHT_COVERAGE: coverage ? "1" : undefined,
    };
    const script = `
        const load = require("next/dist/server/config").default;
        const { PHASE_PRODUCTION_BUILD } = require("next/constants");
        load(PHASE_PRODUCTION_BUILD, process.cwd()).then((config) =>
            console.log(JSON.stringify({
                minify: config.experimental.turbopackMinify ?? null,
                sourceMaps: config.productionBrowserSourceMaps,
            })),
        );`;
    const result = spawnSync(process.execPath, ["-e", script], {
        env,
        encoding: "utf8",
    });
    expect(result.status, result.stderr).toBe(0);
    return JSON.parse(result.stdout.trim().split("\n").at(-1)!) as unknown;
}

test("only the coverage build is left unminified, beside its browser source maps", () => {
    expect(productionBuildConfig(true)).toEqual({
        minify: false,
        sourceMaps: true,
    });
    expect(productionBuildConfig(false)).toEqual({
        minify: null,
        sourceMaps: false,
    });
});

const name = "web/src/lib/pick.ts";
const first = (count: number): [number, number] => [2, count];
const second = (count: number): [number, number] => [4, count];
const third = (count: number): [number, number] => [6, count];
const ranSwitch = (...arms: [number, number][]) =>
    file(name, [[span(1, 0, 5, 1), 1]], [1], [arms]);
const union = (
    sides: Partial<Omit<Parameters<typeof combineCoverage>[0], "sources">>,
) => {
    const { coverage, statistics } = combineCoverage({
        sources: [name],
        browser: {},
        server: {},
        baseline: {},
        ...sides,
    });
    return { coverage: coverage[name]!, statistics };
};
const united = (sides: Parameters<typeof union>[0]) => union(sides).coverage;
const statistics = ({ functions = 0, groups = 0, lackedArms = 0 }) => ({
    unitedOnEqualRanges: { functions, groups },
    armsSomeRecordLacks: lackedArms,
});
const bothOrders = (one: FileCoverage, other: FileCoverage) => [
    { "a.js": one, "b.js": other },
    { "a.js": other, "b.js": one },
];

test("a switch compiled in opposite arm order keeps each authored arm's count in either script order", () => {
    for (const [forward, reversed] of [
        [ranSwitch(first(0), second(0)), ranSwitch(second(0), first(1))],
        [ranSwitch(first(1), second(0)), ranSwitch(second(0), first(0))],
    ])
        for (const scripts of bothOrders(forward!, reversed!)) {
            const coverage = united({ server: { [name]: scripts } });
            expect(armHits(coverage)).toEqual({ 2: 1, 4: 0 });
            expect(coverage.b).toEqual({ 0: [1, 0] });
        }
});

test("an arm taken only in a script after the first executed one is credited", () => {
    const untaken = file(
        name,
        [[span(1, 0, 5, 1), 1]],
        [1],
        [
            [first(0), second(0)],
            [
                [8, 0],
                [9, 0],
            ],
        ],
    );
    const taken = ranSwitch(first(0), second(1));
    expect(
        armHits(united({ browser: { [name]: { a: untaken, b: taken } } })),
    ).toEqual({ 2: 0, 4: 1, 8: 0, 9: 0 });
    expect(
        armHits(
            united({
                browser: { [name]: { a: untaken } },
                server: { [name]: { b: taken } },
            }),
        ),
    ).toEqual({ 2: 0, 4: 1, 8: 0, 9: 0 });
});

test("an arm one compilation lacks is counted once and taken when the compilation that has it took it", () => {
    for (const scripts of bothOrders(
        ranSwitch(first(1), second(0)),
        ranSwitch(first(0), second(0), third(1)),
    )) {
        const coverage = united({ browser: { [name]: scripts } });
        expect(coverage.b).toEqual({ 0: [1, 0, 1] });
        expect(armHits(coverage)).toEqual({ 2: 1, 4: 0, 6: 1 });
    }
});

test("a function only the server executed is executed although the browser's record has it unexecuted", () => {
    const coverage = united({
        browser: { [name]: { a: file(name, [[span(1, 0, 1, 9), 1]], [0, 1]) } },
        server: { [name]: { b: file(name, [[span(1, 0, 1, 9), 1]], [1, 0]) } },
    });
    expect(coverage.f).toEqual({ 0: 1, 1: 1 });
    expect(Object.keys(coverage.fnMap)).toHaveLength(2);
});

test("records with equal tables add their counts and a zero baseline record adds only what is counted", () => {
    const measured = file(
        name,
        [[span(1, 0, 1, 9), 1]],
        [1],
        [[first(1), second(0)]],
    );
    const coverage = united({
        browser: { [name]: { a: measured, b: measured } },
        baseline: {
            [name]: {
                c: file(
                    name,
                    [
                        [span(1, 0, 1, 9), 5],
                        [span(3, 0, 3, 9), 5],
                    ],
                    [5, 5],
                    [
                        [first(5), second(5)],
                        [
                            [8, 5],
                            [9, 5],
                        ],
                    ],
                ),
            },
        },
    });
    expect(coverage.f).toEqual({ 0: 2, 1: 0 });
    expect(coverage.b).toEqual({ 0: [2, 0], 1: [0, 0] });
    expect(lineHits(coverage)).toEqual({ 1: 2, 3: 0 });
    expect(united({})).toEqual(file(name, []));
});

test("an arm some records of its group lack is counted once and among the arms a record lacks", () => {
    const one = file(
        name,
        [],
        [],
        [
            [first(1), second(0)],
            [
                [8, 0],
                [9, 1],
            ],
        ],
    );
    const other = file(
        name,
        [],
        [],
        [
            [first(0), [5, 0]],
            [
                [8, 1],
                [9, 0],
            ],
        ],
    );
    for (const scripts of bothOrders(one, other)) {
        const measured = union({ browser: { [name]: scripts } });
        expect(armHits(measured.coverage)).toEqual({
            2: 1,
            4: 0,
            5: 0,
            8: 1,
            9: 1,
        });
        expect(measured.statistics).toEqual(statistics({ lackedArms: 2 }));
    }
});

type Range = ReturnType<typeof span>;
const compiled = (
    functions: [string, Range, Range, number][],
    branches: [string, Range, [Range, number][]][] = [],
): FileCoverage => ({
    path: name,
    statementMap: {},
    s: {},
    fnMap: Object.fromEntries(
        functions.map(([fn, decl, loc], i) => [i, { name: fn, decl, loc }]),
    ),
    f: Object.fromEntries(functions.map(([, , , count], i) => [i, count])),
    branchMap: Object.fromEntries(
        branches.map(([type, loc, arms], i) => [
            i,
            { type, loc, locations: arms.map(([location]) => location) },
        ]),
    ),
    b: Object.fromEntries(
        branches.map(([, , arms], i) => [i, arms.map(([, count]) => count)]),
    ),
});
const counted = (coverage: FileCoverage) =>
    Object.entries(coverage.fnMap).map(([key, fn]) => [
        fn.name,
        coverage.f[key],
    ]);

test("a function whose start differs between compilations while its body's end agrees is one function", () => {
    for (const scripts of bothOrders(
        compiled([["isLanguage", span(4, 7, 4, 7), span(4, 7, 6, 1), 1]]),
        compiled([["isLanguage", span(4, 7, 4, 62), span(4, 62, 6, 1), 2]]),
    ))
        expect(counted(united({ browser: { [name]: scripts } }))).toEqual([
            ["isLanguage", 3],
        ]);
});

test("functions sharing an end in one record unite only on equal ranges, so no count moves between an outer and an inner function", () => {
    const inner: [string, Range, Range, number] = [
        "inner",
        span(3, 23, 3, 23),
        span(3, 23, 3, 40),
        2,
    ];
    const listedOuterFirst = compiled([
        ["outer", span(3, 17, 3, 17), span(3, 17, 3, 40), 1],
        ["inner", span(3, 23, 3, 23), span(3, 23, 3, 40), 0],
    ]);
    const placed = (coverage: FileCoverage) =>
        Object.entries(coverage.fnMap).map(([key, fn]) => [
            fn.name,
            fn.decl!.start.column,
            coverage.f[key],
        ]);
    for (const [other, expected] of [
        [
            compiled([
                inner,
                ["outer", span(3, 16, 3, 16), span(3, 16, 3, 40), 3],
            ]),
            [
                ["outer", 16, 3],
                ["outer", 17, 1],
                ["inner", 23, 2],
            ],
        ],
        [
            compiled([
                inner,
                ["outer", span(3, 17, 3, 17), span(3, 17, 3, 40), 3],
            ]),
            [
                ["outer", 17, 4],
                ["inner", 23, 2],
            ],
        ],
    ] as const)
        for (const scripts of bothOrders(listedOuterFirst, other)) {
            const measured = union({ browser: { [name]: scripts } });
            expect(placed(measured.coverage)).toEqual(expected);
            expect(measured.statistics).toEqual(statistics({ functions: 1 }));
        }
});

const described = (coverage: FileCoverage) =>
    Object.entries(coverage.fnMap).map(([key, fn]) => ({
        ...fn,
        count: coverage.f[key],
    }));

test("a module function some compilations carry keeps its own name, place and count beside the function sharing its end", () => {
    const callback = (count: number) =>
        ["noop", span(1, 19, 1, 19), span(1, 19, 1, 21), count] as [
            string,
            Range,
            Range,
            number,
        ];
    const wrapped = compiled([
        ["module", span(1, 13, 1, 13), span(1, 13, 1, 21), 5],
        callback(0),
    ]);
    for (const count of [0, 3])
        for (const scripts of bothOrders(
            compiled([callback(count)]),
            wrapped,
        )) {
            const measured = union({ browser: { [name]: scripts } });
            expect(described(measured.coverage)).toEqual([
                {
                    name: "module",
                    decl: span(1, 13, 1, 13),
                    loc: span(1, 13, 1, 21),
                    count: 5,
                },
                {
                    name: "noop",
                    decl: span(1, 19, 1, 19),
                    loc: span(1, 19, 1, 21),
                    count,
                },
            ]);
            expect(measured.statistics).toEqual(statistics({ functions: 1 }));
        }
});

const armsByEnd = (coverage: FileCoverage) =>
    Object.entries(coverage.branchMap).map(([key, branch]) =>
        Object.fromEntries(
            branch.locations!.map((location, arm) => [
                `${location.end!.line}:${location.end!.column}`,
                coverage.b[key]![arm],
            ]),
        ),
    );

test("a branch group whose start column differs between compilations while type, start line and end agree is one group with its arms united by end", () => {
    const one = compiled(
        [],
        [
            [
                "SwitchStatement",
                span(7, 4, 10, 1),
                [
                    [span(8, 4, 8, 20), 1],
                    [span(9, 4, 9, 20), 0],
                ],
            ],
        ],
    );
    const other = compiled(
        [],
        [
            [
                "SwitchStatement",
                span(7, 0, 10, 1),
                [
                    [span(9, 9, 9, 20), 0],
                    [span(8, 8, 8, 20), 2],
                    [span(9, 22, 9, 30), 1],
                ],
            ],
        ],
    );
    for (const scripts of bothOrders(one, other)) {
        const measured = union({ browser: { [name]: scripts } });
        expect(armsByEnd(measured.coverage)).toEqual([
            { "8:20": 3, "9:20": 0, "9:30": 1 },
        ]);
        expect(measured.statistics).toEqual(statistics({ lackedArms: 1 }));
    }
});

test("the else arm the converter writes without a location is one arm of its group across records", () => {
    const withoutElse = (counts: number[]): FileCoverage => ({
        ...compiled([]),
        branchMap: {
            0: {
                type: "IfStatement",
                loc: span(46, 8, 56, 9),
                locations: [span(46, 35, 56, 9), { start: {}, end: {} }],
            },
        },
        b: { 0: counts },
    });
    for (const scripts of bothOrders(
        withoutElse([1, 0]),
        withoutElse([0, 2]),
    )) {
        const measured = union({
            browser: { [name]: scripts },
            baseline: { [name]: { c: withoutElse([5, 5]) } },
        });
        expect(measured.coverage.b).toEqual({ 0: [1, 2] });
        expect(measured.statistics).toEqual(statistics({}));
    }
});

test("a group identity one record repeats unites that source's groups only on equal ranges, each keeping its own implicit else", () => {
    const ifs = (...groups: [number, number[]][]): FileCoverage => ({
        ...compiled([]),
        branchMap: Object.fromEntries(
            groups.map(([column], index) => [
                index,
                {
                    type: "IfStatement",
                    loc: span(10, column, 12, 1),
                    locations: [
                        span(10, column + 6, 12, 1),
                        { start: {}, end: {} },
                    ],
                },
            ]),
        ),
        b: Object.fromEntries(
            groups.map(([, counts], index) => [index, counts]),
        ),
    });
    const elses = (coverage: FileCoverage) =>
        Object.values(coverage.branchMap).map(({ loc, locations }) => [
            loc!.start.column,
            locations!.filter(({ start }) => start?.line === undefined).length,
        ]);
    const onlyBaselineRepeats = union({
        browser: { [name]: { a: ifs([4, [1, 2]]) } },
        server: { [name]: { b: ifs([12, [0, 3]]) } },
        baseline: { [name]: { c: ifs([4, [5, 5]], [20, [5, 5]]) } },
    });
    expect(onlyBaselineRepeats.coverage.b).toEqual({
        0: [1, 2],
        1: [0, 3],
        2: [0, 0],
    });
    expect(elses(onlyBaselineRepeats.coverage)).toEqual([
        [4, 1],
        [12, 1],
        [20, 1],
    ]);
    expect(onlyBaselineRepeats.statistics).toEqual(statistics({ groups: 1 }));
    for (const scripts of bothOrders(
        ifs([4, [1, 0]], [20, [0, 1]]),
        ifs([4, [2, 0]], [16, [0, 4]]),
    )) {
        const bothRepeat = union({ browser: { [name]: scripts } });
        expect(bothRepeat.coverage.b).toEqual({
            0: [3, 0],
            1: [0, 4],
            2: [0, 1],
        });
        expect(elses(bothRepeat.coverage)).toEqual([
            [4, 1],
            [16, 1],
            [20, 1],
        ]);
        expect(bothRepeat.statistics).toEqual(statistics({ groups: 1 }));
    }
});

test("branch groups of one type and end that start on different lines in two records stay two groups", () => {
    const group = (line: number, counts: [number, number]) =>
        compiled(
            [],
            [
                [
                    "IfStatement",
                    span(line, 4, 9, 1),
                    [
                        [span(line, 20, line, 30), counts[0]],
                        [span(line + 1, 4, 9, 1), counts[1]],
                    ],
                ],
            ],
        );
    for (const scripts of bothOrders(group(3, [1, 0]), group(5, [0, 1]))) {
        const measured = union({ browser: { [name]: scripts } });
        expect(
            Object.values(measured.coverage.branchMap).map(
                ({ loc }) => loc!.start.line,
            ),
        ).toEqual([3, 5]);
        expect(measured.coverage.b).toEqual({ 0: [1, 0], 1: [0, 1] });
        expect(measured.statistics).toEqual(statistics({}));
    }
});

async function branchLines(coverage: FileCoverage): Promise<string[]> {
    let lines: string[] = [];
    await inCheckout({}, async () => {
        const report = new CoverageReport({
            ...combinedCoverage(),
            reports: ["lcovonly"],
        });
        await report.add({ [coverage.path]: coverage });
        await report.generate();
        lines = readFileSync("coverage/lcov.info", "utf8")
            .split("\n")
            .filter((line) => /^BR[DFH]/.test(line));
    });
    return lines;
}

test("sibling conditions of one end that one compilation lacks stay one group per start line counted by the records that have them", async () => {
    const conditional = (line: number, counts: [number, number]) =>
        [
            "ConditionalExpression",
            span(line, 11, 719, 25),
            [
                [span(line, 20, line, 30), counts[0]],
                [span(line + 1, 8, 719, 25), counts[1]],
            ],
        ] as [string, Range, [Range, number][]];
    const four = compiled(
        [],
        [
            conditional(712, [0, 1]),
            conditional(714, [0, 1]),
            conditional(715, [1, 0]),
            conditional(717, [0, 0]),
        ],
    );
    const three = compiled(
        [],
        [
            conditional(712, [0, 1]),
            conditional(715, [1, 0]),
            conditional(717, [0, 0]),
        ],
    );
    for (const scripts of bothOrders(four, three)) {
        const measured = union({ browser: { [name]: scripts } });
        expect(await branchLines(measured.coverage)).toEqual([
            "BRDA:712,0,0,0",
            "BRDA:712,0,1,2",
            "BRDA:714,1,0,0",
            "BRDA:714,1,1,1",
            "BRDA:715,2,0,2",
            "BRDA:715,2,1,0",
            "BRDA:717,3,0,0",
            "BRDA:717,3,1,0",
            "BRF:8",
            "BRH:3",
        ]);
        expect(measured.statistics).toEqual(statistics({}));
    }
});

test("a taken arm of sibling conditions sharing an end is reported only on the line of the group that took it", async () => {
    const conditional = (line: number, counts: [number, number]) =>
        [
            "ConditionalExpression",
            span(line, 11, 6, 0),
            [
                [span(line, 40, line, 63), counts[0]],
                [span(line + 1, 0, 6, 0), counts[1]],
            ],
        ] as [string, Range, [Range, number][]];
    const client = compiled(
        [],
        [conditional(2, [1, 0]), conditional(3, [0, 0])],
    );
    const node = compiled([], [conditional(2, [0, 1]), conditional(4, [1, 0])]);
    const edge = compiled([], [conditional(2, [0, 0])]);
    for (const scripts of bothOrders(client, node)) {
        const measured = union({
            browser: { [name]: scripts },
            baseline: { [name]: { edge } },
        });
        expect(await branchLines(measured.coverage)).toEqual([
            "BRDA:2,0,0,1",
            "BRDA:2,0,1,1",
            "BRDA:3,1,0,0",
            "BRDA:3,1,1,0",
            "BRDA:4,2,0,1",
            "BRDA:4,2,1,0",
            "BRF:6",
            "BRH:3",
        ]);
        expect(measured.statistics).toEqual(statistics({}));
    }
});

test("arms of one group sharing an end unite only on equal locations", () => {
    const logical = (arms: [number, number][]) =>
        compiled(
            [],
            [
                [
                    "LogicalExpression",
                    span(5, 5, 5, 20),
                    arms.map(([start, count]) => [
                        span(5, start, 5, 20),
                        count,
                    ]),
                ],
            ],
        );
    for (const scripts of bothOrders(
        logical([
            [5, 1],
            [10, 0],
            [15, 0],
        ]),
        logical([
            [5, 1],
            [15, 4],
        ]),
    )) {
        const measured = union({ browser: { [name]: scripts } });
        expect(measured.coverage.b).toEqual({ 0: [2, 0, 4] });
        expect(
            measured.coverage.branchMap[0]!.locations!.map(
                (location) => location.start!.column,
            ),
        ).toEqual([5, 10, 15]);
        expect(measured.statistics).toEqual(statistics({ lackedArms: 1 }));
    }
});

test("groups of another type with one start line and end in another record stay two groups", () => {
    const group = (type: string) =>
        compiled(
            [],
            [
                [
                    type,
                    span(3, 0, 6, 1),
                    [
                        [span(4, 4, 4, 20), 1],
                        [span(5, 4, 6, 1), 0],
                    ],
                ],
            ],
        );
    for (const scripts of bothOrders(
        group("IfStatement"),
        group("ConditionalExpression"),
    )) {
        const measured = union({ browser: { [name]: scripts } });
        expect(measured.coverage.b).toEqual({ 0: [1, 0], 1: [1, 0] });
        expect(measured.statistics).toEqual(statistics({}));
    }
});

test("lines are the union of the baseline and every measured record", () => {
    const baseline: ScriptRecords = {
        [name]: {
            [name]: file(name, [
                [span(1, 0, 1, 9), 0],
                [span(2, 0, 2, 9), 0],
                [span(3, 0, 3, 9), 0],
            ]),
        },
    };
    const combined = united({
        browser: { [name]: { a: file(name, [[span(1, 0, 1, 9), 3]], [3]) } },
        server: { [name]: { b: file(name, [[span(2, 0, 2, 9), 1]], [1]) } },
        baseline,
    });
    expect(lineHits(combined)).toEqual({ 1: 3, 2: 1, 3: 0 });
    const functionsOnly = united({
        browser: { [name]: { a: file(name, [], [1]) } },
        baseline,
    });
    expect(lineHits(functionsOnly)).toEqual({ 1: 0, 2: 0, 3: 0 });
    expect(functionsOnly.f).toEqual({ 0: 1 });
});

const chunk =
    "globalThis.layout = 1;\nglobalThis.shared = 1;\nglobalThis.outside = 1;\n//# sourceMappingURL=page.js.map\n";
const authored = {
    "src/app/layout.tsx": "\u{FEFF}export const layout = 1;\n",
    "src/app/page.tsx": "export const page = 1;\n",
    "src/lib/shared.ts": "export const shared = 1;\n",
    "src/lib/unmapped.ts": "export const unmapped = 1;\n",
    "src/lib/types.ts": "export type Shape = { id: number };\n",
    "coverage-floor.json": '{ "lines": 0, "branches": 0, "functions": 0 }',
};

function serverBuild(web: string): string {
    const chunkDir = path.join(serverOutput(), "chunks", "ssr");
    mkdirSync(chunkDir, { recursive: true });
    writeFileSync(path.join(chunkDir, "page.js"), chunk);
    writeFileSync(path.join(chunkDir, "plain.js"), "globalThis.plain = 1;\n");
    writeFileSync(
        path.join(chunkDir, "page.js.map"),
        JSON.stringify({
            version: 3,
            sources: [
                "../../../../src/app/layout.tsx",
                "../../../../src/lib/shared.ts",
                "../../../../src/lib/unmapped.ts",
                "../../../../../src/app/page.tsx",
            ],
            sourcesContent: [
                authored["src/app/layout.tsx"].slice(1),
                authored["src/lib/shared.ts"],
                authored["src/lib/unmapped.ts"],
                authored["src/app/page.tsx"],
            ],
            names: [],
            mappings: "AAAA;ACAA;AEAA",
        }),
    );
    const snapshot = path.join(web, "coverage", "v8", "coverage-7-1-0.json");
    mkdirSync(path.dirname(snapshot), { recursive: true });
    writeFileSync(
        snapshot,
        JSON.stringify({
            result: [
                ["page.js", chunk],
                ["plain.js", "globalThis.plain = 1;\n"],
            ]
                .map(([script, text], index) => ({
                    scriptId: String(index + 1),
                    url: pathToFileURL(path.join(chunkDir, script!)).href,
                    functions: wholeScript(text!),
                }))
                .concat({
                    scriptId: "9",
                    url: pathToFileURL(
                        path.resolve("node_modules/next/dist/server/next.js"),
                    ).href,
                    functions: wholeScript("x"),
                }),
        }),
    );
    return snapshot;
}

const lineDirective = (map: string) => `//# sourceMappingURL=${map}\n`;

function browserScript(
    script: string,
    text: string,
    map: object,
    count = 1,
    directive = lineDirective,
): { url: string; source: string; functions: ReturnType<typeof wholeScript> } {
    const directory = path.join(distDir(), "static", "chunks");
    mkdirSync(directory, { recursive: true });
    const source = `${text}${directive(`${script}.js.map`)}`;
    writeFileSync(path.join(directory, `${script}.js`), source);
    writeFileSync(
        path.join(directory, `${script}.js.map`),
        JSON.stringify({ version: 3, names: [], ...map }),
    );
    return {
        url: `${coverageOrigin}/_next/static/chunks/${script}.js`,
        source,
        functions: wholeScript(source, count),
    };
}

async function logged(run: () => Promise<void>): Promise<string[]> {
    const lines: string[] = [];
    const log = console.log;
    console.log = (...parts: unknown[]) => void lines.push(parts.join(" "));
    try {
        await run();
    } finally {
        console.log = log;
    }
    return lines;
}

async function quietly(run: () => Promise<void>): Promise<void> {
    await logged(run);
}

const sharedScript = (
    text = authored["src/lib/shared.ts"],
    generated = "globalThis.shared = 1;\n",
) =>
    browserScript("shared", generated, {
        sources: ["turbopack:///[project]/src/lib/shared.ts"],
        sourcesContent: [text],
        mappings: "AAAA",
    });

test("the report adds each side's mapped execution and keeps the baseline for what no mapping ran", async () => {
    await inCheckout(authored, async (web) => {
        await ingestServerSnapshot(serverBuild(web));
        await addBrowserCoverage([sharedScript()]);
        await quietly(() => new CoverageReporter().onEnd());
        const records = lcovRecords(readFileSync("coverage/lcov.info", "utf8"));
        expect([...records.keys()].sort(byCodeUnit)).toEqual([
            "web/src/app/layout.tsx",
            "web/src/app/page.tsx",
            "web/src/lib/shared.ts",
            "web/src/lib/types.ts",
            "web/src/lib/unmapped.ts",
        ]);
        expect(records.get("web/src/app/layout.tsx")).toMatch(/^DA:1,1$/m);
        expect(records.get("web/src/lib/shared.ts")).toMatch(/^DA:1,2$/m);
        for (const idle of ["web/src/app/page.tsx", "web/src/lib/unmapped.ts"])
            expect(records.get(idle)).toMatch(/^DA:1,0\nLF:1\nLH:0$/m);
        expect(records.get("web/src/lib/types.ts")).not.toMatch(/^DA:/m);
        expect(records.get("web/src/lib/types.ts")).toMatch(/^LF:0$/m);
    });
});

const coverageIdentity = { sha: "a".repeat(40), runId: "711" };

async function withSummary(
    variables: Record<string, string>,
    run: (summary: string) => Promise<void> | void,
): Promise<void> {
    await inCheckout({}, async (web) => {
        const summary = path.join(web, "job-summary.md");
        const environment = { ...variables, GITHUB_STEP_SUMMARY: summary };
        const previous = Object.keys(environment).map(
            (name) => [name, process.env[name]] as const,
        );
        Object.assign(process.env, environment);
        try {
            await run(summary);
        } finally {
            for (const [name, value] of previous) {
                if (value === undefined) delete process.env[name];
                else process.env[name] = value;
            }
        }
    });
}

function failedExecution(
    message: string,
    step?: { category: string; title: string },
): TestResult {
    const stack = `${message}\n    at browser scenario`;
    const error = { message, stack: `Error: ${stack}` };
    return {
        status: "failed",
        retry: 0,
        errors: [error],
        error,
        attachments: [{ name: "trace", path: "trace.zip" }],
        steps: step ? [{ ...step, error: { message, stack }, steps: [] }] : [],
    } as unknown as TestResult;
}

function observedCase(
    file: string,
    id: string,
    title: string,
    outcome: "unexpected" | "flaky",
    results: TestResult[],
): TestCase {
    return {
        id,
        title,
        expectedStatus: "passed",
        location: { file: path.resolve(file), line: 3, column: 1 },
        titlePath: () => ["", "chromium", file, title],
        outcome: () => outcome,
        results,
    } as unknown as TestCase;
}

async function reportFailedCases(
    reporters: Reporter[],
    cases: TestCase[],
    config: Partial<FullConfig> = {},
): Promise<void> {
    const observed = { rootDir: process.cwd(), ...config } as FullConfig;
    const suite = { allTests: () => cases } as unknown as Suite;
    for (const reporter of reporters) {
        reporter.onBegin?.(observed, suite);
        await reporter.onEnd?.({
            status: "failed",
            startTime: new Date(0),
            duration: 1,
        });
    }
}

test("a web part failure summary preserves the case, observed phase and first line", async () => {
    await withSummary({ GITHUB_RUN_ATTEMPT: "3" }, async (summary) => {
        const part = { ...coverageIdentity, index: 1, count: 2 };
        const failure = failedExecution(
            "\u001b[31mUnsafe <b> | `detail`\u001b[0m\r\nSecond line",
            { category: "hook", title: "beforeEach" },
        );
        await reportFailedCases(
            [new FailureReporter({ part })],
            [
                observedCase(
                    "tests/sample.spec.ts",
                    "case-1",
                    "example <web>",
                    "unexpected",
                    [failure],
                ),
            ],
        );

        const report = readFileSync(summary, "utf8");
        expect(report).toContain("Failed tests (1):");
        expect(report).toContain("case-1");
        expect(report).toContain("tests/sample.spec.ts");
        expect(report).toContain("example &lt;web&gt;");
        expect(report).toContain(
            "(beforeEach) [hook]: Unsafe &lt;b&gt; &#124; &#96;detail&#96;",
        );
        expect(report).not.toContain("\u001b");
        expect(report).not.toContain("Second line");
        expect(report).toContain("playwright-results-web-1-3");
    });
});

test("a web part failure summary counts a flaky retry once", async () => {
    await withSummary(
        {
            CI: "true",
            GITHUB_RUN_ATTEMPT: "2",
            PLAYWRIGHT_ACCEPT_PASS_ON_RETRY: "",
        },
        async (summary) => {
            const part = { ...coverageIdentity, index: 2, count: 2 };
            await reportFailedCases(
                [new FailureReporter({ part })],
                [
                    observedCase(
                        "tests/retry.spec.ts",
                        "flaky-case",
                        "passes on retry",
                        "flaky",
                        [
                            failedExecution("First attempt failed"),
                            {
                                status: "passed",
                                retry: 1,
                                errors: [],
                                steps: [],
                                attachments: [],
                            } as unknown as TestResult,
                        ],
                    ),
                ],
                { failOnFlakyTests: true },
            );

            const report = readFileSync(summary, "utf8");
            expect(report).toContain("Failed tests (1):");
            expect(report).toContain("flaky-case");
            expect(report.match(/First attempt failed/gu)).toHaveLength(1);
            expect(report).toContain("[test]: First attempt failed");
            expect(report).toContain("playwright-results-web-2-2");
        },
    );
});

for (const [shard, label] of [
    [{ current: 2, total: 3 }, "Web part 2/3"],
    [null, "Web part 1/1"],
] as const) {
    test(`a failure reporter named on the command line reports ${label}`, async () => {
        await withSummary({ GITHUB_RUN_ATTEMPT: "1" }, async (summary) => {
            await reportFailedCases(
                [new FailureReporter({})],
                [
                    observedCase(
                        "tests/sample.spec.ts",
                        "case-1",
                        "example",
                        "unexpected",
                        [failedExecution("Wrong total")],
                    ),
                ],
                { shard: shard && { ...shard } },
            );

            const report = readFileSync(summary, "utf8");
            expect(report).toContain(`### ${label}`);
            expect(report).toContain("[test]: Wrong total");
        });
    });
}

test("a web part failure summary keeps the cleanup error from an interrupted retry", async () => {
    await withSummary({}, async (summary) => {
        const cleanup = failedExecution("Cleanup failed", {
            category: "hook",
            title: "afterEach",
        });
        const interrupted = {
            status: "interrupted",
            retry: 1,
            errors: [],
            attachments: [],
            steps: [],
        } as unknown as TestResult;
        const cases = [
            observedCase(
                "tests/retry.spec.ts",
                "cleanup-case",
                "cleanup",
                "unexpected",
                [
                    failedExecution("First attempt failed"),
                    { ...cleanup, status: "interrupted", retry: 1 },
                ],
            ),
            observedCase(
                "tests/retry.spec.ts",
                "interrupted-case",
                "interrupted",
                "unexpected",
                [failedExecution("First attempt also failed"), interrupted],
            ),
        ];
        await reportFailedCases(
            [new FailureReporter({ part: { index: 1, count: 2 } })],
            cases,
        );

        const report = readFileSync(summary, "utf8");
        expect(report).toContain("Failed tests (2):");
        expect(report).toContain(
            "cleanup (attempt 1) [test]: First attempt failed",
        );
        expect(report).toContain(
            "cleanup (attempt 2) (afterEach) [hook]: Cleanup failed",
        );
        expect(report).toContain(
            "interrupted (attempt 1) [test]: First attempt also failed",
        );
        expect(report).not.toContain("interrupted (attempt 2)");
    });
});

test("the browser failure summary identifies the inner case, outer scenario and attempt", async () => {
    const scenario =
        "tests/e2e/test_language_spec.py::test_the_account_language_follows_the_member_to_another_browser";
    await withSummary(
        {
            BROWSER_ORIGIN: "http://127.0.0.1:1111",
            BROWSER_WEB_PORT: "3456",
            BROWSER_OUTPUT_DIR: "integration-results/that-invocation",
            GITHUB_RUN_ATTEMPT: "4",
            PYTEST_CURRENT_TEST: `${scenario} (call)`,
        },
        async (summary) => {
            const { default: importedConfig } =
                await import("../playwright.integration.config");
            const integration =
                (importedConfig as { default?: typeof importedConfig })
                    .default ?? importedConfig;
            expect(integration.outputDir).toBe(
                "integration-results/that-invocation",
            );
            const configured = Array.isArray(integration.reporter)
                ? integration.reporter
                : [];
            const diagnostics = configured.find(([name]) =>
                name.startsWith("./testing/"),
            );
            expect(diagnostics).toBeDefined();
            const [name, options] = diagnostics!;
            type ReporterConstructor = new (options: unknown) => Reporter;
            const { default: importedReporter } = (await import(
                `../${name.slice(2)}`
            )) as {
                default: ReporterConstructor | { default: ReporterConstructor };
            };
            const ReporterClass =
                typeof importedReporter === "function"
                    ? importedReporter
                    : importedReporter.default;
            await reportFailedCases(
                [new ReporterClass(options)],
                [
                    observedCase(
                        "integration/language.spec.ts",
                        "live-case",
                        "language preferences",
                        "unexpected",
                        [
                            failedExecution(
                                "Live language scenario failed\nAdditional detail",
                            ),
                        ],
                    ),
                ],
            );

            const report = readFileSync(summary, "utf8");
            expect(report).toContain("Failed tests (1):");
            expect(report).toContain(
                `${scenario.replaceAll("_", "&#95;")} (call)`,
            );
            expect(report).toContain("live-case");
            expect(report).toContain("integration/language.spec.ts");
            expect(report).toContain("[test]: Live language scenario failed");
            expect(report).not.toContain("Additional detail");
            expect(report).toContain("playwright-results-browser-4");
        },
    );
});

test("a web part failure summary keeps runner errors separate and identifies their worker", async () => {
    await withSummary({ GITHUB_RUN_ATTEMPT: "3" }, (summary) => {
        const reporter = new FailureReporter({ part: { index: 1, count: 2 } });
        reporter.onError({ message: "Coverage reporter failed\nFull stack" });
        reporter.onError(
            { value: "\r\n\u001b[31mWorker <lost>|\u001b[0m\nInternal detail" },
            {
                workerIndex: 5,
                project: { name: "chromium [case]" },
            } as WorkerInfo,
        );
        reporter.onEnd({
            status: "passed",
            startTime: new Date(0),
            duration: 1,
        });

        const report = readFileSync(summary, "utf8");
        expect(report).toContain("Runner errors:");
        expect(report).toContain("Runner error: Coverage reporter failed");
        expect(report).toContain(
            "Runner error (worker 5, chromium &#91;case&#93;): Worker &lt;lost&gt;&#124;",
        );
        expect(report).not.toContain("Failed tests");
        expect(report).not.toContain("Full stack");
        expect(report).not.toContain("Internal detail");
        expect(report).not.toContain("Trace artifact");
    });
});

test("a web part failure summary overflows to the step log with every escaped entry", async () => {
    await withSummary({}, async (summary) => {
        const limit = 1024 * 1024;
        const existing = `Earlier summary\n${"a".repeat(limit - 640)}\n`;
        const message = "ı".repeat(400);
        writeFileSync(summary, existing, "utf8");
        const first = observedCase(
            "tests/sample.spec.ts",
            "case-1",
            "first",
            "unexpected",
            [failedExecution(message)],
        );
        const second = observedCase(
            "tests/sample.spec.ts",
            "case-2",
            "second",
            "unexpected",
            [failedExecution("another `<error>`")],
        );
        const logs = await logged(() =>
            reportFailedCases(
                [new FailureReporter({ part: { index: 1, count: 2 } })],
                [first, second],
            ),
        );

        const report = readFileSync(summary, "utf8");
        const marker = "Playwright failure details for Web part 1/2";
        expect(report.startsWith(existing)).toBe(true);
        expect(Buffer.byteLength(report)).toBeLessThanOrEqual(limit);
        expect(report.slice(existing.length)).toContain(marker);
        expect(report.slice(existing.length)).toContain(
            "2 failed tests, 2 entries",
        );
        expect(logs).toHaveLength(1);
        expect(logs[0]).toContain(marker);
        expect(logs[0]).toContain(
            `case-1 — tests/sample.spec.ts:3 — first [test]: ${message}`,
        );
        expect(logs[0]).toContain(
            "case-2 — tests/sample.spec.ts:3 — second [test]: another &#96;&lt;error&gt;&#96;",
        );
    });
});

test("a test part records coverage below the floor without judging it", async () => {
    await inCheckout(
        {
            ...authored,
            "coverage-floor.json": '{"lines":100,"branches":0,"functions":0}',
        },
        async (web) => {
            await ingestServerSnapshot(serverBuild(web));
            await addBrowserCoverage([sharedScript()]);
            const part = { ...coverageIdentity, index: 1, count: 3 };
            const reporter = new CoverageReporter({ part });
            reporter.onBegin(
                {} as FullConfig,
                {
                    allTests: () => [
                        {
                            id: "test-id",
                            results: [{ status: "passed" }],
                            outcome: () => "expected",
                        },
                    ],
                } as unknown as Suite,
            );
            await quietly(() => reporter.onEnd());
            const evidence = JSON.parse(
                readFileSync("coverage/web-part-1/part.json", "utf8"),
            );
            expect(evidence.identity).toEqual(part);
            expect(evidence.results).toEqual([
                { id: "test-id", outcome: "expected" },
            ]);
            expect(
                Object.keys(evidence.browser["web/src/lib/shared.ts"])[0],
            ).toMatch(/^1\//);
            expect(Object.keys(evidence.server).length).toBeGreaterThan(0);
            expect(Object.keys(evidence.baseline)).toContain(
                "web/src/lib/unmapped.ts",
            );
            expect(existsSync("coverage/lcov.info")).toBe(false);
        },
    );
});

for (const idle of ["browser", "Next server"] as const) {
    test(`a test part refuses to publish when the ${idle} is idle`, async () => {
        await inCheckout(authored, async (web) => {
            if (idle === "browser")
                await ingestServerSnapshot(serverBuild(web));
            else {
                serverBuild(web);
                await addBrowserCoverage([sharedScript()]);
            }
            const part = { ...coverageIdentity, index: 1, count: 2 };
            await expect(
                new CoverageReporter({ part }).onEnd(),
            ).rejects.toThrow(
                `No mapped execution of an authored source in the coverage of: ${idle}`,
            );
            expect(existsSync("coverage/web-part-1/part.json")).toBe(false);
        });
    });
}

const consolePath = "src/pyracast/regions/static/pyracast";
const sampleKey = `${consolePath}/admin-sample.js`;
const sampleText = "globalThis.sample = 1;\n";
const sampleUrl = "http://127.0.0.1:3210/admin-sample.js";

function consoleObservation(url: string, source = sampleText, count = 1) {
    return { url, source, functions: wholeScript(source, count) };
}

function mixedReport(
    consoleFiles: Record<string, string>,
    run: () => Promise<void>,
) {
    return inCheckout({ ...authored, ...consoleFiles }, async (web) => {
        await ingestServerSnapshot(serverBuild(web));
        await addBrowserCoverage([sharedScript()]);
        await run();
    });
}

test("a console script reports hits under its repository path", async () => {
    await mixedReport({ [`../${sampleKey}`]: sampleText }, async () => {
        await addBrowserCoverage([consoleObservation(sampleUrl)]);
        const printed = await logged(() => new CoverageReporter().onEnd());
        const lcov = readFileSync("coverage/lcov.info", "utf8");
        expect(lcovRecords(lcov).get(sampleKey)).toMatch(/^DA:1,1$/m);
        const frontend = lcov
            .split("end_of_record")
            .filter((record) => /^SF:web\/src\//m.test(record))
            .join("end_of_record");
        expect(printed).toContain(
            `Measured frontend coverage: ${JSON.stringify(coverageFigures(frontend))}`,
        );
        expect(printed).toContain(
            'Measured console script coverage: {"lines":100,"branches":0,"functions":0}',
        );
    });
});

test("a console script with an inline source map reports hits for its repository file", async () => {
    const source = `${sampleText}${inlineReference(flatMap("mapped-console.js", sampleText))}\n`;
    await mixedReport({ [`../${sampleKey}`]: source }, async () => {
        await addBrowserCoverage([consoleObservation(sampleUrl, source)]);
        await quietly(() => new CoverageReporter().onEnd());
        const lcov = readFileSync("coverage/lcov.info", "utf8");
        expect(lcovRecords(lcov).get(sampleKey)).toMatch(
            /^DA:1,1\nLF:1\nLH:1$/m,
        );
        expect(lcov).not.toMatch(/^SF:.*mapped-console\.js$/m);
    });
});

test("console hits from different ports share one record when the file starts with a byte order mark", async () => {
    await mixedReport(
        { [`../${sampleKey}`]: `\u{FEFF}${sampleText}` },
        async () => {
            await addBrowserCoverage([consoleObservation(sampleUrl)]);
            await addBrowserCoverage([
                consoleObservation(
                    "http://127.0.0.1:3211/static/%61dmin-sample.js?v=1#script",
                ),
            ]);
            await quietly(() => new CoverageReporter().onEnd());
            const records = readFileSync("coverage/lcov.info", "utf8").split(
                "end_of_record",
            );
            const matching = records.filter((record) =>
                record.split("\n").includes(`SF:${sampleKey}`),
            );
            expect(matching).toHaveLength(1);
            expect(matching[0]).toMatch(/^DA:1,2$/m);
        },
    );
});

test("matching text credits a console file only from its exact name on a separate loopback origin", async () => {
    await mixedReport({ [`../${sampleKey}`]: sampleText }, async () => {
        await addBrowserCoverage(
            [
                "http://127.0.0.1:3210/admin-sample.min.js",
                "http://127.0.0.1:3210/old-admin-sample.js",
                "http://127.0.0.1:3210/Admin-Sample.js",
                "http://localhost:3210/admin-sample.js",
                "https://127.0.0.1:3210/admin-sample.js",
                `${coverageOrigin}/admin-sample.js`,
            ].map((url) => consoleObservation(url)),
        );
        const printed = await logged(() => new CoverageReporter().onEnd());
        expect(
            printed.filter((line) => line.startsWith("Browser script")),
        ).toEqual([]);
        const records = lcovRecords(readFileSync("coverage/lcov.info", "utf8"));
        expect(records.get(sampleKey)).toMatch(/^DA:1,0\nLF:1\nLH:0$/m);
    });
});

test("a foreign console script is listed and receives no credit when it did not run", async () => {
    await mixedReport({ [`../${sampleKey}`]: sampleText }, async () => {
        const cut = sampleText.slice(0, 10);
        await addBrowserCoverage([consoleObservation(sampleUrl, cut, 0)]);
        const printed = await logged(() => new CoverageReporter().onEnd());
        expect(
            printed.filter((line) => line.startsWith("Browser script")),
        ).toEqual([
            `Browser script that is not the repository's console script, not counted: ${JSON.stringify(
                {
                    url: sampleUrl,
                    observed: cut.length,
                    built: sampleText.length,
                    prefix: true,
                    executed: false,
                },
            )}`,
        ]);
        const records = lcovRecords(readFileSync("coverage/lcov.info", "utf8"));
        expect(records.get(sampleKey)).toMatch(/^DA:1,0\nLF:1\nLH:0$/m);
    });
});

test("an executed foreign console script fails the report", async () => {
    await mixedReport({ [`../${sampleKey}`]: sampleText }, async () => {
        await addBrowserCoverage([consoleObservation(sampleUrl, "other();\n")]);
        await expect(
            quietly(() => new CoverageReporter().onEnd()),
        ).rejects.toThrow(
            `Code that is not the repository's console script ran in the browser: ${sampleUrl}`,
        );
    });
});

test("executed foreign build and console scripts are named in the same error", async () => {
    await mixedReport({ [`../${sampleKey}`]: sampleText }, async () => {
        const { url } = sharedScript();
        await addBrowserCoverage([
            consoleObservation(sampleUrl, "other();\n"),
            consoleObservation(url, "other();\n"),
        ]);
        await expect(
            quietly(() => new CoverageReporter().onEnd()),
        ).rejects.toThrow(
            `Code that is not this build's output ran in the browser: ${url}; Code that is not the repository's console script ran in the browser: ${sampleUrl}`,
        );
    });
});

test("an unloaded console script reports its executable lines, functions and branches at zero", async () => {
    const idleKey = `${consolePath}/admin-idle.js`;
    await mixedReport(
        {
            [`../${sampleKey}`]: sampleText,
            [`../${idleKey}`]:
                "function idle(flag) {\n    return flag ? 1 : 0;\n}\nglobalThis.idle = idle;\n",
        },
        async () => {
            await addBrowserCoverage([consoleObservation(sampleUrl)]);
            await quietly(() => new CoverageReporter().onEnd());
            const records = lcovRecords(
                readFileSync("coverage/lcov.info", "utf8"),
            );
            const idle = records.get(idleKey);
            expect(idle).toMatch(/^LH:0$/m);
            expect(idle).toMatch(/^FNF:1$/m);
            expect(idle).toMatch(/^FNH:0$/m);
            expect(idle).toMatch(/^BRF:[1-9]\d*$/m);
            expect(idle).toMatch(/^BRH:0$/m);
            expect(lineRecords(idle).length).toBeGreaterThan(0);
            for (const line of lineRecords(idle))
                expect(line).toMatch(/^DA:\d+,0$/);
        },
    );
});

test("console execution alone cannot satisfy the browser's mapped execution check", async () => {
    await inCheckout(
        { ...authored, [`../${sampleKey}`]: sampleText },
        async (web) => {
            await ingestServerSnapshot(serverBuild(web));
            await addBrowserCoverage([consoleObservation(sampleUrl)]);
            await expect(
                quietly(() => new CoverageReporter().onEnd()),
            ).rejects.toThrow(
                /^No mapped execution of an authored source in the coverage of: browser$/,
            );
        },
    );
});

test("a browser script that is not the build's output is listed and never counted, and fails the report only when it ran", async () => {
    await inCheckout(authored, async (web) => {
        await ingestServerSnapshot(serverBuild(web));
        const ordinary = sharedScript();
        const cut = ordinary.source.slice(0, 10);
        await addBrowserCoverage([
            ordinary,
            { url: ordinary.url, source: cut, functions: wholeScript(cut, 0) },
        ]);
        const printed = await logged(() => new CoverageReporter().onEnd());
        expect(
            lcovRecords(readFileSync("coverage/lcov.info", "utf8")).get(
                "web/src/lib/shared.ts",
            ),
        ).toMatch(/^DA:1,2$/m);
        expect(
            printed.filter((line) => line.startsWith("Browser script")),
        ).toEqual([
            `Browser script that is not this build's output, not counted: ${JSON.stringify(
                {
                    url: ordinary.url,
                    observed: 10,
                    built: ordinary.source.length,
                    prefix: true,
                    executed: false,
                },
            )}`,
        ]);
    });
    await inCheckout(authored, async (web) => {
        await ingestServerSnapshot(serverBuild(web));
        const ordinary = sharedScript();
        const other = "globalThis.other = 1;\n";
        await addBrowserCoverage([ordinary]);
        await addBrowserCoverage([
            { url: ordinary.url, source: other, functions: wholeScript(other) },
        ]);
        await expect(
            quietly(() => new CoverageReporter().onEnd()),
        ).rejects.toThrow(
            `Code that is not this build's output ran in the browser: ${ordinary.url}`,
        );
    });
});

test("a browser script whose text the browser did not give is listed, never counted and never fails the report", async () => {
    await inCheckout(authored, async (web) => {
        await ingestServerSnapshot(serverBuild(web));
        const ordinary = sharedScript();
        await addBrowserCoverage([
            ordinary,
            { url: ordinary.url, functions: wholeScript(ordinary.source) },
        ]);
        const printed = await logged(() => new CoverageReporter().onEnd());
        expect(
            lcovRecords(readFileSync("coverage/lcov.info", "utf8")).get(
                "web/src/lib/shared.ts",
            ),
        ).toMatch(/^DA:1,2$/m);
        expect(
            printed.filter((line) => line.startsWith("Browser script")),
        ).toEqual([
            `Browser script whose text the browser did not give, not counted: ${JSON.stringify(
                {
                    url: ordinary.url,
                    observed: null,
                    built: ordinary.source.length,
                    prefix: false,
                    executed: true,
                },
            )}`,
        ]);
    });
});

test("a report whose only browser execution came from a script that is not the build's output names that script", async () => {
    await inCheckout(authored, async (web) => {
        await ingestServerSnapshot(serverBuild(web));
        const { url } = sharedScript();
        const other = "globalThis.other = 1;\n";
        await addBrowserCoverage([
            { url, source: other, functions: wholeScript(other) },
        ]);
        await expect(
            quietly(() => new CoverageReporter().onEnd()),
        ).rejects.toThrow(
            `Code that is not this build's output ran in the browser: ${url}`,
        );
    });
});

const lateScript = `${coverageOrigin}/_next/static/chunks/late.js`;
const refusedScript = `${coverageOrigin}/_next/static/chunks/refused.js`;
const lateSource = "late();\n";
const lateFunctions = wholeScript(lateSource);

type ScriptLocation = {
    startLine?: number;
    startColumn?: number;
    hasSourceURL?: boolean;
};

function inspectedPage(refusing: string[] = [], scriptSource = lateSource) {
    const parsed: ((
        event: {
            scriptId: string;
            url: string;
        } & ScriptLocation,
    ) => void)[] = [];
    const sent: string[] = [];
    const profile = Promise.withResolvers<{ result: object[] }>();
    const source = Promise.withResolvers<void>();
    const closed = Promise.withResolvers<never>();
    closed.promise.catch(() => undefined);
    let detached = false;
    const refused = () => Promise.reject(new Error("Target closed"));
    const session = {
        on: (_: string, listener: (typeof parsed)[number]) =>
            void parsed.push(listener),
        detach: () => {
            sent.push("detach");
            detached = true;
            closed.reject(new Error("Session closed"));
            return refusing.includes("detach") ? refused() : Promise.resolve();
        },
        send: (method: string, params?: { scriptId: string }) => {
            sent.push(`${method} ${params?.scriptId ?? ""}`.trim());
            if (detached || refusing.includes(method)) return refused();
            if (method === "Profiler.takePreciseCoverage")
                return profile.promise;
            if (method !== "Debugger.getScriptSource")
                return Promise.resolve({});
            return Promise.race([
                source.promise.then(() => {
                    if (params!.scriptId === "2") throw new Error("No script");
                    return { scriptSource };
                }),
                closed.promise,
            ]);
        },
    };
    return {
        session: session as unknown as CDPSession,
        sent,
        source,
        parse: (
            scripts: Record<string, string>,
            locations: Record<string, ScriptLocation> = {},
        ) => {
            for (const [scriptId, url] of Object.entries(scripts))
                for (const listener of parsed)
                    listener({ scriptId, url, ...locations[scriptId] });
        },
        answer: (scripts: Record<string, string>) =>
            profile.resolve({
                result: Object.entries(scripts).map(([scriptId, url]) => ({
                    scriptId,
                    url,
                    functions: wholeScript(scriptSource),
                })),
            }),
    };
}

test("browser capture fetches a known console script and ignores another local file", async () => {
    await inCheckout({ [`../${sampleKey}`]: "late();\n" }, async () => {
        const page = inspectedPage();
        const stop = await startBrowserCoverage(page.session);
        const scripts = { 1: sampleUrl, 3: "http://127.0.0.1:3210/other.js" };
        page.parse(scripts);
        page.answer(scripts);
        page.source.resolve();
        expect(
            page.sent.filter((method) =>
                method.startsWith("Debugger.getScriptSource"),
            ),
        ).toEqual(["Debugger.getScriptSource 1"]);
        expect(await stop()).toEqual([
            { url: sampleUrl, source: "late();\n", functions: lateFunctions },
        ]);
    });
});

test("executed foreign text with a console source URL fails the report", async () => {
    const source = `other();\n//# sourceURL=${sampleUrl}\n`;
    await mixedReport({ [`../${sampleKey}`]: sampleText }, async () => {
        const page = inspectedPage([], source);
        const stop = await startBrowserCoverage(page.session);
        const scripts = { 1: sampleUrl };
        page.parse(scripts, { 1: { hasSourceURL: true } });
        page.answer(scripts);
        page.source.resolve();
        const entries = await stop();
        await addBrowserCoverage(entries);
        await expect(
            quietly(() => new CoverageReporter().onEnd()),
        ).rejects.toThrow(
            `Code that is not the repository's console script ran in the browser: ${sampleUrl}`,
        );
        expect(page.sent).toContain("Debugger.getScriptSource 1");
        expect(entries).toEqual([consoleObservation(sampleUrl, source)]);
    });
});

test("matching console text at nonzero script offsets reports hits for its repository file", async () => {
    await mixedReport({ [`../${sampleKey}`]: sampleText }, async () => {
        const page = inspectedPage([], sampleText);
        const stop = await startBrowserCoverage(page.session);
        const scripts = { 1: sampleUrl };
        page.parse(scripts, { 1: { startLine: 4, startColumn: 7 } });
        page.answer(scripts);
        page.source.resolve();
        const entries = await stop();
        expect(page.sent).toContain("Debugger.getScriptSource 1");
        expect(entries).toEqual([consoleObservation(sampleUrl)]);
        await addBrowserCoverage(entries);
        await quietly(() => new CoverageReporter().onEnd());
        const lcov = readFileSync("coverage/lcov.info", "utf8");
        expect(lcovRecords(lcov).get(sampleKey)).toMatch(/^DA:1,1$/m);
    });
});

test("the real console inventory matches the linted files", async () => {
    const { default: lint } = (await import(
        pathToFileURL(path.resolve("eslint/console-scripts.config.mjs")).href
    )) as {
        default: { files: string[] }[];
    };
    expect(consoleScripts().map(({ key }) => key)).toEqual(
        lint.flatMap(({ files }) => files).sort(byCodeUnit),
    );
});

test("the browser capture returns each script's text the browser answers after the coverage was taken", async () => {
    const page = inspectedPage();
    const stop = await startBrowserCoverage(page.session);
    page.parse({
        1: lateScript,
        2: refusedScript,
        3: "https://example.com/a.js",
    });
    const stopped = stop();
    page.answer({
        1: lateScript,
        2: refusedScript,
        3: "https://example.com/a.js",
        4: "",
    });
    // One turn of the event loop runs every answer the fake has already given.
    await new Promise((resolve) => setImmediate(resolve));
    expect(page.sent).not.toContain("Profiler.stopPreciseCoverage");
    page.source.resolve();
    expect(await stopped).toEqual([
        { url: lateScript, source: "late();\n", functions: lateFunctions },
        { url: refusedScript, source: undefined, functions: lateFunctions },
    ]);
    expect(page.sent).toEqual([
        "Profiler.enable",
        "Profiler.startPreciseCoverage",
        "Debugger.enable",
        "Debugger.setSkipAllPauses",
        "Debugger.getScriptSource 1",
        "Debugger.getScriptSource 2",
        "Profiler.takePreciseCoverage",
        "Profiler.stopPreciseCoverage",
        "detach",
    ]);
});

test("the browser capture keeps the coverage it took when the closing page refuses to stop the profiler or to detach", async () => {
    for (const refusing of ["Profiler.stopPreciseCoverage", "detach"]) {
        const page = inspectedPage([refusing]);
        const stop = await startBrowserCoverage(page.session);
        page.parse({ 1: lateScript });
        page.answer({ 1: lateScript });
        page.source.resolve();
        expect(await stop()).toEqual([
            { url: lateScript, source: "late();\n", functions: lateFunctions },
        ]);
        expect(page.sent.slice(-2)).toEqual([
            "Profiler.stopPreciseCoverage",
            "detach",
        ]);
    }
});

test("only a script's last line is its map directive, so a directive-shaped line in a later template literal credits nothing", async () => {
    const text = "go();\n";
    await inCheckout(
        { "src/lib/go.ts": text, "src/lib/idle.ts": text },
        async () => {
            const map = (source: string) => ({
                sources: [`turbopack:///[project]/src/lib/${source}.ts`],
                sourcesContent: [text],
                mappings: "AAAA",
            });
            browserScript("idle", text, map("idle"));
            const shadowed = browserScript(
                "go",
                text,
                map("go"),
                4,
                (file) =>
                    `${lineDirective(file)}const later = \`\n${lineDirective("idle.js.map")}\`;\n`,
            );
            const last = browserScript(
                "last",
                text,
                map("go"),
                2,
                (file) => `${lineDirective(file)}\n\n`,
            );
            await addBrowserCoverage([shadowed, last]);
            const records = await scriptRecords(browserCoverage());
            expect(Object.keys(records)).toEqual(["web/src/lib/go.ts"]);
            expect(
                Object.keys(records["web/src/lib/go.ts"]!).map(identityUrl),
            ).toEqual([last.url]);
            expect(lineHits(only(records["web/src/lib/go.ts"]))).toEqual({
                1: 2,
            });
        },
    );
});

test("baseline entries require an output file from the converter", async () => {
    await inCheckout(
        { "src/idle.ts": "export const idle = 1;\n" },
        async () => {
            for (const side of ["static", "server"])
                mkdirSync(path.join(distDir(), side), { recursive: true });
            const generate = CoverageReport.prototype.generate;
            CoverageReport.prototype.generate = async function (
                this: CoverageReport,
            ) {
                const result = await generate.call(this);
                rmSync("coverage/baseline/coverage-final.json");
                return result;
            };
            try {
                await expect(
                    baselineRecords(["web/src/idle.ts"]),
                ).rejects.toThrow(
                    "Baseline coverage converter did not write coverage-final.json",
                );
            } finally {
                CoverageReport.prototype.generate = generate;
            }
        },
    );
});

test("the zero baseline comes from the build's own scripts, and the TypeScript transpile only from sources no build script maps", async () => {
    const layout = [
        ...Array.from({ length: 20 }, (_, line) => `// ${line + 1}`),
        "go();",
        "// 22",
        "// 23",
        "wait();",
        "stop();",
        "",
    ].join("\n");
    const idle = "const ready = 1;\nidle();\n";
    await inCheckout(
        {
            ...authored,
            "src/app/layout.tsx": layout,
            "src/lib/idle.ts": idle,
        },
        async (web) => {
            const chunks = path.join(serverOutput(), "chunks", "ssr");
            mkdirSync(chunks, { recursive: true });
            const page = "go();stop();\n//# sourceMappingURL=layout.js.map\n";
            writeFileSync(path.join(chunks, "layout.js"), page);
            writeFileSync(
                path.join(chunks, "layout.js.map"),
                JSON.stringify(
                    flatMap(
                        "../../../../src/app/layout.tsx",
                        layout,
                        "AAoBA,KAIA",
                    ),
                ),
            );
            const snapshot = path.join(
                web,
                "coverage",
                "v8",
                "coverage-7-1-0.json",
            );
            mkdirSync(path.dirname(snapshot), { recursive: true });
            writeFileSync(
                snapshot,
                JSON.stringify({
                    result: [
                        {
                            scriptId: "1",
                            url: pathToFileURL(path.join(chunks, "layout.js"))
                                .href,
                            functions: wholeScript(page),
                        },
                    ],
                }),
            );
            await ingestServerSnapshot(snapshot);
            await addBrowserCoverage([sharedScript()]);
            browserScript("idle", "idle();\n", {
                sources: ["turbopack:///[project]/src/lib/idle.ts"],
                sourcesContent: [idle],
                mappings: "AACA",
            });
            await quietly(() => new CoverageReporter().onEnd());
            const records = lcovRecords(
                readFileSync("coverage/lcov.info", "utf8"),
            );
            expect(lineRecords(records.get("web/src/app/layout.tsx"))).toEqual([
                "DA:21,1",
                "DA:25,1",
            ]);
            expect(lineRecords(records.get("web/src/lib/idle.ts"))).toEqual([
                "DA:2,0",
            ]);
            expect(lineRecords(records.get("web/src/app/page.tsx"))).toEqual([
                "DA:1,0",
            ]);
            expect(records.get("web/src/lib/types.ts")).toMatch(/^LF:0$/m);
        },
    );
});

test("the reporter names every side that maps no execution", async () => {
    await inCheckout(authored, async () => {
        await expect(
            quietly(() => new CoverageReporter().onEnd()),
        ).rejects.toThrow(
            "No mapped execution of an authored source in the coverage of: browser, Next server",
        );
    });
    await inCheckout(authored, async () => {
        await addBrowserCoverage([sharedScript()]);
        await expect(
            quietly(() => new CoverageReporter().onEnd()),
        ).rejects.toThrow(
            "No mapped execution of an authored source in the coverage of: Next server",
        );
    });
});

test("the converter's statement for a source no mapping reaches is removed and a real statement at the line end is kept", async () => {
    for (const text of ["go();\n", "go();"])
        for (const other of ["other();\n", "other();\r"])
            await inCheckout(
                { "src/lib/go.ts": text, "src/lib/other.ts": other },
                async () => {
                    const script = browserScript(
                        "go",
                        "go();\n",
                        {
                            sources: [
                                "turbopack:///[project]/src/lib/go.ts",
                                "turbopack:///[project]/src/lib/other.ts",
                            ],
                            sourcesContent: [text, other],
                            mappings: "AAAA,IAAK",
                        },
                        4,
                    );
                    await addBrowserCoverage([script]);
                    const records = await scriptRecords(browserCoverage());
                    const converted = JSON.parse(
                        readFileSync(
                            "coverage/browser/coverage-final.json",
                            "utf8",
                        ),
                    ) as Record<string, FileCoverage>;
                    const [real, fallback] = ["go", "other"].map(
                        (source) =>
                            Object.entries(converted).find(([key]) =>
                                key.startsWith(`web/src/lib/${source}.ts#`),
                            )![1],
                    );
                    expect(Object.values(real!.statementMap)).toEqual([
                        span(1, 0, 2, 0),
                    ]);
                    expect(Object.values(fallback!.s)).toEqual([1]);
                    const remaining = only(records["web/src/lib/other.ts"]);
                    expect(remaining.s).toEqual({});
                    expect(executed(remaining)).toBe(false);
                    expect(
                        lineHits(only(records["web/src/lib/go.ts"])),
                    ).toEqual({
                        1: 4,
                    });
                },
            );
});

test("a map that places an authored source on a line its text does not have fails preparation", async () => {
    await inCheckout({ "src/lib/go.ts": "go();" }, () => {
        const url = pathToFileURL(
            path.join(serverOutput(), "chunks", "go.js"),
        ).href;
        const source = `go();\n${inlineReference(flatMap("../../../src/lib/go.ts", "go();", "AACA"))}\n`;
        expect(() => preparedEntry({ url, source }, serverMap)).toThrow(
            `Coverage map ${url} of ${url}: it maps web/src/lib/go.ts to line 2`,
        );
    });
});

test("two scripts of one authored source stay two records and add their counts", async () => {
    await inCheckout(
        { "src/lib/shared.ts": authored["src/lib/shared.ts"] },
        async () => {
            const map = {
                sources: ["turbopack:///[project]/src/lib/shared.ts"],
                sourcesContent: [authored["src/lib/shared.ts"]],
                mappings: "AAAA",
            };
            await addBrowserCoverage([
                browserScript("a", "globalThis.shared = 1;\n", map),
                browserScript("b", "globalThis.shared = 1;\n", map, 2),
            ]);
            const records = await scriptRecords(browserCoverage());
            expect(
                Object.keys(records["web/src/lib/shared.ts"]!)
                    .map(identityUrl)
                    .sort(byCodeUnit),
            ).toEqual([
                `${coverageOrigin}/_next/static/chunks/a.js`,
                `${coverageOrigin}/_next/static/chunks/b.js`,
            ]);
            const combined = combineCoverage({
                sources: ["web/src/lib/shared.ts"],
                browser: records,
                server: {},
                baseline: {},
            }).coverage["web/src/lib/shared.ts"]!;
            expect(lineHits(combined)).toEqual({ 1: 3 });
        },
    );
});

test("two compilations of a switch in opposite arm order count each authored arm by what ran, at one script address or two", async () => {
    const lines = [
        "switch (globalThis.x) {",
        "    case 1: globalThis.one = 1; break;",
        "    case 2: globalThis.two = 2; break;",
        "}",
    ];
    const text = `${lines.join("\n")}\n`;
    await inCheckout({ "src/lib/pick.ts": text }, async () => {
        const compilation = (
            order: number[],
            mappings: string,
            url: string,
            idle: string[],
        ) => {
            const generated = order.map((line) => lines[line]!).join("\n");
            const source = `${generated}\n${inlineReference(flatMap("turbopack:///[project]/src/lib/pick.ts", text, mappings))}\n`;
            return preparedEntry(
                {
                    url,
                    source,
                    functions: [
                        {
                            functionName: "",
                            isBlockCoverage: true,
                            ranges: [
                                {
                                    startOffset: 0,
                                    endOffset: source.length,
                                    count: 1,
                                },
                                ...idle.map((arm) => ({
                                    startOffset: generated.indexOf(arm),
                                    endOffset: generated.indexOf(
                                        "\n",
                                        generated.indexOf(arm),
                                    ),
                                    count: 0,
                                })),
                            ],
                        },
                    ],
                },
                serverMap,
            )!;
        };
        const url = (script: string) =>
            `${coverageOrigin}/_next/static/chunks/${script}.js`;
        for (const [first, second] of [
            [url("a"), url("a")],
            [url("a"), url("b")],
            [url("b"), url("a")],
        ])
            for (const reversedFirst of [false, true]) {
                rmSync("coverage", { recursive: true, force: true });
                const forward = compilation(
                    [0, 1, 2, 3],
                    "AAAA;AACA;AACA;AACA",
                    first!,
                    ["case 2"],
                );
                const reversed = compilation(
                    [0, 2, 1, 3],
                    "AAAA;AAEA;AADA;AAEA",
                    second!,
                    ["case 1", "case 2"],
                );
                await new CoverageReport(browserCoverage()).add(
                    reversedFirst ? [reversed, forward] : [forward, reversed],
                );
                const records = await scriptRecords(browserCoverage());
                expect(Object.keys(records[name]!)).toHaveLength(2);
                const combined = united({ browser: records });
                expect(armHits(combined), `${second} ${reversedFirst}`).toEqual(
                    {
                        2: 1,
                        3: 0,
                    },
                );
            }
    });
});

test("byte-identical scripts at one address with maps of different sources keep each source's own record", async () => {
    const text = "globalThis.a = 1;\n";
    await inCheckout(
        { "src/lib/one.ts": text, "src/lib/two.ts": text },
        async () => {
            const url = `${coverageOrigin}/_next/static/chunks/a.js`;
            const source = `${text}//# sourceMappingURL=a.js.map\n`;
            const entry = (source_: string, count: number) =>
                preparedEntry(
                    { url, source, functions: wholeScript(source, count) },
                    () =>
                        JSON.stringify(
                            flatMap(
                                `turbopack:///[project]/src/lib/${source_}.ts`,
                                text,
                            ),
                        ),
                )!;
            await new CoverageReport(browserCoverage()).add([
                entry("one", 1),
                entry("two", 3),
            ]);
            const records = await scriptRecords(browserCoverage());
            expect(lineHits(only(records["web/src/lib/one.ts"]))).toEqual({
                1: 1,
            });
            expect(lineHits(only(records["web/src/lib/two.ts"]))).toEqual({
                1: 3,
            });
        },
    );
});

test("a browser map whose text is not the authored file fails the run in either order", async () => {
    for (const texts of [
        [authored["src/lib/shared.ts"], "export const shared = 2;\n"],
        ["export const shared = 2;\n", authored["src/lib/shared.ts"]],
    ]) {
        await inCheckout(authored, async () => {
            const run = async () => {
                for (const [index, text] of texts.entries())
                    await addBrowserCoverage([
                        sharedScript(text, `globalThis.shared = ${index};\n`),
                    ]);
            };
            await expect(run()).rejects.toThrow(
                "Coverage text for web/src/lib/shared.ts",
            );
        });
    }
});

test("map texts are compared with the authored file without a leading byte order mark", async () => {
    for (const fileBom of ["", "\u{FEFF}"])
        for (const mapBom of ["", "\u{FEFF}"])
            await inCheckout(
                { "src/lib/bom.ts": `${fileBom}export const bom = 1;\n` },
                () => {
                    const entry = (text: string) => ({
                        url: pathToFileURL(
                            path.join(serverOutput(), "chunks", "bom.js"),
                        ).href,
                        source: `bom;\n${inlineReference(flatMap("../../../src/lib/bom.ts", text))}\n`,
                    });
                    const same = `${mapBom}export const bom = 1;\n`;
                    expect(
                        preparedEntry(entry(same), serverMap)?.sourceMap
                            .sourcesContent,
                    ).toEqual([`${same}\n${authoredEnd}`]);
                    expect(() =>
                        preparedEntry(
                            entry(`${mapBom}export const bom = 2;\n`),
                            serverMap,
                        ),
                    ).toThrow("Coverage text for web/src/lib/bom.ts");
                },
            );
});

test("an inline map's relative names resolve against the script, not the report's key form", async () => {
    const text = "export const api = 1;\n";
    await inCheckout(
        {
            "src/lib/api.ts": text,
            ".next/server/chunks/web/src/lib/api.ts": text,
        },
        () => {
            const entry = (source: string) => ({
                url: pathToFileURL(
                    path.join(serverOutput(), "chunks", "page.js"),
                ).href,
                source: `api;\n${inlineReference(flatMap(source, text))}\n`,
            });
            expect(preparedEntry(entry("web/src/lib/api.ts"), serverMap)).toBe(
                undefined,
            );
            const physical = authoredFile(
                pathToFileURL(path.resolve("src/lib/api.ts")).href,
            )!;
            expect(
                preparedEntry(entry("../../../src/lib/api.ts"), serverMap)
                    ?.sourceMap.sources,
            ).toEqual([pathToFileURL(physical).href]);
        },
    );
});

test("an external map's names resolve against the map's own address joined with its relative source root", async () => {
    const text = "export const api = 1;\n";
    await inCheckout({ "src/lib/api.ts": text }, () => {
        const chunks = path.join(serverOutput(), "chunks");
        mkdirSync(path.join(chunks, "maps"), { recursive: true });
        writeFileSync(
            path.join(chunks, "maps", "page.js.map"),
            JSON.stringify({
                ...flatMap("lib/api.ts", text),
                sourceRoot: "../../../../src",
            }),
        );
        const physical = authoredFile(
            pathToFileURL(path.resolve("src/lib/api.ts")).href,
        )!;
        expect(
            preparedEntry(
                {
                    url: pathToFileURL(path.join(chunks, "page.js")).href,
                    source: "api;\n//# sourceMappingURL=maps/page.js.map\n",
                },
                serverMap,
            )?.sourceMap.sources,
        ).toEqual([pathToFileURL(physical).href]);
    });
});

test("only flat maps and line-offset indexes of flat maps are accepted, and the converter never loads another map", async () => {
    const one = "export const one = 1;\n";
    const two = "export const two = 2;\n";
    await inCheckout(
        { "src/lib/one.ts": one, "src/lib/two.ts": two },
        async () => {
            const directory = path.join(serverOutput(), "chunks");
            mkdirSync(directory, { recursive: true });
            const generated = "globalThis.one = 1;\nglobalThis.two = 2;\n";
            const script = (scriptName: string, map: object) => {
                const source = `${generated}//# sourceMappingURL=${scriptName}.js.map\n`;
                writeFileSync(path.join(directory, `${scriptName}.js`), source);
                writeFileSync(
                    path.join(directory, `${scriptName}.js.map`),
                    JSON.stringify(map),
                );
                const url = pathToFileURL(
                    path.join(directory, `${scriptName}.js`),
                ).href;
                return { url, source, mapUrl: `${url}.map` };
            };
            const index = (sections: unknown[]) => ({ version: 3, sections });
            const first = {
                offset: { line: 0, column: 0 },
                map: flatMap("../../../src/lib/one.ts", one),
            };
            const second = {
                offset: { line: 1, column: 0 },
                map: flatMap("turbopack:///[project]/src/lib/two.ts", two),
            };
            for (const [scriptName, map, reason] of [
                [
                    "unmapped",
                    index([
                        first,
                        {
                            ...second,
                            map: { version: 3, sources: [], names: [] },
                        },
                    ]),
                    "a map has no mappings",
                ],
                [
                    "text-column",
                    index([
                        first,
                        { ...second, offset: { line: 1, column: "0" } },
                    ]),
                    "not at the start of a line",
                ],
                [
                    "column",
                    index([
                        first,
                        { ...second, offset: { line: 1, column: 5 } },
                    ]),
                    "not at the start of a line",
                ],
                [
                    "nested",
                    index([
                        first,
                        {
                            offset: { line: 1, column: 0 },
                            map: index([second]),
                        },
                    ]),
                    "nested",
                ],
                ["descending", index([second, first]), "out of order"],
            ] as const) {
                const { url, source, mapUrl } = script(scriptName, map);
                expect(
                    () => preparedEntry({ url, source }, serverMap),
                    scriptName,
                ).toThrow(`Coverage map ${mapUrl} of ${url}: `);
                expect(
                    () => preparedEntry({ url, source }, serverMap),
                    scriptName,
                ).toThrow(reason);
            }
            const unordered = script(
                "unordered",
                flatMap("../../../src/lib/one.ts", one, "IAAA,HAAA"),
            );
            expect(
                preparedEntry(unordered, serverMap)?.sourceMap.mappings,
            ).toBe("CAAA,GAAA");
            const flat = {
                version: 3,
                sources: ["../../../src/lib/one.ts", "../../../src/lib/two.ts"],
                sourcesContent: [one, two],
                names: [],
                mappings: "AAAA;ACAA",
            };
            const prepared = [
                script("index", index([first, second])),
                script("flat", flat),
                {
                    url: pathToFileURL(path.join(directory, "inline.js")).href,
                    source: `${generated}${inlineReference(flat)}\n`,
                },
            ].map(({ url, source }) =>
                preparedEntry({ url, source }, serverMap)!,
            );
            for (const entry of prepared)
                expect(entry.sourceMap.mappings).toBe("AAAA;ACAA");
            const resolved: string[] = [];
            const options: CoverageReportOptions = {
                ...serverCoverage(),
                sourceMapResolver: (url: string) => {
                    resolved.push(url);
                    return Promise.resolve(undefined);
                },
            };
            await new CoverageReport(options).add(
                prepared.map((entry) => ({
                    ...entry,
                    functions: wholeScript(entry.source),
                })),
            );
            expect(resolved).toEqual([]);
            const records = await scriptRecords(serverCoverage());
            for (const source of ["one", "two"])
                expect(
                    Object.values(records[`web/src/lib/${source}.ts`]!).map(
                        lineHits,
                    ),
                ).toEqual([{ 1: 1 }, { 1: 1 }, { 1: 1 }]);
        },
    );
});

test("a block comment directive keeps its script's execution and a script without a directive adds nothing", async () => {
    const text = "go();\n";
    await inCheckout({ "src/lib/go.ts": text }, async () => {
        const map = {
            sources: ["turbopack:///[project]/src/lib/go.ts"],
            sourcesContent: [text],
            mappings: "AAAA",
        };
        const commented = browserScript(
            "go",
            text,
            map,
            2,
            (file) => `/*# sourceMappingURL=${file} */\n`,
        );
        const plain = browserScript("plain", text, map, 1, () => "");
        await addBrowserCoverage([commented, plain]);
        const records = await scriptRecords(browserCoverage());
        expect(Object.keys(records)).toEqual(["web/src/lib/go.ts"]);
        expect(
            Object.keys(records["web/src/lib/go.ts"]!).map(identityUrl),
        ).toEqual([commented.url]);
        expect(lineHits(only(records["web/src/lib/go.ts"]))).toEqual({ 1: 2 });
    });
});

test("build files are read only inside the build's static and server directories", async () => {
    await inCheckout(authored, async (web) => {
        const source = "globalThis.shared = 1;\n";
        writeFileSync(path.join(web, "outside.js"), source);
        mkdirSync(path.join(web, "elsewhere"));
        writeFileSync(path.join(web, "elsewhere", "x.js"), source);
        const staticDirectory = path.join(distDir(), "static");
        mkdirSync(staticDirectory, { recursive: true });
        symlinkSync(
            path.join(web, "elsewhere"),
            path.join(staticDirectory, "linked"),
            "junction",
        );
        for (const script of [
            "..%2F..%2Foutside.js",
            "%2E%2E%5C%2E%2E%5Coutside.js",
            "linked/x.js",
        ]) {
            const url = `${coverageOrigin}/_next/static/${script}`;
            await expect(
                addBrowserCoverage([
                    { url, source, functions: wholeScript(source) },
                ]),
                script,
            ).rejects.toThrow(url);
        }
        const chunks = path.join(serverOutput(), "chunks");
        mkdirSync(chunks, { recursive: true });
        writeFileSync(
            path.join(web, "outside.js.map"),
            JSON.stringify(
                flatMap("src/lib/shared.ts", authored["src/lib/shared.ts"]),
            ),
        );
        const url = pathToFileURL(path.join(chunks, "page.js")).href;
        const page = `${source}//# sourceMappingURL=../../../outside.js.map\n`;
        writeFileSync(path.join(chunks, "page.js"), page);
        expect(() => preparedEntry({ url, source: page }, serverMap)).toThrow(
            `Coverage map ${pathToFileURL(path.join(web, "outside.js.map")).href} of ${url}: `,
        );
    });
});

test("server coverage is read from the one snapshot of the inspected process in this run's directory", async () => {
    await inCheckout(authored, async (web) => {
        const valid = serverBuild(web);
        const directory = path.dirname(valid);
        const server = { pid: 7, threadId: 0 };
        expect(runSnapshot(directory, server)).toBe(valid);
        writeFileSync(path.join(directory, "coverage-8-3-0.json"), "{}");
        writeFileSync(path.join(directory, "coverage-7-3-1.json"), "{}");
        expect(runSnapshot(directory, server)).toBe(valid);
        expect(() =>
            runSnapshot(path.join(directory, "missing"), server),
        ).toThrow("wrote no coverage snapshot");
        expect(() => runSnapshot(valid, server)).toThrow("ENOTDIR");
        const empty = path.join(directory, "coverage-7-2-0.json");
        writeFileSync(empty, JSON.stringify({ result: [] }));
        expect(() => runSnapshot(directory, server)).toThrow(
            "wrote 2 coverage snapshots",
        );
        await expect(ingestServerSnapshot(empty)).rejects.toThrow(
            "No entry of the Next server's coverage snapshot",
        );
        expect(serverProcess({ pid: 7, threadId: 0 })).toEqual(server);
        for (const answer of [
            undefined,
            null,
            { pid: 0, threadId: 0 },
            { pid: 7 },
            { pid: "7", threadId: 0 },
            { pid: 7, threadId: -1 },
            { pid: 7.5, threadId: 0 },
        ])
            expect(() => serverProcess(answer), JSON.stringify(answer)).toThrow(
                "answered no process identity",
            );
    });
});

function listening(port = 0): Promise<Server> {
    const listener = createServer();
    return new Promise((resolve, reject) => {
        listener.once("error", reject);
        listener.listen({ host: "127.0.0.1", port }, () => resolve(listener));
    });
}

const portOf = (listener: Server) => (listener.address() as AddressInfo).port;
const closed = (listener: Server) =>
    new Promise<void>((resolve) => listener.close(() => resolve()));

async function freePort(): Promise<number> {
    const listener = await listening();
    const port = portOf(listener);
    await closed(listener);
    return port;
}

const testing = path.resolve("testing");
const lockModule = path.join(testing, "coverage-lock.mjs");
const serverSettings = pathToFileURL(path.resolve("tests/support/server.ts"));

function wrapperRun(
    web: string,
    args: string[],
    lockPort: number,
    entry = "run-coverage.mjs",
) {
    mkdirSync(path.join(web, "testing"), { recursive: true });
    for (const script of [
        "run-coverage.mjs",
        "coverage-lock.mjs",
        "coverage-shard.ts",
        "combine-parts.mjs",
    ])
        copyFileSync(
            path.join(testing, script),
            path.join(web, "testing", script),
        );
    mkdirSync(path.join(web, "tests", "support"), { recursive: true });
    writeFileSync(
        path.join(web, "tests", "support", "server.ts"),
        `export * from ${JSON.stringify(serverSettings.href)};\nexport const coverageLockPort = ${lockPort};\n`,
    );
    for (const directory of ["coverage", ".next-coverage"]) {
        mkdirSync(path.join(web, directory), { recursive: true });
        writeFileSync(path.join(web, directory, "kept"), "");
    }
    const result = spawnSync(
        process.execPath,
        [path.join(web, "testing", entry), ...args],
        { encoding: "utf8" },
    );
    const kept = ["coverage", ".next-coverage"].every((directory) =>
        existsSync(path.join(web, directory, "kept")),
    );
    return { ...result, kept };
}

test("the coverage wrapper refuses UI mode before it deletes or builds anything", async () => {
    const port = await freePort();
    await inCheckout({}, (web) => {
        for (const args of [
            ["--ui"],
            ["--ui-port=9000"],
            ["tests/a.spec.ts", "--ui"],
        ]) {
            const result = wrapperRun(web, args, port);
            expect(result.status).toBe(2);
            expect(result.stderr).toContain("UI mode");
            expect(result.kept).toBe(true);
        }
    });
});

for (const buildExit of [0, 7]) {
    test(`a test part keeps ${buildExit ? "bundling" : "reporter"} failures visible`, async () => {
        const port = await freePort();
        await inCheckout(
            {
                "node_modules/next/dist/bin/next": `
                    if (${buildExit}) console.error("Missing bundle module");
                    process.exitCode = ${buildExit};`,
                "node_modules/@playwright/test/cli.js": `
                    console.error("Coverage reporter failed while verifying the part");`,
            },
            (web) => {
                const result = wrapperRun(web, ["--shard=1/2"], port);
                expect(result.status).toBe(buildExit || 1);
                if (buildExit) {
                    expect(result.stderr).toContain("Missing bundle module");
                    expect(result.stderr).not.toContain(
                        "Coverage reporter failed",
                    );
                } else {
                    expect(result.stderr).toContain("Coverage reporter failed");
                    expect(result.stderr).toContain(
                        "The coverage reporter did not verify the run.",
                    );
                }
                expect(
                    existsSync(path.join(web, "coverage/web-part-1/part.json")),
                ).toBe(false);
            },
        );
    });
}

test("the coverage wrapper refuses to run while its port is held and leaves no lock behind", async () => {
    await inCheckout({}, async (web) => {
        const holder = await listening();
        const port = portOf(holder);
        try {
            const refused = wrapperRun(web, [], port);
            expect(refused.status).toBe(2);
            expect(refused.stderr).toContain(
                `Port ${port} on 127.0.0.1 is taken: another coverage run on this machine holds it`,
            );
            expect(refused.kept).toBe(true);
            const combine = wrapperRun(
                web,
                ["parts", "--parts=2"],
                port,
                "combine-parts.mjs",
            );
            expect(combine.status).toBe(1);
            expect(combine.stderr).toContain(
                `Another coverage process holds port ${port}`,
            );
            expect(combine.kept).toBe(true);
        } finally {
            await closed(holder);
        }
        const failed = wrapperRun(web, [], port);
        expect(failed.status).toBe(1);
        expect(failed.kept).toBe(false);
        expect(existsSync(path.join(web, "coverage.lock"))).toBe(false);
        await closed(await listening(port));
    });
});

function lockHolder() {
    const child = spawn(
        process.execPath,
        [
            "--input-type=module",
            "-e",
            `import { holdCoverageLock } from ${JSON.stringify(pathToFileURL(lockModule).href)};\nconsole.log("held " + (await holdCoverageLock(0)));\nsetInterval(() => undefined, 1000);`,
        ],
        { stdio: ["ignore", "pipe", "inherit"] },
    );
    const exited = new Promise((resolve) => child.once("exit", resolve));
    const port = new Promise<number>((resolve, reject) => {
        let output = "";
        child.stdout.on("data", (data: Buffer) => {
            output += data.toString();
            const held = /^held (\d+)\r?\n/.exec(output);
            if (held) resolve(Number(held[1]));
        });
        child.once("exit", () => reject(new Error("The lock holder ended")));
    });
    return { child, exited, port };
}

test("the system frees the coverage lock of a process that was killed", async () => {
    const holder = lockHolder();
    try {
        const port = await holder.port;
        await expect(listening(port)).rejects.toThrow("EADDRINUSE");
        holder.child.kill();
        await holder.exited;
        await closed(await listening(port));
    } finally {
        holder.child.kill();
    }
});

test("the coverage lock closes every connection it accepts", async () => {
    const holder = lockHolder();
    try {
        const client = connect({ host: "127.0.0.1", port: await holder.port });
        const hadError = await new Promise<boolean>((resolve, reject) => {
            client.once("close", resolve);
            client.once("error", reject);
        });
        expect(hadError).toBe(false);
    } finally {
        holder.child.kill();
    }
});
