import type { ReactNode } from "react";
import { requestBundle } from "@/lib/content/request";
import { money, energy } from "@/lib/content/figures";
import { guidePath, instrumentSlugs } from "@/lib/content/paths";
import { formatDay } from "@/lib/format/time";
import { imbalanceOfHour, imbalanceRules } from "@/lib/imbalance";
import { kupstOfHour, kupstRules, plantKinds } from "@/lib/kupst";
import { kupstCalculatorRuleIds, selectRules } from "@/lib/market-rules";
import type { InstrumentProps } from "@/features/public-site/guide-route";
import imbalance from "@/features/public-site/imbalance-calculator.tr.json";
import { caseFragment } from "../case-fragment";
import { hourlyDays, noon, sampleDay as preferredDay } from "../day-range";
import { GateTrack } from "../gate-track";
import { clock, gatesOf, hourSpan } from "../gates";
import { marketHours, marketSample } from "../market-days";
import { CaseProvider } from "./case";
import { OwnImbalance } from "./imbalance-link";
import { imbalanceFields } from "./model";
import { Plants } from "./plants";
import { Stage } from "./stage";
import { Sum } from "./sum";
import styles from "./page.module.css";

const imbalancePath = guidePath(instrumentSlugs["imbalance-instrument"]);
const kgupPath = guidePath(instrumentSlugs["kgup-instrument"]);

export function KupstFrame({
    ruleData: { rules },
    sampleDay,
    children,
}: InstrumentProps & { children: ReactNode }) {
    return (
        <CaseProvider
            book={selectRules(rules, [
                ...kupstCalculatorRuleIds,
                "market.priceFloor",
                "market.priceCeiling",
            ])}
            day={sampleDay}
            prices={marketHours(sampleDay)}
        >
            {children}
        </CaseProvider>
    );
}

export default function Instrument({ ruleData: { rules } }: InstrumentProps) {
    const { period, source } = marketSample;
    const { title, url } = source;
    return (
        <Stage
            days={Object.fromEntries(
                plantKinds
                    .filter((kind) => rules[`kupst.tolerance.${kind}`])
                    .map((kind) => [
                        kind,
                        hourlyDays(rules, `kupst.tolerance.${kind}`),
                    ]),
            )}
            directions={imbalance.directions}
            source={{ title, url }}
            period={`${formatDay("tr", period.from)} – ${formatDay("tr", period.through)}`}
        />
    );
}

function TwoCharges({ ruleData: { rules } }: InstrumentProps) {
    const day = preferredDay;
    const market = marketHours(day, noon, noon)[0]!;
    const deviation = kupstRules(rules, "licensed", false, day);
    const settlement = imbalanceRules(rules, market.direction, day);
    if (!deviation || !settlement) return null;
    const hour = { ...market, planMwh: 10, producedMwh: 8 };
    const charge = kupstOfHour(hour, deviation);
    const { netLoss } = imbalanceOfHour(
        { ...hour, soldMwh: hour.planMwh, inGroup: false },
        settlement,
    );
    const link = imbalanceFields({
        day,
        picked: market.hour,
        plant: { kind: "licensed", faults: false },
        charge,
        direction: market.direction,
    });
    return (
        <div className={styles.two}>
            <p>
                {formatDay("tr", day)}, {hourSpan(market.hour)}, lisanslı GES,{" "}
                {energy(charge.deviationMwh)} eksik, satış = plan.
            </p>
            <dl>
                <div data-look="imbalance">
                    <dt>Dengesizlik</dt>
                    <dd>{money(netLoss)}</dd>
                </div>
                <div data-look="kupst">
                    <dt>KÜPST</dt>
                    <dd>{money(charge.amount)}</dd>
                </div>
                <div>
                    <dt>Toplam</dt>
                    <dd>{money(netLoss + charge.amount)}</dd>
                </div>
            </dl>
            <a href={imbalancePath + caseFragment(link)}>
                Bu saatin dengesizliğini hesaplayın →
            </a>
            <OwnImbalance path={imbalancePath} />
        </div>
    );
}

async function Until({ day, ruleData: { rules } }: InstrumentProps) {
    const gates = gatesOf(rules, day);
    if (!gates) return null;
    const guide = (await requestBundle()).articles.find(
        ({ meta }) => meta.path === kgupPath,
    );
    const delivery = 13 * 60;
    const sale = delivery - gates.intradayGate;
    return (
        <div className={styles.until}>
            <GateTrack
                from={delivery - 150}
                delivery={delivery}
                now={sale + 10}
                nowLabel={`örnek ${clock(sale + 10)}`}
                gates={[
                    { id: "sale", name: "Gün içi piyasa (GİP)", closes: sale },
                    {
                        id: "plan",
                        name: "Üretim planı (KGÜP)",
                        closes: delivery - gates.planGate,
                    },
                ]}
            />
            {guide && <a href={kgupPath}>Şu anda hangi saat açık? →</a>}
        </div>
    );
}

// Server parts, so that the whole rule book is not sent to the browser.
export const kupstParts = {
    "nasil-hesaplanir": () => <Sum />,
    oranlar: () => <Plants />,
    "iki-kalem": TwoCharges,
    "hangi-plan": Until,
};
