import { useClientEnabled } from "@/features/public-site/calculator-parts";
import type { Charge } from "@/lib/kupst";
import { decimal, money } from "@/lib/content/figures";
import { linearScale, linePath, svgPoints, type Point } from "../drawing";
import { DragRange } from "../drag-range";
import { expectedCentre, type Cloud } from "./model";
import styles from "./page.module.css";

function Sky({
    cloud,
    position,
}: {
    cloud: Cloud;
    position: (value: number) => number;
}) {
    const x = position(cloud.centre) + "%";
    const predicted = cloud.mode === "late";
    const absent = cloud.mode === "absent";
    const outline =
        "M-43 51a14 14 0 0 1-1-28 19 19 0 0 1 19-14 24 24 0 0 1 39 0 18 18 0 0 1 26 13 15 15 0 1 1 2 29Z";
    return (
        <svg width="100%" height="100%" overflow="visible">
            <defs>
                <radialGradient id="sunlight">
                    <stop stopColor="var(--amber)" />
                    <stop offset="1" stopColor="var(--amber)" stopOpacity="0" />
                </radialGradient>
                <linearGradient id="vapour" x2="0" y2="1">
                    <stop stopColor="white" />
                    <stop offset=".48" stopColor="var(--teal-65)" />
                    <stop offset="1" stopColor="var(--green-286)" />
                </linearGradient>
                <radialGradient id="wisp">
                    <stop stopColor="white" />
                    <stop offset="1" stopColor="white" stopOpacity="0" />
                </radialGradient>
                <path id="cloud" d={outline} />
            </defs>
            <svg viewBox="0 0 800 210" preserveAspectRatio="none">
                <path
                    d="M-60 155Q380 -40 860 125"
                    stroke="var(--amber-755)"
                    strokeOpacity=".5"
                    strokeDasharray="2 4"
                    fill="none"
                />
                <path
                    fill="var(--teal-729)"
                    opacity=".11"
                    d="M0 132l42 7 38 -15 45 24 80 -8 40 20 44 -12 49 19 102 -63 21 4 28 -12 60 27 60 -8 78 -28 33 17 43 -4 38 17v100H0Z"
                />
                <path
                    fill="var(--teal-729)"
                    opacity=".23"
                    d="M0 161l64 -14 37 27 79 -23 70 32 104 -44 29 9 68 -14 27 8 35 -17 52 11 32 22 34 5 87 -28 62 20 20 -4v60H0Z"
                />
            </svg>
            <circle cx="55%" cy="54" r="92" fill="url(#sunlight)" />
            <circle cx="55%" cy="54" r="33" fill="var(--amber)" />
            {predicted && (
                <g transform="translate(0 14)">
                    <use
                        href="#cloud"
                        x={position(expectedCentre) + "%"}
                        stroke="currentColor"
                        strokeDasharray="4 3"
                        fill="none"
                    />
                    <text
                        textAnchor="middle"
                        x={position(expectedCentre) + "%"}
                        y="40"
                    >
                        Planda
                    </text>
                </g>
            )}
            {!absent && (
                <svg x={x} overflow="visible">
                    <path
                        d="M-39 64L-62 300H62L39 64Z"
                        fill="var(--forest)"
                        opacity=".12"
                    />
                </svg>
            )}
            <use
                href="#cloud"
                x={x}
                y="14"
                fill={absent ? "none" : "url(#vapour)"}
                stroke={absent ? "currentColor" : "none"}
                strokeDasharray="4 3"
            />
            {!absent && (
                <g>
                    <circle
                        cx={x}
                        cy="29"
                        r="21"
                        transform="translate(-7)"
                        fill="url(#wisp)"
                    />
                    <circle
                        cx={x}
                        cy="38"
                        r="14"
                        transform="translate(24)"
                        fill="url(#wisp)"
                    />
                </g>
            )}
            <g className={styles.dragHint}>
                <rect
                    x={x}
                    y="65"
                    transform="translate(-21)"
                    width="42"
                    height="20"
                    rx="10"
                    fill="currentColor"
                />
                <text x={x} y="80" fill="white" textAnchor="middle">
                    ← →
                </text>
            </g>
        </svg>
    );
}

