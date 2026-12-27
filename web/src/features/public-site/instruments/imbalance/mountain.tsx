import { energy } from "@/lib/content/figures";
import { linePath, linearScale, type Point } from "../drawing";
import { DragRange } from "../drag-range";
import { perUnit, profile, tl, type Result } from "./model";
import css from "./page.module.css";

export function Mountain({
    result,
    seller,
    move,
}: {
    result: Result;
    seller: boolean;
    move: (n: number) => void;
}) {
    const { hour, settlement, charge, im } = result;
    const { producedMwh: actual, soldMwh: sold, planMwh: plan } = hour;
    const span = Math.ceil(Math.max(1, 1.6 * sold, 1.6 * plan, actual));
    const low = Math.min(0, Math.floor(actual));
    const { short, long } = perUnit(hour, im);
    const { cost, loss } = profile(result, span, low);
    const depth = Math.max(1, ...[...cost, ...loss].map(([, v]) => v));
    const x = linearScale([low, span], [0, 100]);
    const y = linearScale([0, depth], [0, 76]);
    const ridge = (points: Point[]) =>
        linePath(points.map(([at, v]) => [x(at), y(v)]));
    const sun = x(actual) + "%";
    const edge = x(actual) < 18 ? 1 : x(actual) > 82 ? -1 : 0;
    const amount = (value: number, side: number, shift: number) => (
        <text
            x={sun}
            y={104 + y(value) * 1.42 + 4 + (edge ? shift : 0)}
            dx={(edge || side) * 11}
            textAnchor={(edge || side) < 0 ? "end" : "start"}
            stroke="var(--white)"
            strokeWidth="3"
            paintOrder="stroke"
            fill="var(--forest)"
        >
            {tl(value)}
        </text>
    );
    const outward = x(actual) > 50 ? -1 : 1;
    const label = (at: number, name: string, top: number, color: string) => {
        const position = x(at) + "%";
        const sign = x(at) > 50 ? -1 : 1;
        return (
            <g fill={color}>
                {top > 30 && (
                    <>
                        <line
                            x1={position}
                            x2={position}
                            y1={top - 10}
                            y2="104"
                            stroke={color}
                            strokeWidth="2"
                        />
                        <svg
                            x={position}
                            y={top - 10}
                            width="1"
                            height="1"
                            overflow="visible"
                        >
                            <path
                                d={
                                    linePath([
                                        [0, 0],
                                        [13 * sign, 5],
                                        [0, 10],
                                    ]) + "Z"
                                }
                            />
                        </svg>
                    </>
                )}
                <text
                    stroke="var(--amber-65)"
                    strokeWidth="3"
                    paintOrder="stroke"
                    x={position}
                    y={top}
                    dx={(top > 30 ? 18 : 28) * sign}
                    textAnchor={sign < 0 ? "end" : "start"}
                >
                    {name} {energy(at)}
                </text>
            </g>
        );
    };
    return (
        <div className={css.sky}>
            <svg
                width="100%"
                height="246"
                aria-hidden="true"
                overflow="visible"
            >
                <defs>
                    <radialGradient id="glow">
                        <stop stopColor="var(--amber)" stopOpacity=".42" />
                        <stop
                            offset="1"
                            stopColor="var(--amber)"
                            stopOpacity="0"
                        />
                    </radialGradient>
                </defs>
                <circle cx={sun} cy="35" r="84" fill="url(#glow)" />
                <svg
                    width="100%"
                    height="142"
                    y="104"
                    viewBox="0 0 100 100"
                    preserveAspectRatio="none"
                >
                    <defs>
                        <linearGradient id="slope" x2="0" y2="1">
                            <stop stopColor="var(--teal-708)" />
                            <stop offset="1" stopColor="var(--forest)" />
                        </linearGradient>
                    </defs>
                    {charge && (
                        <>
                            <path
                                d={ridge(cost) + " V100 H0 Z"}
                                fill="var(--green-286)"
                            />
                            <path
                                d={ridge(cost)}
                                fill="none"
                                stroke="var(--accent)"
                                strokeWidth="2"
                                strokeDasharray="3 3"
                                vectorEffect="non-scaling-stroke"
                            />
                        </>
                    )}
                    {seller && (
                        <path
                            d={ridge(loss) + " V100 H0 Z"}
                            fill="url(#slope)"
                        />
                    )}
                </svg>

                <line
                    x1="0"
                    x2="100%"
                    y1="104"
                    y2="104"
                    stroke="var(--green-247)"
                />
                <line
                    x1={sun}
                    x2={sun}
                    y1="28"
                    y2={
                        104 +
                        1.42 *
                            y(
                                Math.max(
                                    seller ? settlement.netLoss : 0,
                                    charge?.amount ?? 0,
                                ),
                            )
                    }
                    stroke="var(--amber)"
                    strokeWidth="3"
                />
                <circle
                    cx={sun}
                    cy="26"
                    r="18"
                    stroke="var(--amber-684)"
                    fill="var(--white)"
                />
                <circle cx={sun} cy="26" r="15" fill="var(--amber)" />
                <svg x={sun} width="1" height="1" overflow="visible">
                    <path
                        d="M-6 22l-4 4 4 4M6 22l4 4-4 4"
                        stroke="var(--forest)"
                        strokeWidth="1.5"
                        fill="none"
                    />
                </svg>
                {label(actual, "Üretim", 30, "var(--forest)")}
                {charge && label(plan, "KGÜP", 61, "var(--teal-753)")}
                {seller && label(sold, "Satış", 90, "var(--forest)")}
                <g stroke="var(--white)" strokeWidth="2">
                    {charge && (
                        <circle
                            cx={sun}
                            cy={104 + y(charge.amount) * 1.42}
                            r="6"
                            fill="var(--teal-729)"
                        />
                    )}
                    {seller && (
                        <circle
                            cx={sun}
                            cy={104 + y(settlement.netLoss) * 1.42}
                            r="6"
                            fill="var(--forest)"
                        />
                    )}
                </g>
                {seller && amount(settlement.netLoss, outward, 16)}
                {charge && amount(charge.amount, -outward, -8)}
            </svg>
            <div className={css.legend}>
                {seller && <span data-key="loss">Dengesizlik kaybı</span>}
                {charge && <span data-key="cost">KÜPST</span>}
                {seller && (
                    <>
                        <span>
                            1 MWh eksik <b>{tl(short)}</b>
                        </span>
                        <span>
                            1 MWh fazla <b>{tl(long)}</b>
                        </span>
                    </>
                )}
            </div>
            <DragRange
                label="Üretimi değiştir"
                min={low}
                max={span}
                step={0.1}
                value={actual}
                valueText={
                    energy(actual) +
                    (seller ? " · " + tl(settlement.netLoss) : "")
                }
                onChange={move}
            />
        </div>
    );
}
