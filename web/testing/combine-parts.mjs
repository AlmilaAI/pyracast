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

async function combine(artifacts) {
    if (!artifacts)
        throw new Error("Supply the directory of downloaded web parts");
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
    if (
        pathsOverlap(root, output) ||
        pathsOverlap(realpathSync(root), resolvedOutput)
    )
        throw new Error(
            `The artifact directory overlaps the coverage output directory: ${root} and ${output}`,
        );
    rmSync(output, { recursive: true, force: true });
    mkdirSync(output);
    const env = { ...process.env, COVERAGE_PARTS: root };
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
    await combine(process.argv[2]);
} catch (error) {
    console.error(error);
    process.exitCode = 1;
}
