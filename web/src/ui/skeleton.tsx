"use client";
import styles from "./skeleton.module.css";

export type SkeletonVariant =
    "forecast-row" | "quarter-row" | "plant-row" | "outage-row" | "clock-delta";

const DEFAULT_COUNTS: Record<
    Exclude<SkeletonVariant, "clock-delta">,
    number
> = {
    "forecast-row": 6,
    "quarter-row": 4,
    "plant-row": 5,
    "outage-row": 3,
};

const ROW_CLASS: Record<Exclude<SkeletonVariant, "clock-delta">, string> = {
    "forecast-row": styles.forecastRow!,
    "quarter-row": styles.quarterRow!,
    "plant-row": styles.plantRow!,
    "outage-row": styles.outageRow!,
};

export function SkeletonRows({
    variant,
    count,
    label,
}: {
    variant: SkeletonVariant;
    count?: number;
    label?: string;
}) {
    if (variant === "clock-delta") {
        return (
            <div
                className={styles.clockCard}
                aria-busy="true"
                data-skeleton={variant}
            >
                {label && (
                    <p className="sr-only" role="status">
                        {label}
                    </p>
                )}
                <div aria-hidden="true" className={styles.container}>
                    <span className={`${styles.bar} ${styles.barTitle}`} />
                    <div className={styles.pills}>
                        <span className={`${styles.bar} ${styles.barPill}`} />
                        <span className={`${styles.bar} ${styles.barPill}`} />
                        <span className={`${styles.bar} ${styles.barPill}`} />
                    </div>
                    <span className={`${styles.bar} ${styles.barFull}`} />
                </div>
            </div>
        );
    }

    const rows = count ?? DEFAULT_COUNTS[variant];
    const rowClass = ROW_CLASS[variant];
    return (
        <div
            className={styles.container}
            aria-busy="true"
            data-skeleton={variant}
        >
            {label && (
                <p className="sr-only" role="status">
                    {label}
                </p>
            )}
            {Array.from({ length: rows }, (_, index) => (
                <div
                    key={index}
                    className={`${styles.row} ${rowClass}`}
                    aria-hidden="true"
                >
                    <span className={`${styles.bar} ${styles.barShort}`} />
                    <span className={`${styles.bar} ${styles.barWide}`} />
                </div>
            ))}
        </div>
    );
}
