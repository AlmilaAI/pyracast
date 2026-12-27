import type { CSSProperties } from "react";
import { linearScale } from "./drawing";
import { clock, timeLeft } from "./gates";
import styles from "./instrument.module.css";

type Gate = { id: string; name: string; closes: number };

// Minutes of the delivery day, as `gates.ts` counts them.
export function GateTrack({
    from,
    delivery,
    now,
    nowLabel = clock(now),
    gates,
}: {
    from: number;
    delivery: number;
    now: number;
    nowLabel?: string;
    gates: readonly Gate[];
}) {
    const scale = linearScale([from, delivery], [0, 100]);
    const at = (minute: number) =>
        ({
            "--at": Math.min(100, Math.max(0, scale(minute))),
        }) as CSSProperties;
    return (
        <div className={styles.track}>
            <div className={styles.lane}>
                <span className={styles.walk} style={at(now)} data-strong>
                    {nowLabel}
                </span>
            </div>
            <div className={styles.gates}>
                {gates.map(({ id, name, closes }) => {
                    const open = now < closes;
                    return (
                        <div key={id} className={styles.gate} data-open={open}>
                            <i className={styles.walk} style={at(closes)} />
                            <span>
                                <strong>{name}</strong>{" "}
                                {open ? timeLeft(closes - now) : "kapandı"}
                            </span>
                        </div>
                    );
                })}
                <i
                    className={`${styles.now} ${styles.walk}`}
                    style={at(now)}
                    aria-hidden="true"
                />
            </div>
            <span className={styles.delivery}>
                {clock(delivery)}
                <small>teslim</small>
            </span>
            <div className={styles.lane}>
                {gates.map(({ id, closes }) => (
                    <span key={id} style={at(closes)}>
                        {clock(closes)}
                    </span>
                ))}
            </div>
        </div>
    );
}
