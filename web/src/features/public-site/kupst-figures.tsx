import { useId } from "react";
import {
    decimal,
    energy,
    energyPrice,
    money,
    percent,
} from "@/lib/content/figures";
import type { KupstExampleResult, PlanWindowResult } from "@/lib/kupst";
import styles from "./kupst-figures.module.css";

type Example = KupstExampleResult;
type PlanWindow = PlanWindowResult;

export function Hatching({ id }: { id: string }) {
    return (
        <defs>
            <pattern id={id} width="8" height="8" patternUnits="userSpaceOnUse">
                <rect width="8" height="8" fill="var(--amber)" />
                <path
                    d="M-2 2 2-2 M0 8 8 0 M6 10 10 6"
                    stroke="var(--forest)"
                    strokeOpacity=".55"
                />
            </pattern>
        </defs>
    );
}

export function HourFigure({ charge, rules }: Example) {
    const { planMwh, producedMwh, toleranceMwh, beyondToleranceMwh } = charge;
    const lower = planMwh - toleranceMwh;
    const upper = planMwh + toleranceMwh;
    // Zoom in on the shortfall and both sides of the tolerance band.
    const scale = 96 / (upper - producedMwh);
    const x = (mwh: number) => `${2 + scale * (mwh - producedMwh)}%`;
    const plan = x(planMwh);
    const paid = x((producedMwh + lower) / 2);
    const range = `${decimal(lower)}–${energy(upper)}`;
    const pattern = useId();
    const summary = `Beklenen üretim ${energy(planMwh)}. ${percent(rules.tolerance.value)} toleransla ${range} arasında KÜPST çıkmaz. ${energy(producedMwh)} ürettiniz, fark ${energy(charge.deviationMwh)}. Sınırın altında kalan ${energy(beyondToleranceMwh)} için ödersiniz.`;
    return (
        <figure className={styles.figure}>
            <svg width="100%" height="9.875rem" role="img" aria-label={summary}>
                <Hatching id={pattern} />
                <text x="2%" y="1.25rem">
                    Üretim
                </text>
                <text x="2%" y="2.6875rem" className={styles.value}>
                    {energy(producedMwh)}
                </text>
                <g textAnchor="middle">
                    <text x={plan} y="1.25rem">
                        Beklenen üretim
                    </text>
                    <text x={plan} y="2.6875rem" className={styles.value}>
                        {energy(planMwh)}
                    </text>
                </g>
                <rect
                    x="2%"
                    y="4.25rem"
                    width="96%"
                    height="1.5rem"
                    fill="var(--band)"
                />
                <rect
                    x="2%"
                    y="4.25rem"
                    width={`${scale * beyondToleranceMwh}%`}
                    height="1.5rem"
                    fill={`url(#${pattern})`}
                />
                <g stroke="currentColor">
                    <line
                        x1="2%"
                        x2="2%"
                        y1="3.3125rem"
                        y2="6.0rem"
                        strokeWidth="2"
                    />
                    <line
                        x1={plan}
                        x2={plan}
                        y1="3.3125rem"
                        y2="6.0rem"
                        strokeWidth="2"
                    />
                    <line x1={x(lower)} x2={x(lower)} y1="4.0rem" y2="6.0rem" />
                    <line x1="98%" x2="98%" y1="4.0rem" y2="6.0rem" />
                </g>
                <line
                    x1="2%"
                    x2={plan}
                    y1="3.5rem"
                    y2="3.5rem"
                    stroke="currentColor"
                    strokeDasharray="3 4"
                />
                <circle cx="2%" cy="3.5rem" r="4" />
                <text
                    textAnchor="middle"
                    x={x((planMwh + producedMwh) / 2)}
                    y="3.8125rem"
                    stroke="var(--paper)"
                    strokeWidth="7"
                    strokeLinejoin="round"
                    paintOrder="stroke"
                >
                    {energy(charge.deviationMwh)} fark
                </text>
                <g textAnchor="middle">
                    <text x={paid} y="7.4375rem">
                        Sınırı aşan
                    </text>
                    <text x={paid} y="8.875rem" className={styles.value}>
                        {energy(beyondToleranceMwh)}
                    </text>
                    <text x={plan} y="7.4375rem">
                        Tolerans ({percent(rules.tolerance.value)})
                    </text>
                    <text x={plan} y="8.875rem" className={styles.value}>
                        {range}
                    </text>
                </g>
            </svg>
            <p className={styles.summary}>{summary}</p>
            <figcaption>
                <span>
                    {energy(beyondToleranceMwh)} × {energyPrice(charge.price)} ×{" "}
                    {percent(rules.coefficient.value)}
                </span>
                <strong>{money(charge.amount)}</strong>
            </figcaption>
        </figure>
    );
}

