import { useMemo, useRef, useState } from "react";
import { clock, type SolarDay } from "./solar";
import { ClockDigits } from "./instruments/clock-digits";
import { DragRange, type CommitSource } from "./instruments/drag-range";
import { linearScale, svgPoints } from "./instruments/drawing";
import styles from "./home.module.css";

const timelineScale = linearScale([0, 1440], [0, 100]);
const outputScale = linearScale([0, 10], [100, 0]);
const MARKET_GATES = [750, 930] as const;
const SOFT_SNAP_MINUTES = 6;

function softSnapGate(minute: number, turkey: boolean): number {
    if (!turkey) return minute;
    for (const gate of MARKET_GATES) {
        if (Math.abs(minute - gate) <= SOFT_SNAP_MINUTES) return gate;
    }
    return minute;
}

export function DayAxis({
    tr,
    place,
    day,
    today,
    tomorrow,
    minute,
    liveMinute,
    tracker,
    setTracker,
    seek,
    live,
    turkey,
}: {
    tr: boolean;
    place: string;
    day: SolarDay;
    today: SolarDay;
    tomorrow: SolarDay;
    minute: number;
    liveMinute: number;
    tracker: boolean;
    setTracker: (value: boolean) => void;
    seek: (value: number | null) => void;
    live: boolean;
    turkey: boolean;
}) {
    const mode = tracker ? "tracker" : "fixed";
    const hour = Math.floor(minute / 60);
    const format = (value: number, digits: number) =>
        value.toLocaleString(tr ? "tr" : "en", {
            minimumFractionDigits: digits,
            maximumFractionDigits: digits,
        });
    const dark = day.hours[hour]![mode] === 0;
    const past = minute >= 720;
    const total = (past ? tomorrow : today).hours.reduce(
        (sum, value) => sum + value[mode],
        0,
    );
    const currentValue = dark ? total : day.hours[hour]![mode];
    const reading = dark
        ? (past ? (tr ? "Yarın " : "Tomorrow ") : tr ? "Bugün " : "Today ") +
          format(total, 1) +
          " MWh"
        : format(day.hours[hour]![mode], 2) + " MWh";

    const committedValueRef = useRef(currentValue);
    const [wash, setWash] = useState<{
        key: number;
        dir: "up" | "down";
    } | null>(null);
    function triggerWash(
        nextValue: number,
        previous = committedValueRef.current,
    ) {
        committedValueRef.current = nextValue;
        if (Math.abs(nextValue - previous) < 0.005) return;
        setWash((prev) => ({
            key: (prev?.key ?? 0) + 1,
            dir: nextValue > previous ? "up" : "down",
        }));
    }

    const percent = (value: number) => timelineScale(value) + "%";
    const points = useMemo(
        () =>
            svgPoints(
                day.curve.map((value, i) => [
                    i * 5,
                    Number(outputScale(value[mode]).toFixed(1)),
                ]),
            ),
        [day, mode],
    );
    const time = clock(minute);
    const marks = turkey
        ? ([
              [750, "12:30 " + (tr ? "teklif" : "bid")],
              [930, "15:30 " + (tr ? "KGÜP" : "plan")],
          ] as const)
        : [];
    const hasSunTimes = day.rise > 0 && day.set < 1439;

    function handleCommit(value: number, via: CommitSource) {
        const snapped = via === "pointer" ? softSnapGate(value, turkey) : value;
        if (snapped !== value) seek(snapped);
        const h = Math.floor(snapped / 60);
        const isDark = day.hours[h]![mode] === 0;
        const nextTotal = (snapped >= 720 ? tomorrow : today).hours.reduce(
            (sum, item) => sum + item[mode],
            0,
        );
        triggerWash(isDark ? nextTotal : day.hours[h]![mode]);
    }

    return (
        <div
            className={styles.instrument}
            data-solar-strip=""
            data-nosnippet=""
        >
            <div className={styles.console}>
                <div className={styles.reading}>
                    <strong>{place}</strong>
                    <ClockDigits value={time} />
                    <button
                        type="button"
                        aria-pressed={live}
                        onClick={() => {
                            seek(null);
                            const h = Math.floor(liveMinute / 60);
                            const isDark = today.hours[h]![mode] === 0;
                            const nextTotal = (
                                liveMinute >= 720 ? tomorrow : today
                            ).hours.reduce((sum, item) => sum + item[mode], 0);
                            triggerWash(
                                isDark ? nextTotal : today.hours[h]![mode],
                                currentValue,
                            );
                        }}
                    >
                        {tr ? "Şimdi" : "Now"}
                    </button>
                </div>
                <div className={styles.axis}>
                    {hasSunTimes && (
                        <div className={styles.sunTimes}>
                            {[day.rise, day.set].map((t, i) => (
                                <span key={i} className={styles.sunTime}>
                                    <span aria-hidden="true">
                                        {i ? "↓" : "↑"}
                                    </span>
                                    <span className={styles.sr}>
                                        {i
                                            ? tr
                                                ? "Gün batımı"
                                                : "Sunset"
                                            : tr
                                              ? "Gün doğumu"
                                              : "Sunrise"}
                                    </span>{" "}
                                    {clock(t)}
                                </span>
                            ))}
                        </div>
                    )}
                    {marks.length > 0 && (
                        <div className={styles.marks}>
                            {marks.map(([t, text], idx) => (
                                <span
                                    className={styles.mark}
                                    data-first={idx === 0 ? "" : undefined}
                                    key={t}
                                    style={{ left: percent(t) }}
                                >
                                    {text}
                                </span>
                            ))}
                        </div>
                    )}
                    <div className={styles.plot}>
                        <svg
                            aria-hidden="true"
                            viewBox="0 0 1440 100"
                            preserveAspectRatio="none"
                        >
                            <polyline
                                points={"0,100 " + points + " 1440,100"}
                            />
                        </svg>
                        {marks.map(([t]) => (
                            <i
                                key={t}
                                aria-hidden="true"
                                className={styles.markStem}
                                style={{ left: percent(t) }}
                            />
                        ))}
                        <div
                            className={styles.cursor}
                            data-solar-cursor=""
                            style={{ left: percent(minute) }}
                        >
                            <i
                                style={{
                                    bottom:
                                        day.curve[Math.floor(minute / 5)]![
                                            mode
                                        ] *
                                            10 +
                                        "%",
                                }}
                            />
                        </div>
                    </div>
                    <DragRange
                        name="localTime"
                        label={
                            tr
                                ? "Örnek santralin yerel saati"
                                : "Local time at example plant"
                        }
                        min={0}
                        max={1439}
                        value={minute}
                        valueText={time + ", " + reading}
                        onChange={seek}
                        onCommit={handleCommit}
                    />
                    <div aria-hidden="true" className={styles.hours}>
                        {[
                            "00",
                            "03",
                            "06",
                            "09",
                            "12",
                            "15",
                            "18",
                            "21",
                            "24",
                        ].map((h) => (
                            <span key={h}>{h}</span>
                        ))}
                    </div>
                </div>
                <div className={styles.output}>
                    <small>
                        {tr
                            ? "Örnek: 10 MW, açık hava"
                            : "Example: 10 MW, clear sky"}
                    </small>
                    <strong className="solar-figure-wrap">
                        {wash && (
                            <span
                                key={wash.key}
                                aria-hidden="true"
                                className="solar-settle-wash"
                                data-dir={wash.dir}
                            />
                        )}
                        <span className="figure">{reading}</span>
                    </strong>
                    {!dark && (
                        <span>
                            {clock(hour * 60)}–{clock((hour + 1) * 60)}
                        </span>
                    )}
                </div>
                <div className={styles.mount}>
                    {[false, true].map((value) => (
                        <button
                            type="button"
                            key={String(value)}
                            aria-pressed={value === tracker}
                            onClick={() => {
                                setTracker(value);
                                const nextMode = value ? "tracker" : "fixed";
                                const nextDark =
                                    day.hours[hour]![nextMode] === 0;
                                const nextTotal = (
                                    past ? tomorrow : today
                                ).hours.reduce(
                                    (sum, item) => sum + item[nextMode],
                                    0,
                                );
                                triggerWash(
                                    nextDark
                                        ? nextTotal
                                        : day.hours[hour]![nextMode],
                                    currentValue,
                                );
                            }}
                        >
                            {value
                                ? tr
                                    ? "Takipçi"
                                    : "Tracker"
                                : tr
                                  ? "Sabit"
                                  : "Fixed"}
                        </button>
                    ))}
                </div>
            </div>
        </div>
    );
}
