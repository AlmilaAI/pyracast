"use client";

import { memo, useEffect, useMemo, useRef, useState } from "react";
import type { SolarDay } from "@/features/public-site/solar";
import { skyAt, type Sky } from "../example-day";
import { useScrub } from "../scrub";
import { Ground } from "./ground";
import {
    layoutOf,
    minuteAt,
    stage,
    sunPath,
    sunPoint,
    type Layout,
} from "./layout";
import { mountPanels } from "./panels";
import texture from "./panels.webp";
import styles from "./solar-field.module.css";

const viewBox = `0 0 ${stage.width} ${stage.height}`;

/** The footings of the panels; the part of a panel that never turns. */
function Footings({ layout: { rows, panels } }: { layout: Layout }) {
    const long = Math.round(196 / rows);
    const wide = Math.round(long * 0.425);
    return (
        <path
            fill="none"
            stroke="var(--wire)"
            strokeWidth="2.5"
            d={panels
                .map(
                    ({ x, y }) =>
                        `M${Math.round(x) - wide} ${Math.round(y) - long}l${2 * wide} ${2 * long}m-4 -7v11`,
                )
                .join("")}
        />
    );
}

/** The panels as drawn by the server, until the canvas has its texture. */
function StillPanels({ layout, tilt }: { layout: Layout; tilt: number }) {
    const turned = `matrix(${Math.cos(tilt) + 0.127 * Math.sin(tilt)} ${-0.3 * Math.sin(tilt)} 0 1 0 0)`;
    return (
        <>
            <defs>
                <linearGradient id="field-glass" x2=".25" y2="1">
                    <stop className={styles.glassTop} />
                    <stop offset=".52" className={styles.glassMiddle} />
                    <stop offset="1" className={styles.glassBase} />
                </linearGradient>
                <g id="field-panel">
                    <path
                        d="M-42-19h84v39h-84Z"
                        fill="inherit"
                        stroke="var(--white)"
                    />
                    <path
                        d="M-28-19v39M-14-19v39M0-19v39M14-19v39M28-19v39M-42-9h84M-42 0h84M-42 10h84"
                        stroke="var(--star)"
                        strokeWidth=".9"
                    />
                </g>
            </defs>
            {layout.panels.map(({ x, y, face }, index) => (
                <g
                    key={index}
                    transform={`matrix(${7 / layout.columns} ${(-0.17 * 7) / layout.columns} ${(0.425 * 7) / layout.rows} ${7 / layout.rows} ${Math.round(x)} ${Math.round(y)})`}
                >
                    <path
                        fill="var(--shade)"
                        opacity=".32"
                        d="M-39-10h84v39h-84Z"
                    />
                    <path
                        d="M0 10v18M-42 22h84"
                        stroke="var(--shade)"
                        strokeWidth="3"
                    />
                    <use
                        href="#field-panel"
                        transform={turned}
                        fill={
                            face === 3 ? "var(--silver)" : "url(#field-glass)"
                        }
                    />
                </g>
            ))}
        </>
    );
}

const rays = Array.from({ length: 60 }, (_, index) => {
    const angle = (index * Math.PI) / 30;
    const [x, y] = [Math.cos(angle), Math.sin(angle)];
    const length = index % 5 ? 42 : 47;
    return `M${Math.round(x * 36)} ${Math.round(y * 36)}L${Math.round(x * length)} ${Math.round(y * length)}`;
}).join("");

const SunAndMoon = memo(function SunAndMoon() {
    return (
        <>
            <defs>
                <linearGradient id="field-sun" x2="0" y2="1">
                    <stop className={styles.sunTop} />
                    <stop offset="1" className={styles.sunBase} />
                </linearGradient>
            </defs>
            <g className={styles.daytime}>
                <path
                    fill="none"
                    stroke="var(--sun-base)"
                    strokeWidth="1.9"
                    d={rays}
                />
                <circle r="31" fill="url(#field-sun)" />
            </g>
            <path
                className={styles.nightly}
                fill="var(--star)"
                d="M-6-32A33 33 0 1 1-24 27Q18 18-6-32Z"
            />
        </>
    );
});

const Scene = memo(function Scene({
    solar,
    layout,
}: {
    solar: SolarDay;
    layout: Layout;
}) {
    return (
        <>
            <Ground />
            <Footings layout={layout} />
            <polyline
                className={styles.daytime}
                points={sunPath(solar)}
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
 * The picture over the clock: one panel for each compared plant, turned for the sun at `minute`.
 * `smooth` is false while the visitor drags: then it follows at once. It hands a drag over the
 * field to `onSeek` and tells `onSky` which sky it shows; the page works without either.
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
    /** Lines beside the silver panel. */
    note?: readonly string[];
    onSeek: (minute: number, dragging: boolean) => void;
    onSky: (sky: Sky) => void;
}) {
    const canvas = useRef<HTMLCanvasElement>(null);
    const [panels, setPanels] = useState<ReturnType<typeof mountPanels>>(null);
    const layout = useMemo(() => layoutOf(plants, closer), [plants, closer]);
    const sun = useMemo(() => solar.sunAt(minute), [solar, minute]);
    const sky = skyAt(solar, minute);
    const disc = sky === "night" ? { x: 510, y: 65 } : sunPoint(solar, minute);
    const drag = useScrub((share, dragging) =>
        onSeek(minuteAt(solar, share), dragging),
    );

    useEffect(() => {
        const target = canvas.current!;
        const picture = new Image();
        let mounted: ReturnType<typeof mountPanels> = null;
        let gone = false;
        picture.src = texture.src;
        picture.decode().then(
            () => {
                if (gone) return;
                mounted = mountPanels(target, picture, layout);
                setPanels(mounted);
            },
            // Without the texture the still picture stays.
            () => {},
        );
        return () => {
            gone = true;
            mounted?.unmount();
            setPanels(null);
        };
    }, [layout]);
    useEffect(() => panels?.show(sun, smooth), [panels, sun, smooth]);
    useEffect(() => onSky(sky), [sky, onSky]);

    const { pinned } = layout;
    return (
        <div
            className={styles.field}
            data-sky={sky}
            data-drawn={panels ? "" : undefined}
            {...(label
                ? { role: "img", "aria-label": label }
                : { "aria-hidden": true })}
        >
            <svg viewBox={viewBox}>
                <Scene solar={solar} layout={layout} />
                {!panels && <StillPanels layout={layout} tilt={sun.tilt} />}
            </svg>
            <svg viewBox={viewBox}>
                <g transform={`translate(${disc.x} ${disc.y})`}>
                    <SunAndMoon />
                </g>
            </svg>
            <canvas ref={canvas} {...drag} />
            {pinned && note && (
                <>
                    <svg className={styles.pointer} viewBox={viewBox}>
                        {["var(--white)", "var(--leader)"].map(
                            (stroke, index) => (
                                <g
                                    key={stroke}
                                    stroke={stroke}
                                    strokeWidth={index ? 2 : 6}
                                    fill="none"
                                >
                                    <path
                                        d={`M${pinned.x} ${pinned.y}l12 30L819 281`}
                                    />
                                    <path
                                        className={styles.tail}
                                        d="M819 281H857"
                                    />
                                </g>
                            ),
                        )}
                        <circle
                            cx={pinned.x}
                            cy={pinned.y}
                            r="6"
                            stroke="var(--white)"
                            strokeWidth="3"
                            fill="var(--leader)"
                        />
                    </svg>
                    <span className={styles.note}>
                        {note.map((line) => (
                            <span key={line}>{line} </span>
                        ))}
                    </span>
                </>
            )}
        </div>
    );
}
