import type { ReactNode } from "react";
import {
    deviationDecision,
    ruleOnOrAfter,
    type MarketRule,
} from "@/lib/market-rules";
import { marketPages, publicPath } from "@/lib/public-metadata";
import { ArticlePage } from "./article-page";
import { CheckedOn } from "./checked-on";
import { example, percent, withFigures } from "./figures";
import { plantKinds } from "./kupst";
import { KupstSteps } from "./kupst-steps";
import calculator from "./kupst-calculator.tr.json";
import copy from "./kupst-guide.tr.json";
import styles from "./market-page.module.css";
import { RuleSource } from "./rule-source";

type Reference = Pick<MarketRule, "source" | "article">;

function Sources({ references }: { references: Reference[] }) {
    return (
        <p className={styles.sources}>
            {copy.sources}:{" "}
            {references.map((reference) => (
                <RuleSource key={reference.article} rule={reference} />
            ))}
        </p>
    );
}

function RateTable({ day }: { day: string }) {
    const rate = (id: Parameters<typeof ruleOnOrAfter>[0]) =>
        percent(ruleOnOrAfter(id, day).value);
    const rows = plantKinds.map((kind) => ({
        name: calculator.kinds[kind].name,
        tolerance: rate(`kupst.tolerance.${kind}`),
        coefficient: rate(`kupst.coefficient.${kind}`),
    }));
    const manyFaults = {
        name: withFigures(copy.table.manyFaults, day),
        tolerance: rate("kupst.tolerance.licensed"),
        coefficient: rate("kupst.coefficient.licensedManyFaults"),
    };
    return (
        <table className={styles.rates}>
            <thead>
                <tr>
                    <th scope="col">{copy.table.kind}</th>
                    <th scope="col">{copy.table.tolerance}</th>
                    <th scope="col">{copy.table.coefficient}</th>
                </tr>
            </thead>
            <tbody>
                {rows.toSpliced(1, 0, manyFaults).map((row) => (
                    <tr key={row.name}>
                        <th scope="row">{row.name}</th>
                        <td>{row.tolerance}</td>
                        <td>{row.coefficient}</td>
                    </tr>
                ))}
            </tbody>
        </table>
    );
}

export function KupstGuide({ day }: { day: string }) {
    const { sections } = copy;
    const text = (value: string) => withFigures(value, day);
    const paragraphs = (values: string[]) =>
        values.map((value) => <p key={value}>{text(value)}</p>);
    const planUpdate = ruleOnOrAfter("plan.updateAfterIntradayGate", day);
    const decision = (article: string): Reference => ({
        source: deviationDecision,
        article,
    });
    const section = (
        id: string,
        { title, before, after }: (typeof sections)["example"],
        middle: ReactNode,
        references: Reference[],
    ) => ({
        id,
        title: text(title),
        content: (
            <div className={styles.section}>
                {paragraphs(before)}
                {middle}
                {paragraphs(after)}
                {references.length > 0 && <Sources references={references} />}
            </div>
        ),
    });
    return (
        <ArticlePage
            language="tr"
            page="kupstGuide"
            title={marketPages.kupstGuide.title}
            intro={
                <>
                    <p>{text(copy.intro)}</p>
                    <p className={styles.next}>
                        <a href={publicPath("tr", "kupstCalculator")}>
                            {copy.calculator}
                        </a>
                    </p>
                </>
            }
            dated={<CheckedOn />}
            sections={[
                section(
                    "nasil-hesaplanir",
                    sections.steps,
                    <ol>
                        {sections.steps.list.map((step) => (
                            <li key={step}>{text(step)}</li>
                        ))}
                    </ol>,
                    [
                        decision("madde 1"),
                        ruleOnOrAfter("kupst.priceFloor", day),
                    ],
                ),
                section(
                    "ornek",
                    sections.example,
                    <KupstSteps {...example(day)} />,
                    [],
                ),
                section("oranlar", sections.rates, <RateTable day={day} />, [
                    decision("madde 1/3 ve 2-5"),
                ]),
                section("hangi-plan", sections.plan, null, [
                    planUpdate,
                    { ...planUpdate, article: "Yönetmelik 71/3" },
                ]),
                section("ne-degisiyor", sections.change, null, [
                    decision("geçici madde 1"),
                    ruleOnOrAfter("balancing.quarterHour", day),
                ]),
            ]}
            closing={
                <>
                    <p>{copy.notAdvice}</p>
                    <p>{copy.about}</p>
                </>
            }
        />
    );
}
