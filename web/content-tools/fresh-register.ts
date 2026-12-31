import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import path from "node:path";
import { marketRates } from "../src/lib/content/market-file";

export function freshRegister(webDir: string) {
    const read = (name: string) =>
        JSON.parse(
            readFileSync(
                path.resolve(
                    webDir,
                    "../src/pyracast/market_rules/migrations",
                    name,
                ),
                "utf8",
            ),
        );
    const seed = read("TR.json");
    marketRates(seed);
    const decisions: unknown[] = [
        ...seed.decisions,
        ...read("price_limits.json"),
        ...read("grid_fees.json"),
    ];
    const checksum = createHash("sha256")
        .update(JSON.stringify(decisions))
        .digest("hex");
    return { revision: decisions.length, decisions, checksum };
}
