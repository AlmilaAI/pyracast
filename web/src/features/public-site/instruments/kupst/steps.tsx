import {
    decimal,
    energy,
    energyPrice,
    money,
    percent,
} from "@/lib/content/figures";
import { type Charge, type KupstRules } from "@/lib/kupst";
import { StepRows } from "../step-rows";

type Calculation = { c: Charge; rules: KupstRules };

export function Steps({ c, rules }: Calculation) {
    const { priceFloor, tolerance, coefficient } = rules;
    return (
        <StepRows
            label="Hesap adımları"
            rows={[
                {
                    id: "difference",
                    step: "Sapma",
                    value: (
                        <>
                            {decimal(c.producedMwh)} − {decimal(c.planMwh)}
                            <br />
                            Mutlak fark{" "}
                            <strong>{energy(c.deviationMwh)}</strong>
                        </>
                    ),
                },
                {
                    id: "band",
                    step: "Tolerans",
                    value: (
                        <>
                            {decimal(c.planMwh)} × {percent(tolerance.value)}
                            <br />
                            <strong>{energy(c.toleranceMwh)}</strong>
                        </>
                    ),
                    article: tolerance,
                },
                {
                    id: "over",
                    step: "Toleransı aşan kısım",
                    value: (
                        <>
                            {c.beyondToleranceMwh
                                ? `${decimal(c.deviationMwh)} − ${decimal(c.toleranceMwh)}`
                                : "Tolerans içinde"}
                            <br />
                            <strong>{energy(c.beyondToleranceMwh)}</strong>
                        </>
                    ),
                },
                {
                    id: "price",
                    step: "En yüksek fiyat",
                    value: (
                        <>
                            Taban {decimal(priceFloor.value)}, PTF{" "}
                            {decimal(c.dayAheadPrice)}, SMF{" "}
                            {decimal(c.systemMarginalPrice)}
                            <br />
                            <strong>{energyPrice(c.price)}</strong>
                        </>
                    ),
                    article: priceFloor,
                },
                {
                    id: "amount",
                    step: "KÜPST",
                    value: (
                        <>
                            {decimal(c.beyondToleranceMwh)} × {decimal(c.price)}{" "}
                            × {percent(coefficient.value)}
                            <br />
                            <strong>{money(c.amount)}</strong>
                        </>
                    ),
                    article: coefficient,
                },
            ]}
        />
    );
}
