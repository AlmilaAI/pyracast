import type { Ref } from "react";
import type { SolarDay } from "@/features/public-site/solar";
import { fieldPaint } from "@/styles/tokens";
import {
    endOf,
    endWidth,
    glassOf,
    ground,
    poseOf,
    project,
    shadowOf,
    underOf,
    upright,
    type Farm,
    type Point,
} from "./farm";
import { between, cells, label } from "./paint";
import type { SunPath } from "./sun-path";
import { SunDisc } from "./sun-disc";

const at = ([x, y]: Point) => `${+x.toFixed(1)} ${+y.toFixed(1)}`;
const open = (points: readonly Point[]) => `M${points.map(at).join("L")}`;
const closed = (points: readonly Point[]) => `${open(points)}Z`;

/** The rows, the sun and the leader at one minute, as the canvas draws them by day. */
export function Still({
    ref,
    id,
    className,
    farm,
    solar,
    path,
    minute,
    leader,
}: {
    ref?: Ref<SVGGElement>;
    /** Apart from other pictures on the page. */
    id: string;
    className?: string;
    farm: Farm;
    solar: SolarDay;
    path: SunPath;
    minute: number;
    leader: boolean;
}) {
    const sun = solar.sunAt(minute);
    const pose = poseOf(farm, sun);
    const { rows, tables, pinned, height, step } = farm;
    const half = endWidth(farm) / 2;
    const { day } = fieldPaint;
    const faces = tables.map((table) => glassOf(table, pose));
    const faced = (silver: boolean) =>
        faces.filter((_, index) => tables[index]!.silver === silver);
    const [x, y] = path.pointAt(minute);
    const hold = pinned && leader ? faces[tables.indexOf(pinned)]! : null;
    const from = hold && between(hold[0], hold[2], 0.5);
    return (
        <g ref={ref} className={className}>
            <defs>
                <linearGradient
                    id={`${id}-glass`}
                    gradientUnits="userSpaceOnUse"
                    x1="0"
                    x2="0"
                    y1="120"
                    y2="550"
                >
                    <stop stopColor={day.glassFar} />
                    <stop offset="1" stopColor={day.glassNear} />
                </linearGradient>
                <clipPath id={`${id}-ground`}>
                    <path d={closed(ground)} />
                </clipPath>
                <g id={`${id}-end`}>
                    <path
                        stroke={day.post}
                        strokeWidth="8"
                        d={`M0 0V${height}`}
                    />
                    <path
                        stroke={day.rim}
                        strokeWidth="2"
                        d={`M-1 0V${height - 1}`}
                    />
                    <g
                        transform={`rotate(${((-sun.tilt * 180) / Math.PI).toFixed(1)})`}
                    >
                        <path
                            stroke={fieldPaint.module}
                            strokeWidth="6.8"
                            d={`M${-half} -1.6H${half}`}
                        />
                        <path
                            stroke={day.rim}
                            strokeWidth="2"
                            d={`M${-half} -4H${half}`}
                        />
                        <circle
                            r="5.2"
                            fill={fieldPaint.bearing}
                            stroke={day.rim}
                            strokeWidth="1.6"
                        />
                    </g>
                </g>
            </defs>
            {sun.alt > 0 && (
                <path
                    clipPath={`url(#${id}-ground)`}
                    fill={fieldPaint.shadow}
                    d={tables
                        .map((table) => closed(shadowOf(table, pose)))
                        .join("")}
                />
            )}
            <path
                stroke={day.steel}
                strokeWidth="4.5"
                d={rows
                    .flatMap(({ west, south, north, tables: count }) => [
                        open([
                            project(west, south, height),
                            project(west, north, height),
                        ]),
                        ...Array.from({ length: count + 1 }, (_, post) => {
                            const foot = south + post * step;
                            return open([
                                project(west, foot),
                                project(west, foot, height),
                            ]);
                        }),
                    ])
                    .join("")}
            />
            <path
                fill={day.side}
                d={tables.map((table) => closed(underOf(table, pose))).join("")}
            />
            <path
                id={`${id}-tables`}
                fill={`url(#${id}-glass)`}
                d={faced(false).map(closed).join("")}
            />
            <use href={`#${id}-tables`} stroke={day.edge} strokeWidth="2.6" />
            <use href={`#${id}-tables`} stroke={day.frame} strokeWidth="1.3" />
            <path
                fill={fieldPaint.silver}
                stroke={fieldPaint.silverFrame}
                strokeWidth="2.6"
                d={faced(true).map(closed).join("")}
            />
            <path
                stroke={day.grid}
                d={faces
                    .flatMap((face) => cells(face, 3, 2).map(open))
                    .join("")}
            />
            {rows.map((row) => {
                const { x: east, y: down, scale } = endOf(farm, row);
                return (
                    <use
                        key={row.west}
                        href={`#${id}-end`}
                        transform={`translate(${at([east, down])}) scale(${scale.toFixed(3)} ${(scale * upright).toFixed(3)})`}
                    />
                );
            })}
            {from && (
                <>
                    {[6, 2].map((strokeWidth) => (
                        <path
                            key={strokeWidth}
                            fill="none"
                            stroke={
                                strokeWidth === 6
                                    ? fieldPaint.silverFrame
                                    : fieldPaint.leader
                            }
                            strokeWidth={strokeWidth}
                            d={`M${at(from)}L${label.bend} ${label.y}H${label.end}`}
                        />
                    ))}
                    <circle
                        cx={from[0]}
                        cy={from[1]}
                        r="6"
                        fill={fieldPaint.leader}
                        stroke={fieldPaint.silverFrame}
                        strokeWidth="3"
                    />
                </>
            )}
            <g transform={`translate(${at([x, y])})`}>
                <SunDisc id={`${id}-sun`} />
            </g>
        </g>
    );
}
