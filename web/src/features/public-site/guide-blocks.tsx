import { Fragment, type ReactNode } from "react";
import type { Block, Inline, SourceRef } from "@/lib/content/blocks";
import {
    inlineToPlain,
    splitFigures,
    withFigures,
    type LocalFigureData,
} from "@/lib/content/figures";
import {
    imbalanceCalculatorReviews,
    kupstCalculatorReviews,
} from "@/lib/content/impact";
import { imbalanceExample } from "@/lib/imbalance";
import { kupstExample, planWindow } from "@/lib/kupst";
import {
    ruleOnOrAfter,
    type Citation,
    type ImbalanceExampleData,
    type KupstExampleData,
    type RuleData,
} from "@/lib/market-rules";
import layout from "./guide.module.css";
import { ImbalanceBlock } from "./imbalance-calculator";
import { ImbalanceHourFigure } from "./imbalance-figures";
import { KupstBlock } from "./kupst-calculator";
import { FloorFigure, HourFigure, PlanWindowFigure } from "./kupst-figures";
import styles from "./market-page.module.css";
import { RuleSource } from "./rule-source";

type RenderCtx = {
    ruleData: RuleData;
    day: string;
    localData?: LocalFigureData;
};

function FigureText({ text, ctx }: { text: string; ctx: RenderCtx }) {
    return splitFigures(text, ctx.ruleData, ctx.day, ctx.localData).map(
        (seg, i) =>
            seg.missing ? (
                <span
                    key={i}
                    className={layout.ruleNotice}
                    data-rule-notice="missing"
                >
                    {seg.text}
                </span>
            ) : (
                <Fragment key={i}>{seg.text}</Fragment>
            ),
    );
}

function InlineRuns({
    runs,
    ctx,
}: {
    runs: readonly Inline[];
    ctx: RenderCtx;
}) {
    return runs.map((run, i) => {
        if (typeof run === "string")
            return <FigureText key={i} text={run} ctx={ctx} />;
        if ("strong" in run)
            return (
                <strong key={i}>
                    <InlineRuns runs={run.strong} ctx={ctx} />
                </strong>
            );
        if ("em" in run)
            return (
                <em key={i}>
                    <InlineRuns runs={run.em} ctx={ctx} />
                </em>
            );
        const external = /^https?:\/\//i.test(run.link.href);
        return (
            <a
                key={i}
                href={run.link.href}
                rel={external ? "noopener noreferrer" : undefined}
            >
                <InlineRuns runs={run.link.children} ctx={ctx} />
            </a>
        );
    });
}

function Sources({
    refs,
    ruleData,
    day,
}: {
    refs: SourceRef[];
    ruleData: RuleData;
    day: string;
}) {
    const citations: Citation[] = [];
    for (const ref of refs) {
        if ("rule" in ref) {
            const found = ruleOnOrAfter(ruleData.rules, ref.rule, day);
            if (!found) continue;
            if (found.also) citations.push(...found.also);
            citations.push({
                sourceId: found.sourceId,
                source: found.source,
                article: found.article,
            });
        } else {
            const source = ruleData.sources[ref.doc];
            if (source)
                citations.push({
                    sourceId: ref.doc,
                    source,
                    article: ref.article,
                });
        }
    }
    const seen = new Set<string>();
    const unique = citations.filter((citation) => {
        const key = `${citation.source.url}#${citation.article}`;
        if (seen.has(key)) return false;
        seen.add(key);
        return true;
    });
    if (unique.length === 0) return null;
    return (
        <details className={styles.sources}>
            <summary>Dayanak</summary>
            {unique.map((citation) => (
                <RuleSource
                    key={`${citation.source.url}#${citation.article}`}
                    rule={citation}
                />
            ))}
        </details>
    );
}

function MarkdownTable({
    headers,
    rows,
    align,
    ctx,
}: {
    headers: Inline[][];
    rows: Inline[][][];
    align?: ("left" | "center" | "right" | null)[];
    ctx: RenderCtx;
}) {
    const labels = headers.map((cell) =>
        inlineToPlain(cell, ctx.ruleData, ctx.day, ctx.localData, false),
    );
    return (
        <table className={styles.rates}>
            <thead>
                <tr>
                    {headers.map((cell, c) => (
                        <th
                            key={c}
                            scope="col"
                            data-align={align?.[c] ?? undefined}
                        >
                            <InlineRuns runs={cell} ctx={ctx} />
                        </th>
                    ))}
                </tr>
            </thead>
            <tbody>
                {rows.map((row, r) => (
                    <tr key={r}>
                        {row.map((cell, c) =>
                            c === 0 ? (
                                <th key={c} scope="row">
                                    <InlineRuns runs={cell} ctx={ctx} />
                                </th>
                            ) : (
                                <td
                                    key={c}
                                    data-align={align?.[c] ?? undefined}
                                >
                                    {labels[c] && (
                                        <span aria-hidden="true">
                                            {labels[c]}
                                        </span>
                                    )}
                                    <InlineRuns runs={cell} ctx={ctx} />
                                </td>
                            ),
                        )}
                    </tr>
                ))}
            </tbody>
        </table>
    );
}

