"use client";

import type { DatedGates } from "./instruments/kgup/model";
import { useMinute } from "./instruments/kgup/use-minute";
import { computeKgupHubAnswer } from "./calculator-hub-kgup";
import { KgupMiniDrawing } from "./calculator-hub-drawings";
import styles from "./calculator-hub.module.css";

export function KgupHubRow({
    href,
    served,
    dated,
}: {
    href: string;
    served: number;
    dated: DatedGates;
}) {
    const now = useMinute(served);
    const kgup = computeKgupHubAnswer(dated, now);

    return (
        <a href={href} className={styles.toolRow} data-testid="hub-tool-kgup">
            <div className={styles.toolBody}>
                <span className={styles.toolName}>
                    Üretim planı (KGÜP) saatleri{" "}
                    <span aria-hidden="true">→</span>
                </span>
                <p className={styles.toolQuestion}>
                    Hangi saat hâlâ düzeltilebilir?
                </p>
                <p className={styles.toolAnswer} data-testid="hub-kgup-answer">
                    {kgup.answer}
                </p>
                {kgup.clockLabel && (
                    <p className={styles.toolCase}>
                        {kgup.clockLabel} · Türkiye saati
                    </p>
                )}
            </div>
            <div className={styles.toolFigure}>
                <KgupMiniDrawing kgup={kgup} />
            </div>
        </a>
    );
}
