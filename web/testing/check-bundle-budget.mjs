import { readFileSync } from "node:fs";
import path from "node:path";
import { measure } from "./bundle-budget.ts";

const dist = path.resolve(process.env.NEXT_DIST_DIR ?? ".next");
const budget = JSON.parse(readFileSync("bundle-budget.json", "utf8"));
const measured = measure(dist, budget);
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
