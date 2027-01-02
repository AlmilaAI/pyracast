import type { ReactNode } from "react";
import { ground, onPlot, plot, type Quad } from "./farm";
import styles from "./solar-field.module.css";

const times = (count: number) => Array.from({ length: count }, (_, i) => i);

function At({
    x,
    y,
    scale = 1,
    children,
}: {
    x: number;
    y: number;
    scale?: number;
    children: ReactNode;
}) {
    return <g transform={`translate(${x} ${y}) scale(${scale})`}>{children}</g>;
}

const rounded = (west: number, north: number) => {
    const [x, y] = onPlot(west, north);
    return `${Math.round(x)} ${Math.round(y)}`;
};

// The same scatter on the server and in every browser.
function scatter() {
    let seed = 74;
    const random = (below: number) => {
        seed = (seed * 16807) % 2147483647;
        return Math.floor((seed / 2147483647) * below);
    };
    const stars = times(68).map(() => ({
        cx: random(990),
        cy: random(160),
        r: random(2) + 0.7,
        opacity: (random(6) + 3) / 10,
    }));
    const somewhere = () => rounded(random(826) - 413, random(1215) - 1172);
    const stones = times(325).map(() => `M${somewhere()}h${random(7) + 1}`);
    const grass = times(110).map(() => `M${somewhere()}l-2 -3m2 3 3 -4`);
    return { stars, stones: stones.join(""), grass: grass.join("") };
}
const { stars, stones, grass } = scatter();

const line = (points: Quad) =>
    `M${points.map(([x, y]) => `${x.toFixed(1)} ${y.toFixed(1)}`).join("L")}Z`;
const road = line(plot(448, -1245, 85));
const soil = line(ground);

function Fence({
    from: [west, north],
    by: [across, along],
    posts,
}: {
    from: readonly [number, number];
    by: readonly [number, number];
    posts: number;
}) {
    const feet = times(posts + 1).map((i) =>
        onPlot(west + (across * i) / posts, north + (along * i) / posts),
    );
    const rail = (up: number) =>
        `M${feet.map(([x, y]) => `${x.toFixed(1)} ${(y - up).toFixed(1)}`).join("L")}`;
    return (
        <>
            <path
                fill="none"
                stroke="var(--steel)"
                strokeWidth="1.2"
                d={rail(5) + rail(10)}
            />
            <path
                stroke="var(--wire)"
                strokeWidth="1.7"
                d={feet
                    .map(([x, y]) => `M${Math.round(x)} ${Math.round(y)}v-13`)
                    .join("")}
            />
        </>
    );
}

function Tree({ x, y, scale }: { x: number; y: number; scale: number }) {
    return (
        <At x={x} y={y} scale={scale}>
            <path d="M-5 1L0-2 5 1 0 2Z" fill="var(--steel)" opacity=".65" />
            <path stroke="var(--wire)" strokeWidth="2" d="M0 0v-10" />
            <path fill="var(--pine)" d="M0-41Q14-2 0-5Q-14-2 0-41" />
            <path
                fill="var(--leaf)"
                d="M0-41Q-12-5 0-5L-2-12 1-11-3-20 0-18Z"
            />
        </At>
    );
}

function Crew() {
    return (
        <g className={styles.daytime} transform="rotate(-7.1)">
            <ellipse
                fill="var(--shade)"
                opacity=".23"
                cx="23"
                cy="5"
                rx="30"
                ry="4"
            />
            <path
                stroke="var(--shade)"
                strokeWidth="4"
                strokeDasharray="7 25"
                d="M3 6h44"
            />
            <path
                fill="var(--road)"
                stroke="var(--steel)"
                d="M-4 4v-16l-6-8h36l8 5h5l12 10v8Z"
            />
            <path fill="var(--land)" d="M-9-19h34l7 7H-3Z" />
            <path fill="var(--shade)" d="M30-15h9l10 9h-9ZM30-12l7 7h-7Z" />
            <path fill="var(--panel)" d="M-4-3h44l-6 4H-4Z" />
            <path fill="var(--lamp)" d="M46-4h5v4h-5Z" />
            <path stroke="var(--steel)" d="M26-12V4M39-4V3M0-17h23M3-15h21" />
            {times(2).map((i) => (
                <At key={i} x={66 + i * 11} y={4 - i * 3}>
                    <ellipse
                        rx="8"
                        ry="2.5"
                        cx="5"
                        fill="var(--shade)"
                        opacity=".4"
                    />
                    <path
                        stroke="var(--shade)"
                        strokeWidth="2.2"
                        d="M-1-8l-2 8M1-8l2 8M-4-12l-1 6M4-12l2 5"
                    />
                    <path
                        fill="var(--amber)"
                        stroke="var(--wire)"
                        d="M-3-13h6v7h-6Z"
                    />
                    <path stroke="var(--white)" d="M-3-9h6" />
                    <circle cy="-15" r="2.4" fill="var(--shade)" />
                    <path stroke="var(--white)" strokeWidth="3" d="M-3-17h6" />
                </At>
            ))}
        </g>
    );
}

