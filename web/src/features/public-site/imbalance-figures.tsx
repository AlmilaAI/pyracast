import { useId } from "react";
import { energy, energyPrice, money, percent } from "@/lib/content/figures";
import type { ImbalanceExampleResult } from "@/lib/imbalance";
import { Hatching } from "./kupst-figures";
import styles from "./kupst-figures.module.css";

export function ImbalanceHourFigure({
    settlement: s,
    rules,
}: ImbalanceExampleResult) {
    const pattern = useId();
    const isNegative = s.kind === "negative";
    const totalBar = Math.max(s.epiasAmount, s.dayAheadAmount, 1);
    const dayAheadShare = (100 * s.dayAheadAmount) / totalBar;
    const epiasShare = (100 * s.epiasAmount) / totalBar;
    const rate = isNegative ? rules.k.value : rules.l.value;

    const topLabel = isNegative
        ? `Gün öncesi · ${energyPrice(s.dayAheadPrice)}`
        : `PTF değeri · ${energyPrice(s.dayAheadPrice)}`;
    const bottomLabel =
        s.epiasDirection === "pays"
            ? `EPİAŞ öder · ${energyPrice(s.unitPrice)}`
            : `EPİAŞ keser · ${energyPrice(s.unitPrice)}`;

    const summary = isNegative
        ? `${energy(s.soldMwh)} sattınız, ${energy(s.producedMwh)} ürettiniz. Eksik ${energy(s.billedMwh)} gün öncesinde ${money(s.dayAheadAmount)} getirdi; EPİAŞ ${energyPrice(s.unitPrice)} üzerinden ${money(s.epiasAmount)} keser. Net kayıp ${money(s.netLoss)}.`
        : `${energy(s.soldMwh)} sattınız, ${energy(s.producedMwh)} ürettiniz. Fazla ${energy(s.billedMwh)} gün öncesinde ${money(s.dayAheadAmount)} ederdi; EPİAŞ ${s.epiasDirection === "pays" ? `${money(s.epiasAmount)} öder` : `${money(s.epiasAmount)} keser`}. Net kayıp ${money(s.netLoss)}.`;

    const captionFormula = isNegative
        ? `${energy(s.billedMwh)} × ${energyPrice(s.basePrice)} × (1 + ${percent(rate)}) − ${money(s.dayAheadAmount)}`
        : `${money(s.dayAheadAmount)} ${s.epiasDirection === "pays" ? "−" : "+"} ${money(s.epiasAmount)}`;

    return (
        <figure className={styles.figure}>
            <svg width="100%" height="10.5rem" role="img" aria-label={summary}>
                <Hatching id={pattern} />
                <text y="1.5rem">{topLabel}</text>
                <text
                    x="100%"
                    y="1.5rem"
                    textAnchor="end"
                    className={styles.value}
                >
                    {money(s.dayAheadAmount)}
                </text>
                <rect
                    y="2.25rem"
                    width={`${dayAheadShare}%`}
                    height="1.25rem"
                    fill="var(--band)"
                />
                <text y="5.875rem">{bottomLabel}</text>
                <text
                    x="100%"
                    y="5.875rem"
                    textAnchor="end"
                    className={styles.value}
                >
                    {money(s.epiasAmount)}
                </text>
                {isNegative ? (
                    <>
                        <rect
                            y="6.625rem"
                            width={`${dayAheadShare}%`}
                            height="1.25rem"
                            fill="var(--band)"
                        />
                        <rect
                            x={`${dayAheadShare}%`}
                            y="6.625rem"
                            width={`${Math.max(0, epiasShare - dayAheadShare)}%`}
                            height="1.25rem"
                            fill={`url(#${pattern})`}
                        />
                        <line
                            x1={`${dayAheadShare}%`}
                            x2={`${dayAheadShare}%`}
                            y1="6.625rem"
                            y2="8.4375rem"
                            stroke="currentColor"
                        />
                    </>
                ) : (
                    <>
                        <rect
                            y="6.625rem"
                            width={`${epiasShare}%`}
                            height="1.25rem"
                            fill="var(--band)"
                        />
                        <rect
                            x={`${epiasShare}%`}
                            y="6.625rem"
                            width={`${Math.max(0, dayAheadShare - epiasShare)}%`}
                            height="1.25rem"
                            fill={`url(#${pattern})`}
                        />
                    </>
                )}
                <text
                    x="100%"
                    y="9.6875rem"
                    textAnchor="end"
                    className={styles.value}
                >
                    Net kayıp: {money(s.netLoss)}
                </text>
            </svg>
            <p className={styles.summary}>{summary}</p>
            <figcaption>
                <span>{captionFormula}</span>
                <strong>{money(s.netLoss)}</strong>
            </figcaption>
        </figure>
    );
}
