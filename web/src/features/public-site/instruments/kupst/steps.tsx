import {
    decimal,
    energy,
    energyPrice,
    money,
    percent,
} from "@/lib/content/figures";
import { type Charge, type KupstRules } from "@/lib/kupst";
import { DragRange } from "../drag-range";
import { linearScale, svgPoints, type Point } from "../drawing";
import { StepRows } from "../step-rows";
import styles from "./page.module.css";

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

export function CostMap({
    c,
    rules,
    change,
}: Calculation & { change: (values: Partial<Charge>) => void }) {
    const floor = rules.priceFloor.value;
    const price = Math.max(c.dayAheadPrice, c.systemMarginalPrice);
    const top = Math.max(floor * 4, price);
    const bottom = Math.min(0, price);
    const low = Math.min(0, c.producedMwh);
    const high = Math.max(1, c.planMwh * 2, c.producedMwh);
    const x = linearScale([low, high], [0, 100]);
    const y = linearScale([bottom, top], [100, 0]);
    function contour(side: number, fraction: number) {
        const edge = c.planMwh + side * c.toleranceMwh;
        const points: Point[] = [
            [side === 1 ? 100 : 0, 0],
            [side === 1 ? 100 : 0, 100],
        ];
        for (let i = 0; i <= 20; i++) {
            const p = bottom + ((top - bottom) * i) / 20;
            const width = (high * fraction * floor) / Math.max(p, floor);
            points.push([
                Number(x(edge + side * width).toFixed(2)),
                Number(y(p).toFixed(2)),
            ]);
        }
        return svgPoints(points);
    }
    const step = Number(((high - low) / 200).toPrecision(2));
    return (
        <div className={styles.map}>
            <h3>Üretim veya fiyat değişirse</h3>
            <div className={styles.plot}>
                <svg
                    aria-hidden="true"
                    viewBox="0 0 100 100"
                    preserveAspectRatio="none"
                >
                    {[-1, 1].map((side) => (
                        <g key={side}>
                            {[0, 0.04, 0.12, 0.25, 0.45, 0.85, 1.4].map((f) => (
                                <polygon
                                    key={f}
                                    points={contour(side, f)}
                                    fill={
                                        f > 0.4
                                            ? "var(--amber-755)"
                                            : "var(--amber)"
                                    }
                                    opacity=".32"
                                />
                            ))}
                        </g>
                    ))}
                    <path
                        d={`M${x(c.planMwh)} 0v100 M0 ${y(floor)}h100`}
                        stroke="currentColor"
                        strokeDasharray="4 3"
                        vectorEffect="non-scaling-stroke"
                    />
                </svg>
                <svg aria-hidden="true">
                    <circle
                        cx={x(c.producedMwh) + "%"}
                        cy={y(price) + "%"}
                        r="8"
                        fill="currentColor"
                        stroke="white"
                        strokeWidth="3"
                    />
                </svg>
                <DragRange
                    label="Haritada üretim"
                    min={low}
                    max={high}
                    value={c.producedMwh}
                    step={step}
                    valueText={energy(c.producedMwh)}
                    onChange={(producedMwh) => change({ producedMwh })}
                />
            </div>
            <div className={styles.scale}>
                <span>{decimal(low)}</span>
                <span>Plan {energy(c.planMwh)}</span>
                <span>{energy(high)}</span>
            </div>
            <label>
                PTF ile SMF’nin yükseği <strong>{energyPrice(price)}</strong>
                <input
                    type="range"
                    min={bottom}
                    max={top}
                    step="0.01"
                    value={price}
                    onChange={(e) => {
                        const next = e.currentTarget.valueAsNumber;
                        change(
                            c.dayAheadPrice >= c.systemMarginalPrice
                                ? {
                                      dayAheadPrice: next,
                                      systemMarginalPrice: Math.min(
                                          next,
                                          c.systemMarginalPrice,
                                      ),
                                  }
                                : {
                                      systemMarginalPrice: next,
                                      dayAheadPrice: Math.min(
                                          next,
                                          c.dayAheadPrice,
                                      ),
                                  },
                        );
                    }}
                />
            </label>
            <p>Kesikli çizgi {energyPrice(floor)} tabanı gösterir.</p>
            <strong>
                {energy(c.producedMwh)} üretimde {money(c.amount)}
            </strong>
        </div>
    );
}
