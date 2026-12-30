"use client";

import { decimal, energy, energyPrice, percent } from "@/lib/content/figures";
import { imbalanceOfHour } from "@/lib/imbalance";
import { Article } from "../article";
import { Ruler } from "../ruler";
import shared from "../stage.module.css";
import { useCase } from "./case";
import { amountOf, baseOf, lira } from "./texts";

export function Price() {
    const { view, act, opened } = useCase();
    const { settlement, rules, read, priced, seller } = view;
    if ((!priced && !view.needsDirection) || !seller) return null;
    const { dayAheadPrice: ptf, systemMarginalPrice: smf } = read;
    const short = settlement.kind !== "positive";
    // One MWh on the same side, so that the prices stand without a miss too.
    const { pricingCase, basePrice, unitPrice, netLoss } = imbalanceOfHour(
        { ...read, soldMwh: 1, producedMwh: short ? 0 : 2, inGroup: false },
        rules,
    );
    const owed = pricingCase === "positiveLowPrice";
    const settled = owed ? -unitPrice : unitPrice;
    const factor = short ? rules.k : rules.l;
    const base = {
        none: undefined,
        negativeStandard: undefined,
        positiveStandard: undefined,
        negativeCeiling: rules.ceilingStep,
        negativeFloor: rules.lowPriceThreshold,
        positiveLowPrice: rules.lowPriceBase,
    }[pricingCase];
    const ceiling = rules.priceCeiling.value;
    const step = ceiling / 180;
    // Whole steps from zero keep the dragged price round.
    const domain = [-8 * step, 202 * step] as const;
    return (
        <div
            className={shared.sum}
            data-stale={view.stale}
            data-part="price"
            key={opened}
        >
            <div>
                <p>
                    {baseOf(pricingCase, basePrice === ptf)}{" "}
                    {base && <Article rule={base} />}
                    <strong>{energyPrice(basePrice)}</strong>
                </p>
                <Ruler
                    domain={domain}
                    marks={[
                        {
                            id: "ptf",
                            at: ptf,
                            look: "stop",
                            label: {
                                text: `PTF ${decimal(ptf)}`,
                                lane: "above",
                            },
                        },
                    ]}
                    handle={{
                        at: smf,
                        name: "SMF (TL/MWh), sürükleyin",
                        step,
                        label: {
                            text: `SMF ${decimal(smf)}`,
                            lane: "below",
                            strong: true,
                        },
                        valueText: `${energyPrice(smf)}, dengesizlik ${amountOf(view.loss)}`,
                        onChange: (value) =>
                            act({
                                type: "pull",
                                field: "systemMarginalPrice",
                                value: Math.min(ceiling, Math.max(0, value)),
                            }),
                    }}
                />
            </div>
            {priced && (
                <>
                    <div>
                        <p>
                            {short
                                ? "Geri alış fiyatı"
                                : owed
                                  ? "Fazlanın borcu"
                                  : "Fazlaya ödenen fiyat"}{" "}
                            ({short || owed ? "+" : "−"}
                            {percent(factor.value)}) <Article rule={factor} />
                            <strong>
                                {energyPrice(Math.abs(settled))}{" "}
                                {short || owed ? "ödersiniz" : "alırsınız"}
                            </strong>
                        </p>
                        <Ruler
                            domain={domain}
                            spans={[
                                {
                                    id: "lost",
                                    from: Math.min(ptf, settled),
                                    to: Math.max(ptf, settled),
                                    look: "charged",
                                    label: {
                                        text: `${lira(netLoss)} fark`,
                                        lane: "above",
                                        strong: true,
                                    },
                                },
                            ]}
                            marks={[
                                {
                                    id: "sold",
                                    at: ptf,
                                    look: "stop",
                                    label: {
                                        text: `${short ? "Sattınız" : "Satılsaydı"} ${lira(ptf)}`,
                                        lane: "below",
                                    },
                                },
                                {
                                    id: "settled",
                                    at: settled,
                                    look: "stop",
                                    label: {
                                        text: `${short ? "Ödersiniz" : owed ? "Borcunuz" : "Alırsınız"} ${lira(Math.abs(settled))}`,
                                        lane: "low",
                                    },
                                },
                            ]}
                        />
                    </div>
                    {settlement.inGroup && (
                        <div>
                            <p>
                                Grup sınırı ({percent(rules.groupLimit.value)})
                                dışında <Article rule={rules.groupLimit} />
                                <strong>{energy(settlement.billedMwh)}</strong>
                            </p>
                        </div>
                    )}
                    <output className={shared.formula}>
                        <span>{energy(settlement.billedMwh)}</span> ×{" "}
                        <span>{energyPrice(netLoss)}</span> ={" "}
                        <strong>{amountOf(view.loss)}</strong>
                    </output>
                </>
            )}
        </div>
    );
}
