import { useMemo } from "react";
import { clock, type SolarDay } from "./solar";
import { ClockDigits } from "./instruments/clock-digits";
import { DragRange } from "./instruments/drag-range";
import { linearScale, svgPoints } from "./instruments/drawing";
import styles from "./home.module.css";

const timelineScale = linearScale([0, 1440], [0, 100]);
const outputScale = linearScale([0, 10], [100, 0]);

export function DayAxis({
    tr,
    place,
    day,
    today,
    tomorrow,
    minute,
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
    const reading = dark
        ? (past ? (tr ? "Yarın " : "Tomorrow ") : tr ? "Bugün " : "Today ") +
          format(total, 1) +
          " MWh"
        : format(day.hours[hour]![mode], 2) + " MWh";
    const percent = (minute: number) => timelineScale(minute) + "%";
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
              [930, "15:30 " + (tr ? "KGÜP" : "schedule")],
          ] as const)
        : [];
    return (
        <div className={styles.instrument} data-nosnippet="">
            <div className={styles.console}>
                <div className={styles.reading}>
                    <strong>{place}</strong>
                    <ClockDigits value={time} />
                    <button
                        type="button"
                        aria-pressed={live}
                        onClick={() => seek(null)}
                    >
                        {tr ? "Şimdi" : "Now"}
                    </button>
                </div>
                <div className={styles.axis}>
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
                        {marks.map(([t, text]) => (
                            <span
                                className={styles.mark}
                                key={t}
                                style={{ left: percent(t) }}
                            >
                                {text}
                            </span>
                        ))}
                        {day.rise > 0 &&
                            day.set < 1439 &&
                            [day.rise, day.set].map((t, i) => (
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
                        <div
                            className={styles.cursor}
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
                    <strong>{reading}</strong>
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
                            onClick={() => setTracker(value)}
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
