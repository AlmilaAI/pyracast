import {
    decimal,
    energy,
    energyPrice,
    type example,
    money,
    percent,
} from "./figures";
import styles from "./kupst-figures.module.css";

type Example = ReturnType<typeof example>;

function Hatching({ id }: { id: string }) {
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
    return (
        <figure className={styles.figure}>
            <svg
                width="100%"
                height="158"
                role="img"
                aria-label={`Son plan ${energy(planMwh)}. ${range} arasında KÜPST çıkmaz. ${energy(producedMwh)} ürettiniz. Sınırın altında kalan ${energy(beyondToleranceMwh)} için ödersiniz.`}
            >
                <Hatching id="paid-energy" />
                <text x="2%" y="20">
                    Üretim
                </text>
                <text x="2%" y="43" className={styles.value}>
                    {energy(producedMwh)}
                </text>
                <g textAnchor="middle">
                    <text x={plan} y="20">
                        Son plan
                    </text>
                    <text x={plan} y="43" className={styles.value}>
                        {energy(planMwh)}
                    </text>
                </g>
                <rect
                    x="2%"
                    y="68"
                    width="96%"
                    height="24"
                    fill="var(--band)"
                />
                <rect
                    x="2%"
                    y="68"
                    width={`${scale * beyondToleranceMwh}%`}
                    height="24"
                    fill="url(#paid-energy)"
                />
                <g stroke="currentColor">
                    <line x1="2%" x2="2%" y1="53" y2="96" strokeWidth="2" />
                    <line x1={plan} x2={plan} y1="53" y2="96" strokeWidth="2" />
                    <line x1={x(lower)} x2={x(lower)} y1="64" y2="96" />
                    <line x1="98%" x2="98%" y1="64" y2="96" />
                </g>
                <line
                    x1="2%"
                    x2={plan}
                    y1="56"
                    y2="56"
                    stroke="currentColor"
                    strokeDasharray="3 4"
                />
                <circle cx="2%" cy="56" r="4" />
                <text
                    textAnchor="middle"
                    x={x((planMwh + producedMwh) / 2)}
                    y="61"
                    stroke="var(--paper)"
                    strokeWidth="7"
                    strokeLinejoin="round"
                    paintOrder="stroke"
                >
                    {energy(charge.deviationMwh)} fark
                </text>
                <g textAnchor="middle">
                    <text x={paid} y="119">
                        Sınırı aşan
                    </text>
                    <text x={paid} y="142" className={styles.value}>
                        {energy(beyondToleranceMwh)}
                    </text>
                    <text x={plan} y="119">
                        Tolerans ({percent(rules.tolerance.value)})
                    </text>
                    <text x={plan} y="142" className={styles.value}>
                        {range}
                    </text>
                </g>
            </svg>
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
    return (
        <figure className={styles.figure}>
            <svg
                width="100%"
                height="168"
                role="img"
                aria-label={`Taban fiyatı atlarsanız ${energyPrice(withoutFloor.price)} üzerinden ${money(withoutFloor.amount)} bulursunuz. ${energyPrice(charge.price)} taban fiyatla ${money(charge.amount)} ödersiniz. Aradaki fark ${extra}.`}
            >
                <Hatching id="floor-difference" />
                <text y="24">
                    Eksik hesap · {energyPrice(withoutFloor.price)}
                </text>
                <text x="100%" y="24" textAnchor="end" className={styles.value}>
                    {money(withoutFloor.amount)}
                </text>
                <rect
                    y="36"
                    width={`${share}%`}
                    height="20"
                    fill="var(--band)"
                />
                <text y="94">Taban fiyatla · {energyPrice(charge.price)}</text>
                <text x="100%" y="94" textAnchor="end" className={styles.value}>
                    {money(charge.amount)}
                </text>
                <rect y="106" width="100%" height="20" fill="var(--band)" />
                <rect
                    x={`${share}%`}
                    y="106"
                    width={`${100 - share}%`}
                    height="20"
                    fill="url(#floor-difference)"
                />
                <line
                    x1={`${share}%`}
                    x2={`${share}%`}
                    y1="106"
                    y2="135"
                    stroke="currentColor"
                />
                <text
                    x="100%"
                    y="155"
                    textAnchor="end"
                    className={styles.value}
                >
                    +{extra}
                </text>
            </svg>
        </figure>
    );
}
