import type { ReactNode } from "react";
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

/** A point of the plot, which leans with the rows. */
const plot = (x: number, y: number) =>
    [Math.round(74 + x + 0.425 * y), Math.round(240 - 0.17 * x + y)] as const;

// The same scatter on the server and in every browser.
function scatter() {
    let seed = 74;
    const random = (below: number) => {
        seed = (seed * 16807) % 2147483647;
        return Math.floor((seed / 2147483647) * below);
    };
    let grass = "";
    let stones = "";
    for (let i = 0; i < 490; i++) {
        const [x, y] = plot(random(742) - 67, random(424) - 45);
        if (i % 4) stones += `M${x} ${y}l${random(6) + 1} -1`;
        else grass += `M${x} ${y}l-2 -3m2 3 2 -5`;
    }
    const stars = times(71).map(() => ({
        cx: random(999),
        cy: random(155),
        r: random(2) + 0.6,
        opacity: (random(7) + 3) / 10,
    }));
    return { grass, stones, stars };
}
const { grass, stones, stars } = scatter();

function Fence({
    from: [x, y],
    by: [dx, dy],
    posts,
}: {
    from: readonly [number, number];
    by: readonly [number, number];
    posts: number;
}) {
    const [ax, ay] = plot(x, y);
    const [bx, by] = plot(x + dx, y + dy);
    const uprights = times(posts + 1)
        .map((i) => plot(x + (dx * i) / posts, y + (dy * i) / posts))
        .map(([px, py]) => `M${px} ${py}v-10`)
        .join("");
    return (
        <>
            <path
                stroke="var(--wire)"
                opacity=".7"
                strokeWidth="1.4"
                d={uprights}
            />
            <path
                fill="none"
                stroke="var(--steel)"
                strokeWidth=".9"
                d={`M${ax} ${ay - 9}L${bx} ${by - 9}M${ax} ${ay - 4}L${bx} ${by - 4}`}
            />
        </>
    );
}

function Tree({ x, y, scale }: { x: number; y: number; scale: number }) {
    return (
        <At x={x} y={y} scale={scale}>
            <path d="M-4 0L15-2 6 2Z" fill="var(--steel)" opacity=".65" />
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
        <g className={styles.daytime} transform="rotate(-9.65)">
            <path fill="var(--shade)" opacity=".26" d="M-8 4h65l19 9H4Z" />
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
            <path fill="var(--steel)" opacity=".35" d="M0 0l68-12 56 7L32 6Z" />
            <g transform="matrix(1 -.17 0 1 0 0)" stroke="var(--wire)">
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

/** Everything that stands still: plot, fence, trees, crew, lines and the night's stars. */
export function Ground() {
    return (
        <g transform="translate(0 26)">
            <g className={styles.nightly} fill="var(--star)">
                {stars.map((star, index) => (
                    <circle key={index} {...star} />
                ))}
            </g>
            <g
                className={styles.daytime}
                transform="translate(-24 -65)"
                fill="none"
                strokeWidth="1.45"
                strokeLinecap="round"
            >
                <path
                    d="M69 82q6-4 12 1 4-8 12-9M102 64q7-2 11 2 3-7 9-7M94 92q6-2 9 1 4-6 9-7"
                    stroke="var(--steel)"
                />
            </g>
            <Tree x={37} y={194} scale={0.83} />
            <Tree x={53} y={195} scale={1.15} />
            <Tree x={67} y={191} scale={0.64} />
            <Tree x={823} y={180} scale={0.79} />
            <Tree x={839} y={191} scale={1.1} />
            <Tree x={854} y={204} scale={0.75} />
            <g transform="matrix(1 -.17 .425 1 74 240)">
                <rect
                    x="-74"
                    y="-53"
                    width="758"
                    height="440"
                    rx="16"
                    fill="var(--road)"
                />
                <rect
                    x="-64"
                    y="-44"
                    width="737"
                    height="422"
                    rx="10"
                    stroke="var(--track)"
                    fill="none"
                    strokeWidth="2"
                />
                <rect
                    x="-54"
                    y="-33"
                    width="718"
                    height="401"
                    fill="var(--soil)"
                />
                <path
                    d="M-52-18H664M-52 352H664"
                    stroke="var(--land)"
                    strokeWidth="30"
                />
                <path
                    fill="none"
                    stroke="var(--track)"
                    strokeWidth="3"
                    opacity=".6"
                    d={times(7)
                        .map((i) => `M-53 ${i * 56}h716`)
                        .join("")}
                />
            </g>
            <path
                stroke="var(--stone)"
                strokeWidth="1.6"
                opacity=".62"
                d={stones}
            />
            <path
                stroke="var(--pine)"
                strokeWidth="1.3"
                opacity=".54"
                d={grass}
            />
            <Fence from={[-54, -33]} by={[718, 0]} posts={25} />
            <Fence from={[-54, -33]} by={[0, 401]} posts={13} />
            <Fence from={[664, -33]} by={[0, 401]} posts={13} />
            <Fence from={[-54, 368]} by={[274, 0]} posts={10} />
            <Fence from={[296, 368]} by={[368, 0]} posts={13} />
            <At x={181} y={165} scale={0.97}>
                <Crew />
            </At>
            <Tree x={112} y={529} scale={1.2} />
            <Tree x={96} y={522} scale={0.83} />
            <Tree x={127} y={534} scale={0.67} />
            <Tree x={813} y={563} scale={1.15} />
            <Tree x={829} y={558} scale={0.79} />
            <g stroke="var(--wire)" fill="none" strokeWidth="1.25">
                {times(3).map((i) => (
                    <path
                        key={i}
                        d={`M${521 + i * 24} ${545 - i * 4}Q712 ${560 + i * 14} 916 ${420 + i * 21}M974 ${420 + i * 21}Q1080 ${393 + i * 19} 1230 ${292 + i * 15}`}
                    />
                ))}
            </g>
            <At x={502} y={615}>
                <Substation />
            </At>
            <At x={945} y={530}>
                <Tower />
            </At>
            <g className={styles.nightly} fill="var(--lamp)">
                {times(5).map((i) => (
                    <circle
                        key={i}
                        cx={166 + i * 175}
                        cy={610 - i * 30}
                        r="2.5"
                    />
                ))}
            </g>
        </g>
    );
}
