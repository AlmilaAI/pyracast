import type { CSSProperties } from "react";
import styles from "./gate-track.module.css";
import { DragRange } from "./drag-range";
import { linearScale } from "./drawing";
import { clock, timeLeft } from "./gates";
import kit from "./instrument.module.css";

type Gate = {
    id: "sale" | "plan";
    name: string;
    closes: number;
    // What the gate says when the minute alone does not decide it.
    held?: string;
};
type Mover = {
    name: string;
    valueText: string;
    onChange: (minute: number) => void;
};

// Minutes of the delivery day, as `gates.ts` counts them. What is left of each
// gate runs from the now line to its door.
export function GateTrack({
    from,
    delivery,
    now,
    nowLabel = clock(now),
    gates,
    mover,
}: {
    from: number;
    delivery: number;
    now: number;
    nowLabel?: string;
    gates: readonly Gate[];
    mover?: Mover;
}) {
    const scale = linearScale([from, delivery], [0, 100]);
    const place = (minute: number) =>
        Math.min(100, Math.max(0, Number(scale(minute).toFixed(2))));
    const at = { "--at": place(now) } as CSSProperties;
    return (
        <div className={styles.track} data-moves={!!mover}>
            <div className={`${kit.lane} ${styles.times}`}>
                <span className={kit.walk} style={at} data-strong>
                    {nowLabel}
                </span>
            </div>
            <div className={styles.gates} style={at}>
                {gates.map(({ id, name, closes, held }) => {
                    const open = !held && now < closes;
                    return (
                        <div
                            key={id}
                            className={styles.gate}
                            data-gate={id}
                            data-open={open}
                        >
                            <p>
                                <strong>{name}</strong>{" "}
                                {held ??
                                    (open ? timeLeft(closes - now) : "kapandı")}
                            </p>
                            <div
                                style={
                                    { "--gate": place(closes) } as CSSProperties
                                }
                                aria-hidden="true"
                            >
                                <span>
                                    <i className={kit.walk} />
                                </span>
                                <b>
                                    <i />
                                </b>
                                <small>{clock(closes)}</small>
                            </div>
                        </div>
                    );
                })}
                <i className={`${styles.now} ${kit.walk}`} aria-hidden="true" />
                {mover && (
                    <>
                        <DragRange
                            label={mover.name}
                            min={from}
                            max={delivery}
                            value={Math.min(delivery, Math.max(from, now))}
                            valueText={mover.valueText}
                            onChange={mover.onChange}
                            className={kit.railRange}
                        />
                        <i
                            className={`${kit.handle} ${styles.grip} ${kit.walk}`}
                            aria-hidden="true"
                        />
                    </>
                )}
            </div>
            <span className={styles.delivery}>
                {clock(delivery)}
                <small>teslim</small>
            </span>
        </div>
    );
}