function Tower() {
    return (
        <g
            fill="none"
            stroke="var(--wire)"
            strokeWidth="1.6"
            strokeLinejoin="round"
        >
            <path d="M-19 0l16-126 3-15 4 15L19 0M-19 0l34-25h-30L17-3M-15-25l26-24h-22l26 24M-11-49l20-21h-18l20 21M-9-70l16-21H-7L9-70M-7-91l12-20H-5L7-91M-5-111l8-15h-6l8 15" />
            {times(3).map((i) => (
                <At key={i} x={0} y={-119 + i * 21}>
                    <path d="M-34 0L0-18 34 0H-34l24-6h20l24 6" />
                    <path
                        strokeWidth="3.5"
                        strokeDasharray="1.6 1"
                        d="M-29 0v9M29 0v9"
                    />
                </At>
            ))}
            <path strokeWidth="5" d="M-19-4v6M19-4v6" />
        </g>
    );
}

function Substation() {
    return (
        <>
            <path
                fill="var(--steel)"
                opacity=".35"
                d="M-12-20L75-5 84 16 0 8Z"
            />
            <g transform="matrix(1 -.105 0 1 0 0)" stroke="var(--wire)">
                <path
                    d="M13-30V-61H76v30M12-53h65M23-57v27M67-57v27"
                    strokeWidth="2"
                    fill="none"
                />
                {times(5).map((i) => (
                    <path
                        key={i}
                        d={`M${19 + i * 12}-66v10`}
                        strokeWidth="4"
                        strokeDasharray="1.5 1"
                    />
                ))}
                <path fill="var(--steel)" d="M0 0l-13-25v-29l13 24Z" />
                <path fill="var(--hut)" d="M0 0v-30h74V0Z" />
                <path fill="var(--road)" d="M-2-29l-13-27h77l14 27Z" />
                <path fill="var(--door)" d="M8-1v-23h20v23ZM32-1v-23h18v23Z" />
                <path fill="var(--lamp)" d="M9-23h18v5H9ZM33-23h16v5H33Z" />
                <path d="M56-23h14m0 3H56m0 3h14m0 3H56m0 3h14m0 3H56" />
            </g>
        </>
    );
}

const trees = [
    [177, 233, 0.86],
    [191, 231, 1.15],
    [206, 229, 0.67],
    [582, 175, 0.81],
    [594, 173, 0.63],
    [44, 505, 1.07],
    [59, 501, 0.71],
    [240, 620, 0.81],
    [254, 617, 0.62],
    [393, 590, 1.06],
    [410, 587, 0.8],
    [424, 585, 0.63],
    [906, 345, 0.8],
    [920, 344, 1.1],
    [936, 341, 0.73],
] as const;

/** Everything that stands still: plot, fence, trees, crew, lines and the night's stars. */
export function Ground() {
    return (
        <>
            <g className={styles.nightly} fill="var(--star)">
                {stars.map((star, index) => (
                    <circle key={index} {...star} />
                ))}
            </g>
            <path
                d={road}
                fill="var(--road)"
                stroke="var(--road)"
                strokeLinejoin="round"
                strokeWidth="15"
            />
            <path
                d={road}
                fill="none"
                stroke="var(--steel)"
                strokeOpacity=".5"
            />
            <path d={soil} fill="var(--soil)" />
            <path
                stroke="var(--land)"
                strokeWidth="17"
                opacity=".65"
                d="M66 270L811 165M95 612L911 487"
            />
            <path
                stroke="var(--stone)"
                strokeWidth="1.4"
                opacity=".72"
                d={stones}
            />
            <path
                fill="none"
                stroke="var(--pine)"
                strokeWidth="1.3"
                opacity=".75"
                d={grass}
            />
            <g opacity=".7">
                <Fence from={[-426, -1215]} by={[852, 0]} posts={28} />
                <Fence from={[-426, -1215]} by={[0, 1269]} posts={18} />
                <Fence from={[426, -1215]} by={[0, 1269]} posts={18} />
                <Fence from={[-426, 54]} by={[399, 0]} posts={12} />
                <Fence from={[27, 54]} by={[399, 0]} posts={12} />
            </g>
            <At x={313} y={211}>
                <Crew />
            </At>
            {trees.map(([x, y, scale]) => (
                <Tree key={x} x={x} y={y} scale={scale} />
            ))}
            <g stroke="var(--wire)" fill="none" strokeWidth="1.35">
                {times(3).map((i) => (
                    <path
                        key={i}
                        d={`M${747 + i * 17} ${506 + i * 3}Q${914 + i * 10} ${526 + i * 4} 956 ${359 + i * 19}M1010 ${359 + i * 19}Q1090 ${415 + i * 19} 1440 ${204 + i * 22}`}
                    />
                ))}
            </g>
            <At x={983} y={460} scale={0.92}>
                <Tower />
            </At>
            <At x={742} y={571}>
                <Substation />
            </At>
        </>
    );
}
