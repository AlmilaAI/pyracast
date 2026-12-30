import type { ReactNode } from "react";
import { guidePath, instrumentSlugs } from "@/lib/content/paths";
import { requestBundle } from "@/lib/content/request";
import { canPriceImbalance } from "@/lib/imbalance";
import { formatDay, formatShortDay, shiftDay } from "@/lib/format/time";
import {
    gateRuleIds,
    imbalanceRequiredRuleIds,
    imbalanceCalculatorRuleIds,
    kupstCalculatorRuleIds,
    type MarketRuleBook,
} from "@/lib/market-rules";
import type { InstrumentProps } from "@/features/public-site/guide-route";
import { hourlyDays, noon, sampleDay as preferredDay } from "../day-range";
import { deliveryGates } from "../gates";
import type { PriceRow } from "../load-prices";
import { marketHours, marketSample, type MarketHour } from "../market-days";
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

const priceRow = ({
    hour,
    dayAheadPrice,
    systemMarginalPrice,
    direction,
}: MarketHour): PriceRow => [
    hour,
    dayAheadPrice,
    systemMarginalPrice,
    direction,
];

// Rates from one decision share dates, units and citations in the page payload.
function decisionsOf(rules: MarketRuleBook): Decision[] {
    const decisions = new Map<string, Decision>();
    const ids = new Set([
        ...imbalanceCalculatorRuleIds,
        ...kupstCalculatorRuleIds,
    ]);
    for (const id of ids) {
        for (const {
            value,
            appliesTo,
            validFrom,
            validUntil,
            unit,
            sourceId,
            source,
            article,
            ...terms
        } of rules[id] ?? []) {
            const decision: Decision = [
                validFrom,
                {},
                validUntil ?? null,
                unit,
                sourceId,
                source,
                article,
                appliesTo === id ? terms : { ...terms, appliesTo },
            ];
            const key = JSON.stringify(decision);
            const entry = decisions.get(key) ?? decision;
            const [, values] = entry;
            values[id] = value;
            decisions.set(key, entry);
        }
    }
    return [...decisions.values()].sort(([a], [b]) => b.localeCompare(a));
}

// Only the two deadlines are shown here. Re-evaluate at every start and expiry.
function gateChanges(rules: MarketRuleBook) {
    const dates = new Set(
        [gateRuleIds.intradayGate, gateRuleIds.updateAfter].flatMap(
            (id) =>
                rules[id]?.flatMap(({ validFrom, validUntil }) =>
                    validUntil
                        ? [validFrom, shiftDay(validUntil, 1)]
                        : [validFrom],
                ) ?? [],
        ),
    );
    return [...dates]
        .sort((a, b) => b.localeCompare(a))
        .map((from) => ({ from, gates: deliveryGates(rules, from) }));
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
                [...new Set([sampleDay, ...readyDays.map(({ id }) => id)])].map(
                    (day) => [day, marketHours(day).map(priceRow)],
                ),
            )}
        >
            {children}
        </CaseProvider>
    );
}

export default async function Instrument({
    ruleData: { rules },
}: InstrumentProps) {
    const { title, url } = source;
    const guide = (await requestBundle()).articles.find(
        ({ meta }) => meta.path === kgupPath,
    );
    return (
        <Stage
            gateChanges={gateChanges(rules)}
            examples={readyDays.filter(({ id }) =>
                canPriceImbalance(rules, id),
            )}
            days={hourlyDays(rules, imbalanceRequiredRuleIds)}
            source={{ title, url }}
            period={`${formatDay("tr", period.from)} – ${formatDay("tr", period.through)}`}
            kgupPath={guide && kgupPath}
        />
    );
}

// Server parts, so that the whole rule book is not sent to the browser.
export const imbalanceParts = {
    "nasil-hesaplanir": () => <Price />,
    "eksik-fazla": ({ sampleDay }: InstrumentProps) => (
        <Days
            initialDay={sampleDay}
            start={period.from}
            prices={dates.map((day) =>
                priceRow(marketHours(day, noon, noon)[0]!),
            )}
            period={`${formatShortDay("tr", period.from, period.through, "long")} – ${formatDay("tr", period.through)}`}
            hours={marketHours(period.from).map(({ hour }) => hour)}
        />
    ),
    "ne-degisiyor": ({ ruleData: { rules } }: InstrumentProps) => (
        <Years book={rules} />
    ),
};
