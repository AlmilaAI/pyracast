import { existsSync, readFileSync } from "node:fs";
import path from "node:path";
import type {
    MarketCode,
    MarketRule,
    MarketRuleBook,
    RuleSource,
} from "../src/lib/market-rules";

type RawRuleVersion = Omit<
    MarketRule,
    "market" | "sourceId" | "source" | "also"
> & {
    source: string;
    also?: readonly { source: string; article: string }[];
};

type RawRuleFile = {
    market: MarketCode;
    sources: Record<string, RuleSource>;
    rules: Record<string, readonly RawRuleVersion[]>;
};

export function loadMarketRegister(cwd = process.cwd()): MarketRuleBook {
    const candidates = [
        path.resolve(cwd, "content", "rules", "TR", "rules.json"),
        path.resolve(cwd, "..", "content", "rules", "TR", "rules.json"),
    ];
    const filePath = candidates.find(existsSync);
    if (!filePath) return {};
    const raw = JSON.parse(readFileSync(filePath, "utf8")) as RawRuleFile;
    const resolved: Record<string, [MarketRule, ...MarketRule[]]> = {};
    for (const [id, versions] of Object.entries(raw.rules)) {
        if (
            /^(?:kupst\.|imbalance\.|balancing\.quarterHour$|yekdem\.solarJ$|market\.price(?:Floor|Ceiling)$)/.test(
                id,
            )
        )
            continue;
        const mapped = versions.map((version): MarketRule => {
            const { source: sourceId, also: rawAlso, ...fields } = version;
            const source = raw.sources[sourceId];
            if (!source) {
                throw new Error(
                    `Rule ${id} references unknown source ${sourceId}`,
                );
            }
            const also = rawAlso?.map((citation) => {
                const cited = raw.sources[citation.source];
                if (!cited) {
                    throw new Error(
                        `Rule ${id} citation references unknown source ${citation.source}`,
                    );
                }
                return {
                    sourceId: citation.source,
                    source: cited,
                    article: citation.article,
                };
            });
            return {
                ...fields,
                market: raw.market,
                sourceId,
                source,
                ...(also ? { also } : {}),
            };
        });
        const [first, ...rest] = mapped;
        if (first) resolved[id] = [first, ...rest];
    }
    return resolved;
}
