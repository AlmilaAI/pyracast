"use client";

import type { CSSProperties } from "react";
import { formatTl, type MarketComparisonEvaluation } from "./model";
import styles from "./page.module.css";

function barShare(value: number, top: number): number {
    if (value <= 0) return 0;
    return Math.max(0.02, Math.min(1, value / top));
}

export function MarketChart({
    evalState,
}: {
    evalState: MarketComparisonEvaluation;
}) {
    const imbLoss = Math.max(0, evalState.imbalanceNetLoss);
    const kupstAmount = Math.max(0, evalState.kupstAmount);
    const scaleTop = Math.max(100, imbLoss, kupstAmount);
    const imbShare = barShare(imbLoss, scaleTop);
    const kupstShare = barShare(kupstAmount, scaleTop);
    const imbSub =
        evalState.imbalanceEpiasDirection === "pays"
            ? "Satışa göre (EPİAŞ öder, PTF altı satış)"
            : evalState.imbalanceEpiasDirection === "takes"
              ? "Satışa göre (EPİAŞ keser)"
              : "Satışla üretim eşit";

    return (
        <div
            className={styles.barChart}
            role="region"
            aria-label={`Dengesizlik net kaybı ${formatTl(evalState.imbalanceNetLoss)}, KÜPST ${formatTl(evalState.kupstAmount)}`}
            data-testid="market-bar-chart"
        >
            <div className={styles.barRow}>
                <div className={styles.barMeta}>
                    <div>
                        <strong className={styles.barTitle}>
                            Dengesizlik net kaybı
                        </strong>
                        <span className={styles.barHint}>{imbSub}</span>
                    </div>
                    <output
                        data-testid="imbalance-bar-value"
                        className={styles.barAmount}
                    >
                        {formatTl(evalState.imbalanceNetLoss)}
                    </output>
                </div>
                <div className={styles.barRail} aria-hidden="true">
                    <div
                        data-testid="imbalance-bar"
                        className={styles.barFillImb}
                        style={{ "--bar": imbShare } as CSSProperties}
                    />
                </div>
            </div>

            <div className={styles.barRow}>
                <div className={styles.barMeta}>
                    <div>
                        <strong className={styles.barTitle}>KÜPST</strong>
                        <span className={styles.barHint}>
                            {evalState.kupstFloorActive
                                ? "Plana göre (750 TL taban aktif)"
                                : "Plana göre (%8 tolerans)"}
                        </span>
                    </div>
                    <output
                        data-testid="kupst-bar-value"
                        className={styles.barAmount}
                    >
                        {formatTl(evalState.kupstAmount)}
                    </output>
                </div>
                <div className={styles.barRail} aria-hidden="true">
                    <div
                        data-testid="kupst-bar"
                        className={
                            evalState.largerBill === "kupst"
                                ? styles.barFillKupstLead
                                : styles.barFillKupst
                        }
                        style={{ "--bar": kupstShare } as CSSProperties}
                    />
                </div>
            </div>
        </div>
    );
}
