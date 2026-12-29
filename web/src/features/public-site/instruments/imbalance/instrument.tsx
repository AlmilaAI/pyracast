import type { ReactNode } from "react";
import { guidePath, instrumentSlugs } from "@/lib/content/paths";
import { requestBundle } from "@/lib/content/request";
import { canPriceImbalance } from "@/lib/imbalance";
import { formatDay, formatShortDay } from "@/lib/format/time";
import {
    gateRuleIds,
    imbalanceCalculatorRuleIds,
    kupstCalculatorRuleIds,
    type MarketRuleBook,
} from "@/lib/market-rules";
import type { InstrumentProps } from "@/features/public-site/guide-route";
import { hourlyDays, noon, sampleDay as preferredDay } from "../day-range";
import { marketHours, marketSample } from "../market-days";
import { CaseProvider, type Decision } from "./case";
import { Days } from "./days";
import { Price } from "./price";
import { Stage } from "./stage";
import { Years } from "./years";

const readyDays = [
    { id: preferredDay, label: "10 Aralık\neksik pahalı" },
    { id: "2026-12-13", label: "13 Aralık\nfazla pahalı" },
    { id: "2026-12-20", label: "20 Aralık\nfiyat 0 TL" },
] as const;

const { period, source, dates } = marketSample;
const kgupPath = guidePath(instrumentSlugs["kgup-instrument"]);

// Rates from one decision share dates, units and citations in the page payload.
function decisionsOf(rules: MarketRuleBook): Decision[] {
    const decisions = new Map<string, Decision>();
    const ids = new Set([
        ...imbalanceCalculatorRuleIds,
        ...kupstCalculatorRuleIds,
        gateRuleIds.intradayGate,
        gateRuleIds.updateAfter,
    ]);
    for (const id of ids) {
        for (const { value, appliesTo, ...terms } of rules[id] ?? []) {
            const common = appliesTo === id ? terms : { ...terms, appliesTo };
            const key = JSON.stringify(common);
            const decision: Decision = decisions.get(key) ?? {
                common,
                values: {},
            };
            decision.values[id] = value;
            decisions.set(key, decision);
        }
    }
    return [...decisions.values()].sort((a, b) =>
        a.common.validFrom.localeCompare(b.common.validFrom),
    );
}

export function ImbalanceFrame({
    ruleData: { rules },
    sampleDay,
    children,
}: InstrumentProps & { children: ReactNode }) {
    return (
        <CaseProvider
            decisions={decisionsOf(rules)}
            day={sampleDay}
            ready={Object.fromEntries(
                [sampleDay, ...readyDays.map(({ id }) => id)].map((day) => [
                    day,
                    marketHours(day),
                ]),
            )}
        >
            {children}
        </CaseProvider>
    );
}

export default function Instrument({ ruleData: { rules } }: InstrumentProps) {
    const { title, url } = source;
    const guide = requestBundle().articles.find(
        ({ meta }) => meta.path === kgupPath,
    );
    return (
        <Stage
            examples={readyDays.filter(({ id }) =>
                canPriceImbalance(rules, id),
            )}
            days={hourlyDays(rules, "market.priceCeiling")}
            source={{ title, url }}
            period={`${formatDay("tr", period.from)} – ${formatDay("tr", period.through)}`}
            kgupPath={guide && kgupPath}
        />
    );
}

// Server parts, so that the whole rule book is not sent to the browser.
export const imbalanceParts = {
    "nasil-hesaplanir": () => <Price />,
    "eksik-fazla": ({ ruleData: { rules }, sampleDay }: InstrumentProps) => (
        <Days
            initialDay={sampleDay}
            prices={dates.flatMap((day) => marketHours(day, noon, noon))}
            dates={dates.map((day) =>
                canPriceImbalance(rules, day) ? day : null,
            )}
            period={`${formatShortDay("tr", period.from, period.through, "long")} – ${formatDay("tr", period.through)}`}
            hours={marketHours(period.from).map(({ hour }) => hour)}
        />
    ),
    "ne-degisiyor": ({ ruleData: { rules } }: InstrumentProps) => (
        <Years book={rules} />
    ),
};
