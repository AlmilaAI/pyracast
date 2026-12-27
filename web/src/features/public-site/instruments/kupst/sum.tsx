"use client";

import {
    decimal,
    energy,
    energyPrice,
    money,
    percent,
} from "@/lib/content/figures";
import type { MarketRule } from "@/lib/market-rules";
import copy from "@/features/public-site/kupst-calculator.tr.json";
import { countsConsumption } from "@/features/public-site/kupst-input";
import { Ruler } from "../ruler";
import { useCase } from "./case";
import { chargeWithoutFloor, type View } from "./model";
import styles from "./page.module.css";

function Article({ rule: { source, article } }: { rule: MarketRule }) {
    const [short] = /^madde \S+( \(\p{Ll}\))?/u.exec(article) ?? [article];
    return (
        <a href={source.url} title={article}>
            {short}
        </a>
    );
}

// Plan, tolerance and what lies beyond it, wide enough for the miss.
export function energyDomain({ charge, frame }: View) {
    const { planMwh, producedMwh } = charge;
    if (!planMwh)
        return [Math.min(0, producedMwh), Math.max(1, producedMwh)] as const;
    return [planMwh * (1 - frame.reach), planMwh * (1 + frame.reach)] as const;
}

export function Sum() {
    const { view, act, opened } = useCase();
    const { charge, rules, plant, frame, priced } = view;
    const {
        planMwh,
        producedMwh,
        toleranceMwh,
        beyondToleranceMwh,
        dayAheadPrice,
        systemMarginalPrice,
        price,
        amount,
    } = charge;
    const { priceFloor, tolerance, coefficient } = rules;
    const domain = energyDomain(view);
    const short = producedMwh < planMwh;
    const edge = planMwh + (short ? -toleranceMwh : toleranceMwh);
    const charged = short ? [producedMwh, edge] : [edge, producedMwh];
    const free = short ? [edge, planMwh] : [planMwh, edge];
    const made = countsConsumption(plant.kind) ? "Net üretim" : "Üretim";
    const highest =
        price === priceFloor.value
            ? "taban"
            : price === dayAheadPrice
              ? "PTF"
              : "SMF";
    const noFloor = chargeWithoutFloor(charge, rules);
    return (
        <div
            className={styles.sum}
            data-stale={view.stale}
            data-part="sum"
            key={opened}
        >
            <section>
                <p>
                    Toleransı aşan fark <Article rule={tolerance} />
                    <strong>{energy(beyondToleranceMwh)}</strong>
                </p>
                <Ruler
                    domain={domain}
                    spans={[
                        {
                            id: "band",
                            from: planMwh - toleranceMwh,
                            to: planMwh + toleranceMwh,
                            look: "band",
                        },
                        {
                            id: "charged",
                            from: charged[0]!,
                            to: charged[1]!,
                            look: "charged",
                            label: {
                                text: `${decimal(beyondToleranceMwh)} ücretli`,
                                lane: "above",
                                strong: true,
                            },
                        },
                    ]}
                    marks={[
                        {
                            id: "plan",
                            at: planMwh,
                            look: "plan",
                            label: {
                                text: `Plan ${decimal(planMwh)}`,
                                lane: "high",
                            },
                        },
                        {
                            id: "free",
                            at: (free[0]! + free[1]!) / 2,
                            look: "none",
                            label: {
                                text: `${decimal(toleranceMwh)} serbest (${percent(tolerance.value)})`,
                                lane: "low",
                            },
                        },
                    ]}
                    handle={{
                        at: producedMwh,
                        name: `${made} (MWh), sürükleyin`,
                        step: Number(
                            ((domain[1] - domain[0]) / 80).toPrecision(1),
                        ),
                        label: {
                            text: `${made} ${decimal(producedMwh)}`,
                            lane: "below",
                            strong: true,
                        },
                        valueText: `${energy(producedMwh)}, KÜPST ${money(amount)}`,
                        onChange: (value) =>
                            act({ type: "pull", field: "producedMwh", value }),
                    }}
                />
            </section>
            {priced && (
                <section>
                    <p>
                        En yüksek fiyat: {highest} <Article rule={priceFloor} />
                        <strong>{energyPrice(price)}</strong>
                    </p>
                    <Ruler
                        domain={[0, frame.priceTop]}
                        spans={[
                            {
                                id: "floor-band",
                                from: 0,
                                to: priceFloor.value,
                                look: "band",
                            },
                            {
                                id: "applied",
                                from: 0,
                                to: price,
                                look: "applied",
                            },
                        ]}
                        marks={[
                            {
                                id: "smf",
                                at: systemMarginalPrice,
                                look: "dot",
                                label: {
                                    text: `SMF ${decimal(systemMarginalPrice)}`,
                                    lane: "low",
                                },
                            },
                            {
                                id: "floor",
                                at: priceFloor.value,
                                look: "stop",
                                label: {
                                    text: `Taban ${decimal(priceFloor.value)}`,
                                    lane: "above",
                                    strong: true,
                                },
                            },
                        ]}
                        handle={{
                            at: dayAheadPrice,
                            name: "PTF (TL/MWh), sürükleyin",
                            step: frame.priceTop / 200,
                            label: {
                                text: `PTF ${decimal(dayAheadPrice)}`,
                                lane: "below",
                                strong: true,
                            },
                            valueText: `${energyPrice(dayAheadPrice)}, KÜPST ${money(amount)}`,
                            onChange: (value) =>
                                act({
                                    type: "pull",
                                    field: "dayAheadPrice",
                                    value,
                                }),
                        }}
                    />
                </section>
            )}
            <section>
                <p>
                    {copy.kinds[plant.kind].name} katsayısı{" "}
                    <Article rule={coefficient} />
                    <strong>{percent(coefficient.value)}</strong>
                </p>
            </section>
            {priced && (
                <>
                    <output className={styles.formula}>
                        <span>{energy(beyondToleranceMwh)}</span> ×{" "}
                        <span>{decimal(price)} TL</span> ×{" "}
                        <span>{percent(coefficient.value)}</span> ={" "}
                        <strong>{money(amount)}</strong>
                    </output>
                    <p className={styles.line}>
                        {noFloor < amount && (
                            <>Taban fiyat olmasaydı {money(noFloor)} olurdu.</>
                        )}
                    </p>
                </>
            )}
        </div>
    );
}
