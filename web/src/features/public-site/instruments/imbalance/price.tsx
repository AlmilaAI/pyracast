"use client";

import { decimal, energy, energyPrice, percent } from "@/lib/content/figures";
import { imbalanceOfHour } from "@/lib/imbalance";
import { Article } from "../article";
import { Ruler } from "../ruler";
import { priceHandle } from "../money-scale";
import shared from "../stage.module.css";
import { useCase } from "./case";
import { amountOf, baseOf, lira } from "./texts";

// The ruler shows one side; its amount is named only where the two texts disagree on it.
function TextNote({ short, amount }: { short: boolean; amount: boolean }) {
    const { unconfirmed } = useCase().view;
    return (
        amount &&
        unconfirmed[short ? "short" : "long"] && (
            <p>Eşikli metin · kesinleşmedi</p>
        )
    );
}

export function Price() {
    const { view, act, opened } = useCase();
    const { settlement, rules, read, priced, seller } = view;
    if (view.stale || (!priced && !view.needsDirection) || !seller) return null;
    const { dayAheadPrice: ptf, systemMarginalPrice: smf } = read;
    const short = settlement.kind !== "positive";
    // One MWh on the same side, so that the prices stand without a miss too.
    const probe = imbalanceOfHour(
        { ...read, soldMwh: 1, producedMwh: short ? 0 : 2, inGroup: false },
        rules,
    );
    const ready = probe.netLoss !== null && priced;
    const owed = probe.pricingCase === "positiveLowPrice";
    const settled =
        probe.netLoss === null
            ? null
            : owed
              ? -probe.unitPrice
              : probe.unitPrice;
    const factor = short ? rules.k : rules.l;
    const base =
        probe.netLoss === null
            ? undefined
            : {
                  none: undefined,
                  negativeStandard: undefined,
                  positiveStandard: undefined,
                  negativeCeiling: rules.ceilingStep,
                  negativeFloor: rules.lowPriceThreshold,
                  positiveLowPrice: rules.lowPriceBase,
              }[probe.pricingCase];
    const ceiling = rules.balancingPriceCeiling.value;
    const top = Math.max(ceiling, rules.priceCeiling.value, settled ?? ptf);
    const domain = [Math.min(-top / 20, settled ?? ptf), top * 1.05] as const;
    return (
        <div
            className={shared.sum}
            data-stale={view.stale}
            data-part="price"
            key={opened}
        >
            <div>
                <TextNote short={short} amount={ready} />
                {ready && (
                    <p>
                        {baseOf(probe.pricingCase, probe.basePrice === ptf)}{" "}
                        {base && <Article rule={base} />}
                        <strong>{energyPrice(probe.basePrice)}</strong>
                    </p>
                )}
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
                    handle={
                        smf > ceiling
                            ? undefined
                            : {
                                  ...priceHandle(
                                      rules.priceFloor.value,
                                      ceiling,
                                  ),
                                  at: smf,
                                  name: "SMF (TL/MWh), sürükleyin",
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
                                          value,
                                      }),
                              }
                    }
                />
                {smf > ceiling && <p>Dengede SMF = PTF · {energyPrice(smf)}</p>}
            </div>
            {ready && settled !== null && (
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
                                        text: `${lira(probe.netLoss)} fark`,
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
                        <span>{energyPrice(probe.netLoss)}</span> ={" "}
                        <strong>{amountOf(view.loss)}</strong>
                    </output>
                </>
            )}
        </div>
    );
}
