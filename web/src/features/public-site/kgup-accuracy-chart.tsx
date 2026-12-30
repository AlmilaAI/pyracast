import type { Language } from "@/i18n/language";
import type { AccuracyMonth } from "./kgup-accuracy";
import { kgupAccuracyCopy } from "./kgup-accuracy-copy";
import styles from "./kgup-accuracy.module.css";

const size = { width: 360, height: 216 };
const plot = { left: 24, right: 350, top: 10, bottom: 192 };

const series = ["plan", "model"] as const;
type Series = (typeof series)[number];

function Mark({ name, x, y }: { name: Series; x: number; y: number }) {
    return name === "model" ? (
        <circle className={styles.modelMark} cx={x} cy={y} r="4.5" />
    ) : (
        <rect
            className={styles.planMark}
            x={x - 4}
            y={y - 4}
            width="8"
            height="8"
        />
    );
}

function Key({ name }: { name: Series }) {
    return (
        <svg width="34" height="12" viewBox="0 0 34 12" aria-hidden="true">
            <path
                className={
                    name === "model" ? styles.modelLine : styles.planLine
                }
                d="M1 6H33"
            />
            <Mark name={name} x={17} y={6} />
        </svg>
    );
}

export function AccuracyChart({
    language,
    months,
    ticks,
}: {
    language: Language;
    months: readonly AccuracyMonth[];
    ticks: readonly number[];
}) {
    const highestTick = ticks.at(-1) ?? 0;
    const errorY = (percent: number) =>
        plot.bottom - (percent / highestTick) * (plot.bottom - plot.top);
    const copy = kgupAccuracyCopy(language);
    const monthName = new Intl.DateTimeFormat(language, {
        month: "short",
        timeZone: "UTC",
    });
    const step = (plot.right - plot.left) / months.length;
    const points = (name: Series) =>
        months.map(({ ofAcPower }, index) => ({
            x: plot.left + step * (index + 0.5),
            y: errorY(ofAcPower[name] * 100),
        }));
    return (
        <figure className={styles.chart}>
            <figcaption>
                <span>{copy.chart}</span>
                <span className={styles.key}>
                    <Key name="model" /> {copy.model}
                </span>
                <span className={styles.key}>
                    <Key name="plan" /> {copy.plan}
                </span>
            </figcaption>
            <svg
                viewBox={`0 0 ${size.width} ${size.height}`}
                role="img"
                aria-label={copy.chart}
            >
                {ticks.map((tick) => (
                    <g key={tick} data-tick={tick}>
                        <line
                            className={styles.grid}
                            x1={plot.left}
                            x2={plot.right}
                            y1={errorY(tick)}
                            y2={errorY(tick)}
                        />
                        <text
                            className={styles.axis}
                            x={plot.left - 6}
                            y={errorY(tick) + 3.5}
                            textAnchor="end"
                        >
                            {tick}
                        </text>
                    </g>
                ))}
                {months.map(({ month }, index) => (
                    <text
                        key={month}
                        className={styles.axis}
                        x={plot.left + step * (index + 0.5)}
                        y={size.height - 6}
                        textAnchor="middle"
                    >
                        {monthName.format(new Date(`${month}-01`))}
                    </text>
                ))}
                {series.map((name) => (
                    <g key={name} data-series={name}>
                        <polyline
                            className={
                                name === "model"
                                    ? styles.modelLine
                                    : styles.planLine
                            }
                            points={points(name)
                                .map(({ x, y }) => `${x},${y}`)
                                .join(" ")}
                        />
                        {points(name).map(({ x, y }) => (
                            <Mark key={x} name={name} x={x} y={y} />
                        ))}
                    </g>
                ))}
            </svg>
        </figure>
    );
}