export function FloorFigure({ charge, withoutFloor }: Example) {
    const share = (100 * withoutFloor.amount) / charge.amount;
    const extra = money(charge.amount - withoutFloor.amount);
    const pattern = useId();
    const summary = `Taban fiyatı atlarsanız ${energyPrice(withoutFloor.price)} üzerinden ${money(withoutFloor.amount)} bulursunuz. ${energyPrice(charge.price)} taban fiyatla ${money(charge.amount)} ödersiniz. Aradaki fark ${extra}.`;
    return (
        <figure className={styles.figure}>
            <svg width="100%" height="10.5rem" role="img" aria-label={summary}>
                <Hatching id={pattern} />
                <text y="1.5rem">
                    Eksik hesap · {energyPrice(withoutFloor.price)}
                </text>
                <text
                    x="100%"
                    y="1.5rem"
                    textAnchor="end"
                    className={styles.value}
                >
                    {money(withoutFloor.amount)}
                </text>
                <rect
                    y="2.25rem"
                    width={`${share}%`}
                    height="1.25rem"
                    fill="var(--band)"
                />
                <text y="5.875rem">
                    Taban fiyatla · {energyPrice(charge.price)}
                </text>
                <text
                    x="100%"
                    y="5.875rem"
                    textAnchor="end"
                    className={styles.value}
                >
                    {money(charge.amount)}
                </text>
                <rect
                    y="6.625rem"
                    width="100%"
                    height="1.25rem"
                    fill="var(--band)"
                />
                <rect
                    x={`${share}%`}
                    y="6.625rem"
                    width={`${100 - share}%`}
                    height="1.25rem"
                    fill={`url(#${pattern})`}
                />
                <line
                    x1={`${share}%`}
                    x2={`${share}%`}
                    y1="6.625rem"
                    y2="8.4375rem"
                    stroke="currentColor"
                />
                <text
                    x="100%"
                    y="9.6875rem"
                    textAnchor="end"
                    className={styles.value}
                >
                    +{extra}
                </text>
            </svg>
            <p className={styles.summary}>{summary}</p>
        </figure>
    );
}

export function PlanWindowFigure({
    gateMinutes,
    updateMinutes,
    lockedMinutes,
    closeAt,
    deadlineAt,
    deliveryAt,
}: PlanWindow) {
    const openShare = (96 * updateMinutes) / gateMinutes;
    const split = 2 + openShare;
    const pattern = useId();
    const summary = `Saat ${deliveryAt} üretimi için Gün İçi Piyasası kapanışı ${closeAt} olur. Talimat veya kısıt yoksa Kesinleşmiş gün öncesi üretim/tüketim programı (KGÜP) güncellemesi ${deadlineAt} saatine kadar ${updateMinutes} dakika açıktır; talimat gelirse ya da santral kısıt listesine alınırsa pencere erken kapanır. ${deadlineAt} ile ${deliveryAt} arasında KGÜP güncellenmez.`;
    return (
        <figure className={styles.figure}>
            <svg width="100%" height="9.625rem" role="img" aria-label={summary}>
                <Hatching id={pattern} />
                <text x="2%" y="1.25rem">
                    GİP kapanır
                </text>
                <text x="2%" y="2.6875rem" className={styles.value}>
                    {closeAt}
                </text>
                <g textAnchor="middle">
                    <text x={`${split}%`} y="1.25rem">
                        Son KGÜP
                    </text>
                    <text
                        x={`${split}%`}
                        y="2.6875rem"
                        className={styles.value}
                    >
                        {deadlineAt}
                    </text>
                </g>
                <g textAnchor="end">
                    <text x="98%" y="1.25rem">
                        Saat başlar
                    </text>
                    <text x="98%" y="2.6875rem" className={styles.value}>
                        {deliveryAt}
                    </text>
                </g>
                <rect
                    x="2%"
                    y="4.125rem"
                    width={`${openShare}%`}
                    height="1.5rem"
                    fill="var(--band)"
                />
                {lockedMinutes > 0 && (
                    <rect
                        x={`${split}%`}
                        y="4.125rem"
                        width={`${96 - openShare}%`}
                        height="1.5rem"
                        fill={`url(#${pattern})`}
                    />
                )}
                <g stroke="currentColor">
                    <line
                        x1="2%"
                        x2="2%"
                        y1="3.3125rem"
                        y2="5.875rem"
                        strokeWidth="2"
                    />
                    <line
                        x1={`${split}%`}
                        x2={`${split}%`}
                        y1="3.3125rem"
                        y2="5.875rem"
                        strokeWidth="2"
                    />
                    <line
                        x1="98%"
                        x2="98%"
                        y1="3.3125rem"
                        y2="5.875rem"
                        strokeWidth="2"
                    />
                </g>
                <g textAnchor="middle">
                    <text x={`${2 + openShare / 2}%`} y="7.4375rem">
                        Güncellenebilir
                    </text>
                    <text
                        x={`${2 + openShare / 2}%`}
                        y="8.75rem"
                        className={styles.value}
                    >
                        {updateMinutes} dk
                    </text>
                    {lockedMinutes > 0 && (
                        <>
                            <text
                                x={`${split + (96 - openShare) / 2}%`}
                                y="7.4375rem"
                            >
                                Kilitli
                            </text>
                            <text
                                x={`${split + (96 - openShare) / 2}%`}
                                y="8.75rem"
                                className={styles.value}
                            >
                                {lockedMinutes} dk
                            </text>
                        </>
                    )}
                </g>
            </svg>
            <p className={styles.summary}>{summary}</p>
            <figcaption>
                <span>
                    Talimat veya kısıt yoksa açık; biri gelirse pencere erken
                    kapanır.
                </span>
            </figcaption>
        </figure>
    );
}
