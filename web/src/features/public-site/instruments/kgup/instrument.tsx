import styles from "./page.module.css";
import { money } from "@/lib/content/figures";
import { guidePath, instrumentSlugs } from "@/lib/content/paths";
import { requestBundle } from "@/lib/content/request";
import { formatDay } from "@/lib/format/time";
import { imbalanceOfHour, imbalanceRules } from "@/lib/imbalance";
import { kupstOfHour, kupstRules } from "@/lib/kupst";
import {
    gateRuleIds,
    ruleOnOrAfter,
    type MarketRuleBook,
} from "@/lib/market-rules";
import type { InstrumentProps } from "@/features/public-site/guide-route";
import { caseFragment } from "../case-fragment";
import { clock, hourSpan } from "../gates";
import kit from "../instrument.module.css";
import { marketHours } from "../market-days";
import { StepRows } from "../step-rows";
import { konyaDaylight } from "./daylight";
import { Doors } from "./doors";
import { datedGates } from "./model";
import { Stage } from "./stage";

const missed = { day: "2026-12-10", hour: 12, soldMwh: 10, producedMwh: 8 };

function Cost({ rules }: { rules: MarketRuleBook }) {
    const { day, hour, soldMwh, producedMwh } = missed;
    const market = marketHours(day, hour, hour)[0]!;
    const settlement = imbalanceRules(rules, market.direction, day);
    const deviation = kupstRules(rules, "licensed", false, day);
    if (!settlement || !deviation) return null;
    const sample = { ...market, soldMwh, producedMwh, planMwh: soldMwh };
    const { netLoss } = imbalanceOfHour(
        { ...sample, inGroup: false },
        settlement,
    );
    if (netLoss === null) return null;
    const { amount } = kupstOfHour(sample, deviation);
    const { dayAheadPrice, systemMarginalPrice, direction } = market;
    const imbalance =
        guidePath(instrumentSlugs["imbalance-instrument"]) +
        caseFragment({
            day,
            hour,
            dayAheadPrice,
            systemMarginalPrice,
            plant: "licensed",
            faults: 0,
            direction,
            group: 0,
            linked: 1,
            plan: soldMwh,
            soldMwh,
            producedMwh,
        });
    const kupst =
        guidePath(instrumentSlugs["kupst-instrument"]) +
        caseFragment({
            day,
            hour,
            kind: "licensed",
            faults: 0,
            plan: soldMwh,
            actual: producedMwh,
            ptf: dayAheadPrice,
            smf: systemMarginalPrice,
        });
    return (
        <p className={styles.cost}>
            {formatDay("tr", day)}, {hourSpan(hour)}: düzeltilmeyen{" "}
            {soldMwh - producedMwh} MWh eksik{" "}
            <a href={imbalance}>{money(netLoss)} dengesizlik</a>,{" "}
            <a href={kupst}>{money(amount)} plandan sapma bedeli (KÜPST)</a>{" "}
            tuttu.
        </p>
    );
}

export async function kgupGatesForDay(day: string) {
    const bundle = await requestBundle();
    return datedGates(bundle.ruleData.rules, day, konyaDaylight);
}

export default function Instrument({ day, ruleData }: InstrumentProps) {
    const { rules } = ruleData;
    const gates = datedGates(rules, day, konyaDaylight);
    if (!gates.length) return null;
    return (
        <Stage served={Math.floor(new Date().getTime() / 60_000)} gates={gates}>
            <Cost rules={rules} />
        </Stage>
    );
}

const times = [
    [gateRuleIds.offers, "GÖP teklifi", "GÖP"],
    [gateRuleIds.results, "Kesin fiyat", "GÖP"],
    ["market.dayAheadMaxDelay", "En uzun GÖP gecikmesi", "GÖP"],
    [gateRuleIds.planWithoutAccess, "Sistem erişimi yoksa KGÜP ve EAK", "BYTM"],
    [gateRuleIds.plan, "KGÜP ve EAK", "TPYS"],
    [
        gateRuleIds.instructions,
        "Dengeleme güç piyasası (DGP) talimatları başlar",
        "TEİAŞ",
    ],
    [gateRuleIds.intradayOpen, "GİP açılır", "GİP"],
    [gateRuleIds.intradayGate, "GİP kapanır", "GİP"],
    [gateRuleIds.updateAfter, "Son KGÜP güncellemesi", "TPYS"],
    [gateRuleIds.frozenBeforeDelivery, "Planı kilitleyen talimat", "TEİAŞ"],
] as const;

function spoken(id: (typeof times)[number][0], length: string) {
    switch (id) {
        case gateRuleIds.intradayGate:
            return `Teslimden ${length} önce`;
        case gateRuleIds.updateAfter:
            return `GİP kapanışından ${length} sonra`;
        case gateRuleIds.frozenBeforeDelivery:
            return `Teslimden ${length} öncesine kadar`;
        default:
            return length;
    }
}

function Times({ day, rules }: { day: string; rules: MarketRuleBook }) {
    const rows = times.flatMap(([id, step, system]) => {
        const rule = ruleOnOrAfter(rules, id, day);
        if (!rule) return [];
        const { unit, value, sourceId, also } = rule;
        const length = `${value} dk`;
        return {
            id,
            step: (
                <>
                    {step} <small>{system}</small>
                </>
            ),
            value: unit === "clockMinutes" ? clock(value) : spoken(id, length),
            // The article of the law, where the time itself is EPİAŞ's.
            article: (sourceId.startsWith("epias") && also?.[0]) || rule,
        };
    });
    return (
        <details className={kit.fold}>
            <summary>Bütün saatler ve dayanakları</summary>
            <StepRows label="Türkiye saatiyle piyasa saatleri" rows={rows} />
        </details>
    );
}

function Tomorrow({ day, ruleData: { rules } }: InstrumentProps) {
    const dated = datedGates(rules, day);
    const delay = ruleOnOrAfter(rules, "market.dayAheadMaxDelay", day);
    if (!dated.length) return null;
    return (
        <>
            <Terms ids={["erteleme"]} />
            <Doors
                served={Math.floor(new Date().getTime() / 60_000)}
                dated={dated}
                delay={delay && { minutes: delay.value, from: delay.validFrom }}
            />
            <Times day={day} rules={rules} />
        </>
    );
}

export const kgupParts = {
    yarin: Tomorrow,
    // Terms that a section defines keep an address of their own.
    gip: () => <Terms ids={["kgup", "kudup"]} />,
    dgp: () => <Terms ids={["yal", "yat"]} />,
};

const Terms = ({ ids }: { ids: readonly string[] }) =>
    ids.map((id) => <span key={id} id={id} className={styles.term} />);
