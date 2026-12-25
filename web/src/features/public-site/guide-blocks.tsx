import { ruleOnOrAfter, type MarketRule } from "@/lib/market-rules";
import layout from "./guide.module.css";
import { example, percent, withFigures } from "./figures";
import { plantKinds } from "./kupst";
import { FloorFigure, HourFigure } from "./kupst-figures";
import { KupstBlock, type KupstInputs } from "./kupst-calculator";
import calculator from "./kupst-calculator.tr.json";
import copy from "./kupst-guide.tr.json";
import styles from "./market-page.module.css";
import { RuleSource } from "./rule-source";

type Reference = Pick<MarketRule, "source" | "article">;

function Sources({ references }: { references: Reference[] }) {
    return (
        <details className={styles.sources}>
            <summary>{copy.sources}</summary>
            {references.map((reference) => (
                <RuleSource
                    key={`${reference.source.url}#${reference.article}`}
                    rule={reference}
                />
            ))}
        </details>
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
        <table aria-label={copy.sections.rates.title} className={styles.rates}>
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
                        <td>
                            <span aria-hidden="true">
                                {copy.table.tolerance}
                            </span>
                            {row.tolerance}
                        </td>
                        <td>
                            <span aria-hidden="true">
                                {copy.table.coefficient}
                            </span>
                            {row.coefficient}
                        </td>
                    </tr>
                ))}
            </tbody>
        </table>
    );
}

export type Block =
    | { tag: "sources"; references: Reference[] }
    | { tag: "link"; text: string; href: string }
    | { tag: "text" | "note"; text: string }
    | { tag: "chart"; name: "kupst.hour" | "kupst.floor" | "plan.window" }
    | { tag: "table"; name: "kupst.rates" }
    | { tag: "calc"; title: string; inputs: KupstInputs; folded?: boolean };

export function GuideBlocks({ blocks, day }: { blocks: Block[]; day: string }) {
    const hour = example(day);
    return blocks.map((block, index) => {
        switch (block.tag) {
            case "sources":
                return <Sources key={index} references={block.references} />;
            case "link":
                return (
                    <p key={index}>
                        <a href={block.href}>{block.text}</a>
                    </p>
                );
            case "text":
                return <p key={index}>{withFigures(block.text, day)}</p>;
            case "note":
                return (
                    <p key={index} className={layout.note}>
                        {withFigures(block.text, day)}
                    </p>
                );
            case "table":
                return <RateTable key={index} day={day} />;
            case "chart":
                switch (block.name) {
                    case "kupst.hour":
                        return <HourFigure key={index} {...hour} />;
                    case "kupst.floor":
                        return <FloorFigure key={index} {...hour} />;
                    case "plan.window":
                        return (
                            <div key={index} className={layout.window}>
                                <span>GİP kapanışı</span>
                                <strong>
                                    {withFigures(
                                        "{rule:plan.updateAfterIntradayGate}",
                                        day,
                                    )}
                                </strong>
                                <span>Son güncelleme sınırı</span>
                            </div>
                        );
                }
                break;
            case "calc": {
                const calc = (
                    <KupstBlock
                        key={index}
                        inputs={block.inputs}
                        day={day}
                        title={block.title}
                        folded={block.folded}
                    />
                );
                return block.folded ? (
                    <details key={index} className={layout.compare}>
                        <summary>{block.title}</summary>
                        {calc}
                    </details>
                ) : (
                    calc
                );
            }
        }
    });
}
