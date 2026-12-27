import type { ReactNode } from "react";
import { instrumentRules } from "@/lib/content/instrument-rules";
import { guidePath, instrumentSlugs } from "@/lib/content/paths";
import { requestBundle } from "@/lib/content/request";
import { formatDay, shiftDay } from "@/lib/format/time";
import { selectRules } from "@/lib/market-rules";
import type { InstrumentProps } from "@/features/public-site/guide-route";
import { marketHours, marketSample } from "../market-days";
import { CaseProvider } from "./case";
import { Days } from "./days";
import { noon } from "./model";
import { Price } from "./price";
import { Stage } from "./stage";
import { Years } from "./years";

const { period, source, dates } = marketSample;
const kgupPath = guidePath(instrumentSlugs["kgup-instrument"]);

export function ImbalanceFrame({
    ruleData: { rules },
    children,
}: InstrumentProps & { children: ReactNode }) {
    return (
        <CaseProvider
            book={selectRules(rules, instrumentRules["imbalance-instrument"])}
            ready={{
                "2026-12-10": marketHours("2026-12-10"),
                "2026-12-13": marketHours("2026-12-13"),
                "2026-12-20": marketHours("2026-12-20"),
            }}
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
            start={rules["market.priceCeiling"]![0].validFrom}
            end={shiftDay(rules["balancing.quarterHour"]![0].validFrom, -1)}
            source={{ title, url }}
            period={`${formatDay("tr", period.from)} – ${formatDay("tr", period.through)}`}
            kgupPath={guide && kgupPath}
        />
    );
}

// Server parts, so that the whole rule book is not sent to the browser.
export const imbalanceParts = {
    "nasil-hesaplanir": () => <Price />,
    "eksik-fazla": () => (
        <Days
            prices={dates.flatMap((day) => marketHours(day, noon, noon))}
            from={period.from}
            through={period.through}
            hours={marketHours(period.from).map(({ hour }) => hour)}
        />
    ),
    "ne-degisiyor": () => <Years />,
};
