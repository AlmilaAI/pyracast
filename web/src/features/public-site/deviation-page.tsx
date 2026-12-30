import type { Language } from "@/i18n/language";
import { readMarketMonth } from "@/lib/content/market-month";
import { deviationPath } from "@/lib/deviation-metadata";
import { plantDay, shiftDay } from "@/lib/format/time";
import type { ServedMarketMonth } from "@/lib/market-month";
import { expected } from "./instruments/deviation/input";
import { exampleValues } from "./instruments/deviation/example";
import { calculate } from "./instruments/deviation/model";
import { Desk } from "./instruments/deviation/desk";
import { SiteShell } from "./site-shell";

function availableMonths(current: string) {
    const list: string[] = [];
    for (
        let m = current;
        m >= "2025-01";
        m = shiftDay(m + "-01", -1).slice(0, 7)
    )
        list.push(m);
    return list;
}

function latestCompleteMonth(
    completed: readonly string[],
    now: Date,
): ServedMarketMonth | null {
    for (const month of completed) {
        const market = readMarketMonth(month, now);
        if (!market) continue;
        const result = calculate(
            market,
            month,
            { kind: "licensed", faults: 0 },
            exampleValues(month),
        );
        if (result.summary.priced === expected(month)) return market;
    }
    return null;
}

export function DeviationPage({ language }: { language: Language }) {
    const now = new Date();
    const current = plantDay("Europe/Istanbul", 0, now).slice(0, 7);
    const months = availableMonths(current);
    const completed = months.slice(1);
    const initialMarket = latestCompleteMonth(completed, now);
    const initialMonth = initialMarket?.month ?? completed[0] ?? current;

    return (
        <>
            <link
                rel="preload"
                href="/solar/dm.woff2"
                as="font"
                type="font/woff2"
                crossOrigin="anonymous"
            />
            <link
                rel="preload"
                href="/solar/nr.woff2"
                as="font"
                type="font/woff2"
                crossOrigin="anonymous"
            />
            <SiteShell
                language={language}
                currentPath={deviationPath[language]}
                page="guide"
                adaptiveSurface={false}
            >
                <link
                    rel="stylesheet"
                    href={
                        "/solar/guides.css?v=" +
                        (process.env.NEXT_PUBLIC_APP_BUILD ?? "dev")
                    }
                    precedence="default"
                />
                <Desk
                    language={language}
                    current={current}
                    initialMonth={initialMonth}
                    months={months}
                    initialMarket={initialMarket}
                />
            </SiteShell>
        </>
    );
}
