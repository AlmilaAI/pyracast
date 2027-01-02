"use client";

import { useCallback, useState, type ReactNode } from "react";
import type { Language } from "@/i18n/language";
import { formatClockMinutes } from "@/lib/format/time";
import { useExample } from "./example";
import {
    clockHour,
    mwhFormat,
    openingMinute,
    outageSpan,
    skyAt,
    type Sky,
} from "./example-day";
import { SolarField } from "./field/solar-field";
import styles from "./home.module.css";
import { useScrub } from "./scrub";

export type ClockCopy = {
    day: string;
    label: string;
    now: string;
    basis: string;
    outage: string;
};

/** The plants drawn in the field, one panel each. */
export type FieldPlants = {
    plants: number;
    closer: number;
    label?: string;
    note?: readonly string[];
};

function HourBars({ kwh, hour }: { kwh: readonly number[]; hour: number }) {
    const most = Math.max(...kwh);
    return (
        <svg viewBox="0 0 240 40" preserveAspectRatio="none" aria-hidden="true">
            {kwh.map((value, index) => {
                const height = value
                    ? Math.max(1, Math.round((value / most) * 38))
                    : 0;
                return (
                    <rect
                        key={index}
                        x={10 * index + 1}
                        y={40 - height}
                        width="8"
                        height={height}
                        rx="1"
                        data-now={index === hour ? "" : undefined}
                    />
                );
            })}
        </svg>
    );
}

/** The first screen: tomorrow's example at one minute, on a clock and in the field above it. */
export function Opening({
    language,
    copy,
    field,
    intro,
    children,
}: {
    language: Language;
    copy: ClockCopy;
    field: FieldPlants;
    intro: ReactNode;
    children?: ReactNode;
}) {
    const { solar, kwh, now, readClock, outage } = useExample();
    /** A minute stays; "now" follows the clock, day and night. */
    const [chosen, setChosen] = useState<number | "now" | null>(null);
    const [smooth, setSmooth] = useState(true);
    const [drawnSky, setDrawnSky] = useState<Sky | null>(null);
    const minute =
        chosen === "now"
            ? now.minute
            : (chosen ?? openingMinute(solar, now.minute));
    const hour = Math.floor(minute / 60);
    const time = formatClockMinutes(minute);
    const energy = mwhFormat(language)(kwh[hour]!);
    const seek = useCallback((next: number, dragging = false) => {
        setChosen(Math.round(Math.min(1439, Math.max(0, next))));
        setSmooth(!dragging);
    }, []);
    const track = useScrub((share, dragging) => seek(share * 1440, dragging));
    return (
        <div
            className={styles.opening}
            data-sky={drawnSky ?? skyAt(solar, minute)}
        >
            <div className={styles.hero}>
                {intro}
                <figure className={styles.figure}>
                    <div className={styles.stage}>
                        <SolarField
                            solar={solar}
                            {...field}
                            minute={minute}
                            smooth={smooth}
                            onSeek={seek}
                            onSky={setDrawnSky}
                        />
                    </div>
                    <div className={styles.dial}>
                        <p className={styles.time}>
                            {copy.day} <time dateTime={time}>{time}</time>
                        </p>
                        <p className={styles.reading}>
                            <span className={styles.energy}>
                                <b>{energy}</b> MWh
                            </span>{" "}
                            <span className={styles.hour}>
                                {`${clockHour(hour)}–${clockHour(hour + 1)}`}
                            </span>
                        </p>
                        <div className={styles.track} {...track}>
                            <HourBars kwh={kwh} hour={hour} />
                            <input
                                type="range"
                                min={0}
                                max={1439}
                                value={minute}
                                aria-label={copy.label}
                                aria-valuetext={`${time}, ${energy} MWh`}
                                aria-describedby="example-basis"
                                onChange={(event) =>
                                    seek(event.target.valueAsNumber)
                                }
                                onKeyDown={(event) => {
                                    if (!event.key.startsWith("Arrow")) return;
                                    event.preventDefault();
                                    const back =
                                        event.key === "ArrowLeft" ||
                                        event.key === "ArrowDown";
                                    seek(minute + (back ? -15 : 15));
                                }}
                            />
                        </div>
                        <button
                            type="button"
                            className={styles.now}
                            onClick={() => {
                                readClock();
                                setChosen("now");
                                setSmooth(true);
                            }}
                        >
                            {copy.now}
                        </button>
                        <p id="example-basis" className={styles.dialBasis}>
                            {copy.basis}
                            {outage && (
                                <strong>{`${copy.outage} ${outageSpan}`}</strong>
                            )}
                        </p>
                    </div>
                </figure>
                {children}
            </div>
        </div>
    );
}