const missingNotice = (key: number) => (
    <p key={key} className={layout.note} data-rule-notice="missing">
        Bu örnek için güncel mevzuat bekleniyor.
    </p>
);

export function GuideBlocks({
    blocks,
    calculations,
    ruleData,
    day,
    localData,
    kupstInput,
    imbalanceInput,
    instrument,
}: {
    blocks: Block[];
    calculations: Record<"kupst" | "imbalance", RuleData>;
    ruleData: RuleData;
    day: string;
    localData?: LocalFigureData;
    kupstInput?: KupstExampleData;
    imbalanceInput?: ImbalanceExampleData;
    instrument?: ReactNode;
}) {
    const ctx: RenderCtx = { ruleData, day, localData };
    return blocks.map((block, index) => {
        switch (block.tag) {
            case "instrument":
                return (
                    <div key={index} data-instrument={block.name}>
                        {instrument}
                    </div>
                );
            case "sources":
                return (
                    <Sources
                        key={index}
                        refs={block.refs}
                        ruleData={ruleData}
                        day={day}
                    />
                );
            case "text":
                return (
                    <p key={index}>
                        <InlineRuns runs={block.content} ctx={ctx} />
                    </p>
                );
            case "note":
                return (
                    <p key={index} className={layout.note}>
                        <FigureText text={block.text} ctx={ctx} />
                    </p>
                );
            case "list": {
                const Tag = block.ordered ? "ol" : "ul";
                return (
                    <Tag key={index}>
                        {block.items.map((item, idx) => (
                            <li key={idx}>
                                <InlineRuns runs={item} ctx={ctx} />
                            </li>
                        ))}
                    </Tag>
                );
            }
            case "table":
                return (
                    <MarkdownTable
                        key={index}
                        headers={block.headers}
                        rows={block.rows}
                        align={block.align}
                        ctx={ctx}
                    />
                );
            case "image":
                return (
                    <figure key={index} className={layout.media}>
                        <picture>
                            <img
                                src={`/content-media/${block.src}`}
                                alt={withFigures(
                                    block.alt,
                                    ruleData,
                                    day,
                                    localData,
                                )}
                                width={block.width}
                                height={block.height}
                                loading="lazy"
                                decoding="async"
                            />
                        </picture>
                        {block.caption && (
                            <figcaption>
                                <FigureText text={block.caption} ctx={ctx} />
                            </figcaption>
                        )}
                    </figure>
                );
            case "chart": {
                if (block.name === "plan.window") {
                    const win = planWindow(ruleData.rules, day);
                    return win ? (
                        <PlanWindowFigure key={index} {...win} />
                    ) : (
                        missingNotice(index)
                    );
                }
                if (block.name === "imbalance.hour") {
                    const ex = imbalanceExample(
                        ruleData.rules,
                        day,
                        imbalanceInput
                            ? {
                                  soldMwh: imbalanceInput.sold,
                                  producedMwh: imbalanceInput.actual,
                                  dayAheadPrice: imbalanceInput.ptf,
                                  systemMarginalPrice: imbalanceInput.smf,
                                  direction: imbalanceInput.direction,
                                  inGroup: imbalanceInput.group === "member",
                              }
                            : undefined,
                    );
                    return ex ? (
                        <ImbalanceHourFigure key={index} {...ex} />
                    ) : (
                        missingNotice(index)
                    );
                }
                const hour = kupstExample(
                    ruleData.rules,
                    day,
                    kupstInput
                        ? {
                              plant: kupstInput.plant,
                              hour: {
                                  planMwh: kupstInput.plan,
                                  producedMwh: kupstInput.actual,
                                  dayAheadPrice: kupstInput.ptf,
                                  systemMarginalPrice: kupstInput.smf,
                              },
                          }
                        : undefined,
                );
                if (!hour) return missingNotice(index);
                return block.name === "kupst.hour" ? (
                    <HourFigure key={index} {...hour} />
                ) : (
                    <FloorFigure key={index} {...hour} />
                );
            }
            case "calc": {
                const title = withFigures(
                    block.title,
                    ruleData,
                    day,
                    localData,
                );
                const calc =
                    block.inputs.kind === "imbalance" ? (
                        <ImbalanceBlock
                            key={index}
                            inputs={block.inputs}
                            ruleData={calculations.imbalance}
                            day={day}
                            title={title}
                            folded={block.folded}
                            reviews={imbalanceCalculatorReviews(ruleData)}
                        />
                    ) : (
                        <KupstBlock
                            key={index}
                            inputs={block.inputs}
                            ruleData={calculations.kupst}
                            day={day}
                            title={title}
                            folded={block.folded}
                            reviews={kupstCalculatorReviews(ruleData)}
                        />
                    );
                return block.folded ? (
                    <details key={index} className={layout.compare}>
                        <summary>{title}</summary>
                        {calc}
                    </details>
                ) : (
                    calc
                );
            }
        }
    });
}
