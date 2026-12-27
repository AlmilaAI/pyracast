import { readFileSync } from "node:fs";
import path from "node:path";
import {
    gzipBytes,
    measure,
    measureInstrumentAssets,
} from "./bundle-budget.ts";

const dist = path.resolve(process.env.NEXT_DIST_DIR ?? ".next");
const budget = JSON.parse(readFileSync("bundle-budget.json", "utf8"));
const measured = measure(dist, budget);
if (budget.instruments) {
    const instruments = budget.instruments;
    measured.push(
        ...measureInstrumentAssets(dist, instruments, path.resolve("public")),
    );
    const origin = process.argv[2];
    if (origin) {
        for (const route of instruments.routes) {
            const response = await globalThis.fetch(
                new URL(route + "/", origin),
            );
            if (response.status === 404) {
                console.log(`${route} HTML gzip skipped (unpublished)`);
                continue;
            }
            if (!response.ok)
                throw new Error(`${route} returned ${response.status}`);
            measured.push({
                name: `${route} HTML gzip`,
                bytes: gzipBytes(new Uint8Array(await response.arrayBuffer())),
                limit: instruments.htmlGzip,
            });
        }
    }
}
for (const { name, bytes, limit } of measured)
    console.log(`${name}: ${bytes} bytes (limit ${limit})`);
for (const { name, bytes, limit } of measured.filter(
    ({ bytes, limit }) => bytes > limit,
)) {
    console.error(
        `${name} is ${bytes} bytes, over its limit of ${limit}; record a larger size in bundle-budget.json only as a decision.`,
    );
    process.exitCode = 1;
}
