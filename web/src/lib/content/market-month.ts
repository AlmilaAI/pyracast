import { createHash } from "node:crypto";
import { existsSync, readFileSync, statSync } from "node:fs";
import path from "node:path";
import { z } from "zod";
import { marketFile } from "./market-file";
import { systemDirections } from "@/lib/imbalance";
import {
    daysInMonth,
    firstMonth,
    fresh,
    runningMonth,
    type MarketMonth,
    type ServedMarketMonth,
} from "@/lib/market-month";
import {
    imbalanceCalculatorRuleIds,
    kupstCalculatorRuleIds,
    selectRules,
} from "@/lib/market-rules";

const price = z
    .string()
    .regex(/^(0|[1-9]\d{0,5})(\.\d{1,6})?$/)
    .nullable();
const snapshot = z.object({
    version: z.literal(1),
    month: z.string(),
    checked: z.iso.datetime({ offset: true }),
    settled: z.boolean(),
    rows: z.array(z.tuple([price, price, z.enum(systemDirections).nullable()])),
});
const marker = z.object({
    digest: z.string(),
    checked: z.iso.datetime({ offset: true }),
});
const cache = new Map<
    string,
    { stamp: string; digest: string; body: MarketMonth }
>();

function lastCheck(file: string) {
    try {
        return marker.parse(JSON.parse(readFileSync(file, "utf8")));
    } catch {
        return undefined;
    }
}

const basePath = (month: string) =>
    path.join(
        process.env.PYRACAST_MARKET_RULES_DIR ?? "/market-rules",
        `month-${month}`,
    );

const hasFile = (month: string) => existsSync(basePath(month) + ".json");

export function readMarketMonth(
    month: string,
    now = new Date(),
): ServedMarketMonth | null {
    if (
        !/^\d{4}-(0[1-9]|1[0-2])$/.test(month) ||
        month < firstMonth ||
        month > runningMonth(now)
    )
        return null;
    try {
        const register = marketFile();
        if (!register) return null;
        const base = basePath(month);
        const check = lastCheck(base + ".check");
        const file = base + ".json";
        const stat = statSync(file, { bigint: true });
        if (stat.size > 100_000) return null;
        const stamp = [
            base,
            stat.ino,
            stat.mtimeNs,
            stat.size,
            register.stamp,
        ].join(":");
        let cached = cache.get(month);
        if (cached?.stamp !== stamp) {
            const raw = readFileSync(file);
            const { checksum, ...payload } = JSON.parse(raw.toString());
            if (
                createHash("sha256")
                    .update(JSON.stringify(payload))
                    .digest("hex") !== checksum
            )
                return null;
            const data = snapshot.parse(payload);
            if (
                data.month !== month ||
                data.rows.length !== daysInMonth(month) * 24
            )
                return null;
            const rules = selectRules(register.rates, [
                ...imbalanceCalculatorRuleIds,
                ...kupstCalculatorRuleIds,
            ]);
            for (const [code, versions] of Object.entries(rules)) {
                const [first, ...rest] = versions.filter(
                    (row) =>
                        row.validFrom <= month + "-31" &&
                        (!row.validUntil || row.validUntil >= month + "-01"),
                );
                if (first) rules[code] = [first, ...rest];
                else delete rules[code];
            }
            cached = {
                stamp,
                digest: createHash("sha256").update(raw).digest("hex"),
                body: {
                    month,
                    checked: data.checked,
                    rows: data.rows,
                    settled: data.settled,
                    rules,
                },
            };
            cache.set(month, cached);
        }
        // A marker can extend only its own snapshot. A replacement is readable immediately.
        const checked =
            cached.digest === check?.digest
                ? check.checked
                : cached.body.checked;
        if (!fresh(checked, now.getTime())) return null;
        return { ...cached.body, checked, servedAt: now.toISOString() };
    } catch {
        return null;
    }
}

export function monthResponse(month: string, now = new Date()) {
    const headers = { "Cache-Control": "private, no-store" };
    if (
        !/^\d{4}-(0[1-9]|1[0-2])$/.test(month) ||
        month < firstMonth ||
        month > runningMonth(now)
    )
        return new Response(null, { status: 404, headers });
    const data = readMarketMonth(month, now);
    if (!data) {
        const hourAgo = new Date(now.getTime() - 3_600_000);
        // The first refresh of a month writes its file within minutes.
        const begun =
            month === runningMonth(now) && month !== runningMonth(hourAgo);
        return begun && marketFile() && !hasFile(month)
            ? Response.json({ awaited: month }, { status: 404, headers })
            : new Response(null, { status: 503, headers });
    }
    return Response.json(data, { headers });
}
