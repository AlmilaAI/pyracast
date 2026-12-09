import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, realpathSync, rmSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { coverageLockPort } from "../tests/support/server.ts";
import { holdCoverageLock } from "./coverage-lock.mjs";

function pathsOverlap(first, second) {
    return [path.relative(first, second), path.relative(second, first)].some(
        (relative) =>
            !path.isAbsolute(relative) &&
            relative !== ".." &&
            !relative.startsWith(`..${path.sep}`),
    );
}

function partCount(options) {
    const values = options.filter((option) => option.startsWith("--parts="));
    const count = Number(values[0]?.slice("--parts=".length));
    if (values.length !== options.length || values.length !== 1)
        throw new Error("Supply the part count as --parts=COUNT");
    if (!Number.isSafeInteger(count) || count < 2)
        throw new Error("The part count must be an integer of at least 2");
    return count;
}

async function combine(artifacts, ...options) {
    if (!artifacts)
        throw new Error("Supply the directory of downloaded web parts");
    const count = partCount(options);
    const webRoot = path.resolve(import.meta.dirname, "..");
    if (
        realpathSync(".") === realpathSync(webRoot) &&
        !(await holdCoverageLock(coverageLockPort))
    )
        throw new Error(
            `Another coverage process holds port ${coverageLockPort}`,
        );

    const root = path.resolve(artifacts);
    const output = path.resolve("coverage");
    const resolvedOutput = existsSync(output) ? realpathSync(output) : output;
    // No part uploaded evidence when the download root is absent.
    const resolvedRoot = existsSync(root) ? realpathSync(root) : root;
    if (
        pathsOverlap(root, output) ||
        pathsOverlap(resolvedRoot, resolvedOutput)
    )
        throw new Error(
            `The artifact directory overlaps the coverage output directory: ${root} and ${output}`,
        );
    rmSync(output, { recursive: true, force: true });
    mkdirSync(output);
    const env = {
        ...process.env,
        COVERAGE_PARTS: root,
        COVERAGE_PART_COUNT: String(count),
    };
    delete env.PLAYWRIGHT_COVERAGE;
    delete env.NODE_V8_COVERAGE;
    const reporter = fileURLToPath(
        new URL("./coverage-inventory-reporter.ts", import.meta.url),
    );
    const playwright = path.resolve(
        import.meta.dirname,
        "../node_modules/@playwright/test/cli.js",
    );
    const listed = spawnSync(
        process.execPath,
        [playwright, "test", "--list", `--reporter=${reporter}`],
        { env, stdio: "inherit" },
    );
    if (listed.error) throw listed.error;
    if (listed.status !== 0)
        throw new Error("Could not collect the web test list");
    if (!existsSync("coverage/verified"))
        throw new Error("Web coverage evidence was not verified");
}

try {
    await combine(...process.argv.slice(2));
} catch (error) {
    console.error(error);
    process.exitCode = 1;
}
