import {
    deviationDecision,
    ruleOnOrAfter,
    type MarketRule,
} from "@/lib/market-rules";
import { publicPath } from "@/lib/public-metadata";
import { GuidePage } from "./guide-page";
import type { Block } from "./guide-blocks";
import { withFigures } from "./figures";
import { exampleHour } from "./kupst";
import type { KupstInputs } from "./kupst-calculator";
import calculatorCopy from "./kupst-calculator.tr.json";
import copy from "./kupst-guide.tr.json";

type Reference = Pick<MarketRule, "source" | "article">;
const { sections } = copy;
const inputs: KupstInputs = {
    kind: "kupst",
    plant: "licensed",
    plan: exampleHour.planMwh,
    actual: exampleHour.producedMwh,
    ptf: exampleHour.dayAheadPrice,
    smf: exampleHour.systemMarginalPrice,
};
const text = (text: string): Block => ({ tag: "text", text });

export function KupstGuide({ day }: { day: string }) {
    const intradayGate = ruleOnOrAfter("plan.intradayGateBeforeDelivery", day);
    const planUpdate = ruleOnOrAfter("plan.updateAfterIntradayGate", day);
    const quarterHour = ruleOnOrAfter("balancing.quarterHour", day);
    const decision = (article: string): Reference => ({
        source: deviationDecision,
        article,
    });
    const section = (
        id: string,
        title: string,
        blocks: Block[],
        references: Reference[],
    ) => ({
        id,
        title: withFigures(title, day),
        blocks: [...blocks, { tag: "sources" as const, references }],
    });
    return (
        <GuidePage
            page="kupstGuide"
            day={day}
            answer={[text(copy.intro), { tag: "chart", name: "kupst.hour" }]}
            exercise={{
                id: "hesapla",
                title: copy.calculator,
                blocks: [{ tag: "calc", title: copy.calculator, inputs }],
            }}
            sections={[
                section(
                    "nasil-hesaplanir",
                    sections.calculate.title,
                    [
                        text(copy.definition),
                        ...sections.calculate.before.map(text),
                        { tag: "chart", name: "kupst.floor" },
                        ...sections.calculate.after.map(text),
                    ],
                    [
                        decision("madde 1"),
                        ruleOnOrAfter("kupst.priceFloor", day),
                    ],
                ),
                section(
                    "oranlar",
                    sections.rates.title,
                    [
                        { tag: "table", name: "kupst.rates" },
                        {
                            tag: "calc",
                            title: copy.compare,
                            inputs: { ...inputs, plant: "storage" },
                            folded: true,
                        },
                        ...sections.rates.after.map(text),
                    ],
                    [decision("madde 1/3 ve 2-5, LÜY 5/1 (ç), (d), (e)")],
                ),
                section(
                    "hangi-plan",
                    sections.plan.title,
                    [
                        ...sections.plan.before.map(text),
                        { tag: "chart", name: "plan.window" },
                        ...sections.plan.after.map(text),
                    ],
                    [
                        ...(intradayGate.also ?? []),
                        intradayGate,
                        planUpdate,
                        { ...planUpdate, article: "Yönetmelik 71/3" },
                    ],
                ),
                section(
                    "ne-degisiyor",
                    sections.change.title,
                    [
                        { tag: "note", text: sections.change.note },
                        ...sections.change.after.map(text),
                    ],
                    [
                        decision("geçici madde 1"),
                        ...(quarterHour.also ?? []),
                        quarterHour,
                    ],
                ),
            ]}
            closing={[
                text(calculatorCopy.notAdvice),
                {
                    tag: "link",
                    text: copy.about,
                    href: publicPath("tr", "home"),
                },
            ]}
            next={{
                href: publicPath("tr", "kupstCalculator"),
                question: copy.next,
            }}
        />
    );
}