function Histogram({ rows, selected }: { rows: Charge[]; selected: number }) {
    const high = Math.max(
        1,
        ...rows.flatMap((c) => [c.planMwh + c.toleranceMwh, c.producedMwh]),
    );
    const low = Math.min(0, ...rows.map((c) => c.producedMwh));
    const y = linearScale([low, high], [100, 2]);
    const w = 100 / rows.length;
    function path(side: number) {
        return rows.flatMap((c, i): Point[] => {
            const height = y(c.planMwh + side * c.toleranceMwh);
            return [
                [i * w, height],
                [(i + 1) * w, height],
            ];
        });
    }
    return (
        <svg
            className={styles.histogram}
            viewBox="0 0 100 100"
            preserveAspectRatio="none"
        >
            <defs>
                <linearGradient id="output" x2="0" y2="1">
                    <stop stopColor="var(--teal-708)" />
                    <stop offset="1" stopColor="var(--forest)" />
                </linearGradient>
                <pattern
                    id="excess"
                    patternUnits="userSpaceOnUse"
                    width="1"
                    height="5"
                >
                    <rect width="1" height="5" fill="var(--amber)" />
                    <path
                        d="M0 5L1 0"
                        stroke="var(--amber-755)"
                        strokeWidth=".9"
                        vectorEffect="non-scaling-stroke"
                    />
                </pattern>
            </defs>
            {rows.map((c, i) => {
                const actual = y(c.producedMwh);
                const edge = y(
                    c.planMwh +
                        (c.producedMwh > c.planMwh ? 1 : -1) * c.toleranceMwh,
                );
                const x = (i + 0.075) * w;
                return (
                    <g key={i}>
                        <rect
                            x={x}
                            width={w * 0.85}
                            y={Math.min(actual, y(0))}
                            height={Math.abs(actual - y(0))}
                            fill="url(#output)"
                        />
                        {c.beyondToleranceMwh > 0 && (
                            <rect
                                x={x}
                                width={w * 0.85}
                                y={Math.min(actual, edge)}
                                height={Math.abs(edge - actual)}
                                fill="url(#excess)"
                                stroke="var(--amber-755)"
                                vectorEffect="non-scaling-stroke"
                            />
                        )}
                        {i === selected && (
                            <rect
                                x={x}
                                width={w * 0.85}
                                y="0"
                                height="100"
                                fill="white"
                                opacity=".1"
                            />
                        )}
                    </g>
                );
            })}
            <polygon
                points={svgPoints([...path(1), ...path(-1).reverse()])}
                fill="white"
                fillOpacity=".4"
                stroke="currentColor"
                strokeOpacity=".5"
                vectorEffect="non-scaling-stroke"
            />
            <path
                d={linePath(path(0))}
                fill="none"
                stroke="currentColor"
                strokeWidth="2"
                vectorEffect="non-scaling-stroke"
            />
        </svg>
    );
}

export function Scene({
    stale,
    rows,
    cloud,
    first,
    unit,
    selected,
    move,
    select,
}: {
    stale: boolean;
    rows: Charge[];
    cloud?: Cloud;
    first: number;
    unit: "Saat" | "Satır";
    selected: number;
    move: (value: number) => void;
    select: (index: number) => void;
}) {
    const position = linearScale(
        [first - 0.5, first + rows.length - 0.5],
        [0, 100],
    );
    const max = Math.max(1, ...rows.map((c) => c.amount));
    const dense = rows.length > 10;
    const Cell = useClientEnabled() ? "button" : "div";
    return (
        <div className={styles.scene} id="sahne" data-stale={stale}>
            <div className={styles.sky} data-sheet={!cloud}>
                <div aria-hidden="true">
                    {cloud && <Sky cloud={cloud} position={position} />}
                    <Histogram rows={rows} selected={selected} />
                </div>
                {cloud && (
                    <div className={styles.handle}>
                        <DragRange
                            label="Bulutu sürükleyin"
                            min={first}
                            max={first + rows.length - 1}
                            step={0.1}
                            value={cloud.centre}
                            valueText={`Saat ${Math.round(cloud.centre)}, ${money(rows[Math.round(cloud.centre) - first]!.amount)}`}
                            onChange={move}
                        />
                    </div>
                )}
            </div>
            <div className={styles.hours} data-dense={dense}>
                {rows.map((c, i) => {
                    const label = String(first + i).padStart(2, "0");
                    return (
                        <Cell
                            type={Cell === "button" ? "button" : undefined}
                            key={i}
                            title={money(c.amount)}
                            data-active={selected === i}
                            aria-pressed={
                                Cell === "button" ? selected === i : undefined
                            }
                            onClick={() => select(i)}
                        >
                            <span>
                                <span className={styles.reader}>{unit} </span>
                                <span
                                    className={
                                        dense && i % 3 !== 0
                                            ? styles.reader
                                            : undefined
                                    }
                                >
                                    {label}
                                </span>
                                <span className={styles.reader}>
                                    , {money(c.amount)}
                                </span>
                            </span>
                            {c.amount > 0 && (
                                <>
                                    <svg
                                        width="100%"
                                        height={Math.max(
                                            3,
                                            Math.round((26 * c.amount) / max),
                                        )}
                                        aria-hidden="true"
                                    >
                                        <rect
                                            width="100%"
                                            height="100%"
                                            rx="2"
                                            fill="var(--amber)"
                                            stroke="var(--amber-755)"
                                        />
                                    </svg>
                                    {!dense && (
                                        <b aria-hidden="true">
                                            <span>
                                                {c.amount < 1
                                                    ? "<1"
                                                    : decimal(
                                                          Math.round(c.amount),
                                                      )}
                                            </span>
                                            <span>{money(c.amount)}</span>
                                        </b>
                                    )}
                                </>
                            )}
                        </Cell>
                    );
                })}
            </div>
            <div className={styles.legend}>
                <span>Plan ve tolerans</span>
                <span>Üretim</span>
                <span>Ödenen fark</span>
            </div>
        </div>
    );
}
