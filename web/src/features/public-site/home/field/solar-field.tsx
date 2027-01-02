"use client";

import { memo, useEffect, useMemo, useRef, useState } from "react";
import type { SolarDay } from "@/features/public-site/solar";
import { skyAt, type Sky } from "../example-day";
import { useScrub } from "../scrub";
import { farmOf, stage } from "./farm";
import { Ground } from "./ground";
import { moveField } from "./motion";
import styles from "./solar-field.module.css";
import { Still } from "./still";
import { SunDisc } from "./sun-disc";
import { sunPath } from "./sun-path";

const viewBox = `0 0 ${stage.width} ${stage.height}`;

const Scenery = memo(function Scenery({ line }: { line: string }) {
    return (
        <>
            <Ground />
            <polyline
                className={styles.daytime}
                points={line}
                stroke="var(--steel)"
                fill="none"
                strokeDasharray="2 8"
                strokeLinecap="round"
                strokeWidth="2"
            />
        </>
    );
});

/**
 * The picture over the clock: one table for each compared plant, its rows turned to the sun at
 * `minute`. `smooth` is false while the visitor drags: then they follow at once. It hands a drag
 * over the field to `onSeek` and tells `onSky` which sky it shows; the page works without either.
 */
export function SolarField({
    solar,
    plants,
    closer,
    minute,
    smooth,
    label,
    note,
    onSeek,
    onSky,
}: {
    solar: SolarDay;
    plants: number;
    closer: number;
    minute: number;
    smooth: boolean;
    /** What the picture says in words; without it, it is decoration. */
    label?: string;
    /** Lines beside the silver table. */
    note?: readonly string[];
    onSeek: (minute: number, dragging: boolean) => void;
    onSky: (sky: Sky) => void;
}) {
    const canvas = useRef<HTMLCanvasElement>(null);
    const disc = useRef<SVGGElement>(null);
    const dawn = useRef<SVGGElement>(null);
    const field = useRef<ReturnType<typeof moveField>>(null);
    const [drawn, setDrawn] = useState<Sky | null>(null);
    const farm = useMemo(() => farmOf(plants, closer), [plants, closer]);
    const path = useMemo(() => sunPath(solar), [solar]);
    const scrub = useScrub((share, dragging) =>
        onSeek(path.minuteAt(share), dragging),
    );

    useEffect(() => {
        const moving = moveField(
            canvas.current!,
            disc.current!,
            farm,
            // A script that comes late finds the hour in the picture and leaves it there.
            dawn.current !== null &&
                getComputedStyle(dawn.current).visibility === "visible",
            (sky) => {
                setDrawn(sky);
                onSky(sky);
            },
        );
        field.current = moving;
        return () => moving.unmount();
    }, [farm, onSky]);
    useEffect(
        () => field.current?.show(solar, minute, smooth),
        [farm, solar, minute, smooth],
    );

    const noted = farm.pinned !== null && note !== undefined;
    const picture = { farm, solar, path, leader: noted };
    return (
        <div
            className={styles.field}
            data-sky={drawn ?? skyAt(solar, minute)}
            data-drawn={drawn ? "" : undefined}
            {...(label
                ? { role: "img", "aria-label": label }
                : { "aria-hidden": true })}
        >
            <svg viewBox={viewBox}>
                <Scenery line={path.line} />
                {!drawn && (
                    <>
                        <Still
                            {...picture}
                            id="field-now"
                            className={styles.now}
                            minute={minute}
                        />
                        <Still
                            {...picture}
                            ref={dawn}
                            id="field-dawn"
                            className={styles.dawn}
                            minute={solar.rise}
                        />
                    </>
                )}
            </svg>
            <svg className={styles.sky} viewBox={viewBox}>
                <g ref={disc}>
                    <g className={styles.daytime}>
                        <SunDisc id="field-sun" />
                    </g>
                    <path
                        className={styles.nightly}
                        fill="var(--star)"
                        d="M-6-32A33 33 0 1 1-24 27Q18 18-6-32Z"
                    />
                </g>
            </svg>
            <canvas ref={canvas} {...scrub} />
            {noted && (
                <span className={styles.note}>
                    {note.map((line) => (
                        <span key={line}>{line} </span>
                    ))}
                </span>
            )}
        </div>
    );
}
