import { decimal } from "@/lib/content/figures";
import type {
    ClippingHubAnswer,
    CostHubAnswer,
    ForecastFileHubAnswer,
    OutageHubAnswer,
    SelfConsumptionHubAnswer,
} from "./calculator-hub-answers";
import type { KgupHubAnswer } from "./calculator-hub-kgup";
import styles from "./calculator-hub.module.css";
import { Ridge } from "./instruments/ridge";

const r1 = (value: number) => Math.round(value * 10) / 10;

export function CostDrawing({ cost }: { cost: CostHubAnswer }) {
    const maxEnergy = Math.max(cost.planMwh, cost.producedMwh, 1) * 1.18;
    const axisY = 128;
    const skyTop = 18;
    const energyHeight = axisY - skyTop;
    const yEnergy = (mwh: number) =>
        r1(axisY - (mwh / maxEnergy) * energyHeight);

    const planY = yEnergy(cost.planMwh);
    const madeY = yEnergy(cost.producedMwh);

    const imb = cost.imbalanceLoss ?? 0;
    const kupst = cost.kupstAmount ?? 0;
    const moneyTopTick = Math.max(
        2000,
        Math.ceil(Math.max(imb, kupst) / 500) * 500,
    );
    const moneyTop = axisY + 26;
    const moneyHeight = 84;
    const barH = (amount: number) =>
        amount > 0
            ? Math.max(2, r1((amount / moneyTopTick) * moneyHeight))
            : 0;
    const imbH = barH(imb);
    const kupstH = barH(kupst);

    const barX = 112;
    const barW = 116;

    return (
        <div className={styles.costScene} aria-hidden="true">
            <div className={styles.costSky}>
                <Ridge className={styles.costRidge} />
                <span className={styles.costSun} />
            </div>
            <svg
                className={styles.costSvg}
                viewBox="0 0 360 278"
                role="presentation"
            >
                <defs>
                    <pattern
                        id="hub-hatch"
                        width="7"
                        height="7"
                        patternUnits="userSpaceOnUse"
                        patternTransform="rotate(-45)"
                    >
                        <rect width="7" height="7" fill="var(--amber)" />
                        <line
                            x1="0"
                            y1="0"
                            x2="0"
                            y2="7"
                            stroke="var(--amber-755)"
                            strokeWidth="2.4"
                        />
                    </pattern>
                </defs>

                {/* Energy above the line */}
                <text x="14" y="24" className={styles.svgKicker}>
                    Enerji (MWh)
                </text>

                {/* Missing energy between produced and plan */}
                <rect
                    x={barX}
                    y={planY}
                    width={barW}
                    height={Math.max(0, madeY - planY)}
                    fill="url(#hub-hatch)"
                />
                {/* Produced solid teal bar */}
                <rect
                    x={barX}
                    y={madeY}
                    width={barW}
                    height={Math.max(0, axisY - madeY)}
                    fill="var(--accent)"
                />
                {/* Plan dashed top line */}
                <line
                    x1={barX - 10}
                    y1={planY}
                    x2={barX + barW + 10}
                    y2={planY}
                    stroke="var(--forest)"
                    strokeWidth="2.4"
                    strokeDasharray="6 4"
                />

                {/* Energy annotations */}
                <text
                    x={barX - 14}
                    y={planY + 4}
                    textAnchor="end"
                    className={styles.svgStrong}
                >
                    Plan {decimal(cost.planMwh)}
                </text>
                <text
                    x={barX - 14}
                    y={madeY + 18}
                    textAnchor="end"
                    className={styles.svgLabel}
                >
                    Üretim {decimal(cost.producedMwh)}
                </text>
                <line
                    x1={barX + barW + 6}
                    y1={planY}
                    x2={barX + barW + 6}
                    y2={madeY}
                    stroke="var(--forest)"
                    strokeWidth="1.5"
                />
                <text
                    x={barX + barW + 14}
                    y={r1((planY + madeY) / 2 + 4)}
                    className={styles.svgStrong}
                >
                    {decimal(cost.missingMwh)} eksik
                </text>

                {/* Horizon line + hour pill */}
                <line
                    x1="12"
                    y1={axisY}
                    x2="348"
                    y2={axisY}
                    stroke="var(--forest)"
                    strokeWidth="2"
                />
                <rect
                    x={barX + 18}
                    y={axisY + 4}
                    width={barW - 36}
                    height="18"
                    rx="4"
                    fill="var(--forest)"
                />
                <text
                    x={barX + barW / 2}
                    y={axisY + 16.5}
                    textAnchor="middle"
                    className={styles.svgPill}
                >
                    {cost.hourSpan}
                </text>

                {/* Money below the line */}
                <line
                    x1="12"
                    y1={moneyTop}
                    x2="348"
                    y2={moneyTop}
                    stroke="var(--forest)"
                    strokeWidth="1.5"
                />
                <line
                    x1="12"
                    y1={r1(moneyTop + moneyHeight / 2)}
                    x2="348"
                    y2={r1(moneyTop + moneyHeight / 2)}
                    stroke="var(--forest)"
                    strokeWidth="1"
                    strokeDasharray="2 3"
                    opacity="0.38"
                />
                <line
                    x1="12"
                    y1={moneyTop + moneyHeight}
                    x2="348"
                    y2={moneyTop + moneyHeight}
                    stroke="var(--forest)"
                    strokeWidth="1"
                    strokeDasharray="2 3"
                    opacity="0.38"
                />
                <text x="14" y={moneyTop + 14} className={styles.svgKicker}>
                    Bedel (TL)
                </text>
                <text
                    x="348"
                    y={moneyTop + 12}
                    textAnchor="end"
                    className={styles.svgMuted}
                >
                    0
                </text>
                <text
                    x="348"
                    y={r1(moneyTop + moneyHeight / 2 + 12)}
                    textAnchor="end"
                    className={styles.svgMuted}
                >
                    {decimal(moneyTopTick / 2)}
                </text>
                <text
                    x="348"
                    y={moneyTop + moneyHeight + 12}
                    textAnchor="end"
                    className={styles.svgMuted}
                >
                    {decimal(moneyTopTick)} TL
                </text>

                {cost.priced && (
                    <>
                        {/* Imbalance amber bar */}
                        <rect
                            x={barX + 10}
                            y={moneyTop}
                            width="44"
                            height={imbH}
                            fill="var(--amber)"
                        />
                        <text
                            x={barX + 32}
                            y={moneyTop + imbH + 15}
                            textAnchor="middle"
                            className={styles.svgStrong}
                        >
                            {decimal(imb)}
                        </text>
                        <text
                            x={barX + 32}
                            y={moneyTop + imbH + 28}
                            textAnchor="middle"
                            className={styles.svgMuted}
                        >
                            Dengesizlik
                        </text>

                        {/* KÜPST white bar with forest border */}
                        <rect
                            x={barX + 66}
                            y={moneyTop + 1}
                            width="44"
                            height={kupstH}
                            fill="var(--white)"
                            stroke="var(--forest)"
                            strokeWidth="2"
                        />
                        <text
                            x={barX + 88}
                            y={moneyTop + kupstH + 16}
                            textAnchor="middle"
                            className={styles.svgStrong}
                        >
                            {decimal(kupst)}
                        </text>
                        <text
                            x={barX + 88}
                            y={moneyTop + kupstH + 29}
                            textAnchor="middle"
                            className={styles.svgMuted}
                        >
                            KÜPST
                        </text>
                    </>
                )}
            </svg>
        </div>
    );
}

export function KgupMiniDrawing({ kgup }: { kgup: KgupHubAnswer }) {
    if (!kgup.available || !kgup.hours.length) {
        return (
            <svg
                className={styles.miniSvg}
                viewBox="0 0 216 84"
                aria-hidden="true"
            >
                <line
                    x1="8"
                    y1="64"
                    x2="208"
                    y2="64"
                    stroke="var(--forest)"
                    strokeWidth="1.5"
                />
                <text
                    x="108"
                    y="40"
                    textAnchor="middle"
                    className={styles.svgMuted}
                >
                    Piyasa saatleri bilinmiyor
                </text>
            </svg>
        );
    }
    const { hours, hour: activeHour, at, sunny } = kgup;
    const count = hours.length;
    const left = 10;
    const right = 206;
    const baseY = 64;
    const maxH = 44;
    const slotW = (right - left) / count;
    const barW = Math.max(6, slotW - 3.5);
    const firstMin = sunny[0]! * 60;
    const lastMin = (sunny.at(-1)! + 1) * 60;
    const nowRatio = (at - firstMin) / Math.max(1, lastMin - firstMin);
    const showNow = nowRatio > 0 && nowRatio < 1;
    const nowX = r1(left + nowRatio * (right - left));

    return (
        <svg className={styles.miniSvg} viewBox="0 0 216 84" aria-hidden="true">
            {hours.map(({ id, sale, plan }, index) => {
                const mid = (index + 0.5) / count;
                const h = r1(maxH * (0.22 + 0.78 * Math.sin(Math.PI * mid)));
                const x = r1(left + index * slotW + (slotW - barW) / 2);
                const y = r1(baseY - h);
                const isActive = id === activeHour;
                const fill = sale
                    ? "var(--accent)"
                    : plan
                      ? "var(--amber)"
                      : "var(--olive-163)";
                return (
                    <g key={id}>
                        <rect
                            x={x}
                            y={y}
                            width={r1(barW)}
                            height={h}
                            rx="1.5"
                            fill={fill}
                            stroke={isActive ? "var(--forest)" : "none"}
                            strokeWidth={isActive ? "1.8" : undefined}
                        />
                        {(isActive || index === 0 || index === count - 1) && (
                            <text
                                x={r1(x + barW / 2)}
                                y="77"
                                textAnchor="middle"
                                className={
                                    isActive
                                        ? styles.svgStrong
                                        : styles.svgMuted
                                }
                            >
                                {String(id).padStart(2, "0")}
                            </text>
                        )}
                    </g>
                );
            })}
            <line
                x1={left - 2}
                y1={baseY}
                x2={right + 2}
                y2={baseY}
                stroke="var(--forest)"
                strokeWidth="1.5"
            />
            {showNow && (
                <>
                    <line
                        x1={nowX}
                        y1="10"
                        x2={nowX}
                        y2={baseY}
                        stroke="var(--forest)"
                        strokeWidth="1.5"
                        strokeDasharray="3 2"
                    />
                    <circle cx={nowX} cy="10" r="3" fill="var(--forest)" />
                </>
            )}
        </svg>
    );
}

export function OutageMiniDrawing({ outage }: { outage: OutageHubAnswer }) {
    const hours = outage.daylightHours;
    const count = hours.length;
    const left = 10;
    const right = 206;
    const baseY = 64;
    const maxH = 44;
    const maxMw = 40;
    const slotW = (right - left) / count;
    const barW = Math.max(6, slotW - 3.5);
    const firstHour = hours[0]!.hour;
    const clockX =
        outage.deadlineHour !== null
            ? r1(
                  left +
                      ((outage.deadlineHour - firstHour) / count) *
                          (right - left),
              )
            : null;

    return (
        <svg className={styles.miniSvg} viewBox="0 0 216 84" aria-hidden="true">
            <defs>
                <pattern
                    id="hub-outage-hatch"
                    width="5"
                    height="5"
                    patternUnits="userSpaceOnUse"
                    patternTransform="rotate(-45)"
                >
                    <rect width="5" height="5" fill="var(--amber-65)" />
                    <line
                        x1="0"
                        y1="0"
                        x2="0"
                        y2="5"
                        stroke="var(--amber-684)"
                        strokeWidth="1.8"
                    />
                </pattern>
            </defs>
            {hours.map((item, index) => {
                const preH = r1((item.preFaultMw / maxMw) * maxH);
                const remH = r1((item.remainingMw / maxMw) * maxH);
                const x = r1(left + index * slotW + (slotW - barW) / 2);
                const yPre = r1(baseY - preH);
                const yRem = r1(baseY - remH);
                const lossH = Math.max(0, r1(preH - remH));
                return (
                    <g key={item.hour}>
                        <rect
                            x={x}
                            y={yRem}
                            width={r1(barW)}
                            height={remH}
                            rx="1"
                            fill={
                                item.affected
                                    ? "var(--accent)"
                                    : "var(--green-247)"
                            }
                        />
                        {item.affected && lossH > 0.5 && (
                            <rect
                                x={x}
                                y={yPre}
                                width={r1(barW)}
                                height={lossH}
                                fill="url(#hub-outage-hatch)"
                                stroke="var(--amber-684)"
                                strokeWidth="1"
                                strokeDasharray="2 1.5"
                            />
                        )}
                    </g>
                );
            })}
            <line
                x1={left - 2}
                y1={baseY}
                x2={right + 2}
                y2={baseY}
                stroke="var(--forest)"
                strokeWidth="1.5"
            />
            {clockX !== null && outage.deadlineClock && (
                <>
                    <line
                        x1={clockX}
                        y1="16"
                        x2={clockX}
                        y2={baseY}
                        stroke="var(--forest)"
                        strokeWidth="1.6"
                        strokeDasharray="3 2"
                    />
                    <circle cx={clockX} cy="16" r="3.2" fill="var(--forest)" />
                    <text
                        x={clockX}
                        y="11"
                        textAnchor="middle"
                        className={styles.svgStrong}
                    >
                        {outage.deadlineClock}
                    </text>
                </>
            )}
            <text x={left} y="77" className={styles.svgMuted}>
                06
            </text>
            <text
                x={r1((left + right) / 2)}
                y="77"
                textAnchor="middle"
                className={styles.svgMuted}
            >
                12
            </text>
            <text x={right} y="77" textAnchor="end" className={styles.svgMuted}>
                19
            </text>
        </svg>
    );
}

export function SelfConsumptionMiniDrawing({
    sc,
}: {
    sc: SelfConsumptionHubAnswer;
}) {
    const startPlot = 6;
    const endPlot = 20;
    const left = 10;
    const right = 206;
    const top = 12;
    const baseY = 64;
    const maxKw = 650;
    const xOf = (hour: number) =>
        r1(
            left +
                ((hour - startPlot) / (endPlot - startPlot)) * (right - left),
        );
    const yOf = (kw: number) => r1(baseY - (kw / maxKw) * (baseY - top));

    const points: string[] = [];
    for (let h = startPlot; h <= endPlot; h++) {
        const kw = sc.solarKw[h] ?? 0;
        points.push(`${h === startPlot ? "M" : "L"}${xOf(h)} ${yOf(kw)}`);
    }
    const curvePath = points.join(" ");
    const areaPath = `${curvePath} L${right} ${baseY} L${left} ${baseY} Z`;
    const baseLineY = yOf(sc.baseloadKw);
    const loadX = xOf(sc.startHour);
    const loadW = r1(xOf(sc.startHour + sc.durationHours) - loadX);
    const loadTopY = yOf(sc.baseloadKw + sc.loadKw);
    const loadH = r1(baseLineY - loadTopY);

    return (
        <svg className={styles.miniSvg} viewBox="0 0 216 84" aria-hidden="true">
            <path d={areaPath} fill="var(--amber-65)" />
            <path
                d={curvePath}
                fill="none"
                stroke="var(--amber-684)"
                strokeWidth="2"
                strokeLinejoin="round"
            />
            <rect
                x={left}
                y={baseLineY}
                width={right - left}
                height={r1(baseY - baseLineY)}
                fill="var(--green-139)"
                opacity="0.55"
            />
            <line
                x1={left}
                y1={baseLineY}
                x2={right}
                y2={baseLineY}
                stroke="var(--forest)"
                strokeWidth="1.2"
                strokeDasharray="4 3"
            />
            <rect
                x={loadX}
                y={loadTopY}
                width={loadW}
                height={loadH}
                rx="2"
                fill="var(--accent)"
                stroke="var(--forest)"
                strokeWidth="1.5"
            />
            <line
                x1={left - 2}
                y1={baseY}
                x2={right + 2}
                y2={baseY}
                stroke="var(--forest)"
                strokeWidth="1.5"
            />
            <text
                x={r1(loadX + loadW / 2)}
                y="77"
                textAnchor="middle"
                className={styles.svgStrong}
            >
                {`${String(sc.startHour).padStart(2, "0")}–${String(sc.startHour + sc.durationHours).padStart(2, "0")}`}
            </text>
        </svg>
    );
}

export function ClippingMiniDrawing({ clip }: { clip: ClippingHubAnswer }) {
    const left = 10;
    const right = 206;
    const top = 12;
    const baseY = 64;
    const maxMw = 15;
    const count = clip.clearDcSamples.length;
    const xOf = (index: number) =>
        r1(left + (index / (count - 1)) * (right - left));
    const yOf = (mw: number) => r1(baseY - (mw / maxMw) * (baseY - top));

    const pathOf = (samples: readonly number[]) =>
        samples
            .map((mw, i) => `${i === 0 ? "M" : "L"}${xOf(i)} ${yOf(mw)}`)
            .join(" ");

    const clearPath = pathOf(clip.clearDcSamples);
    const cloudPath = pathOf(clip.cloudDcSamples);
    const acSamples = clip.cloudDcSamples.map((mw) =>
        Math.min(mw, clip.acCapMw),
    );
    const acPath = pathOf(acSamples);
    const acArea = `${acPath} L${right} ${baseY} L${left} ${baseY} Z`;
    const capY = yOf(clip.acCapMw);

    return (
        <svg className={styles.miniSvg} viewBox="0 0 216 84" aria-hidden="true">
            <path d={acArea} fill="var(--green-139)" opacity="0.8" />
            <path
                d={clearPath}
                fill="none"
                stroke="var(--neutral-571)"
                strokeWidth="1.3"
                strokeDasharray="3 3"
            />
            <path
                d={cloudPath}
                fill="none"
                stroke="var(--amber-684)"
                strokeWidth="2"
                strokeLinejoin="round"
            />
            <line
                x1={left}
                y1={capY}
                x2={right}
                y2={capY}
                stroke="var(--amber-684)"
                strokeWidth="1.2"
                strokeDasharray="4 3"
            />
            <path
                d={acPath}
                fill="none"
                stroke="var(--forest)"
                strokeWidth="2.2"
                strokeLinejoin="round"
            />
            <line
                x1={left - 2}
                y1={baseY}
                x2={right + 2}
                y2={baseY}
                stroke="var(--forest)"
                strokeWidth="1.5"
            />
            <text
                x={left}
                y={capY - 4}
                textAnchor="start"
                className={styles.svgMuted}
            >
                {`${clip.acCapMw} MW AC`}
            </text>
            <text
                x={r1((left + right) / 2)}
                y="77"
                textAnchor="middle"
                className={styles.svgMuted}
            >
                12:30
            </text>
        </svg>
    );
}

export function ForecastFileMiniDrawing({
    file,
}: {
    file: ForecastFileHubAnswer;
}) {
    const left = 12;
    const width = 192;
    const rowH = 12;
    const startY = 16;

    return (
        <svg className={styles.miniSvg} viewBox="0 0 216 84" aria-hidden="true">
            <rect
                x={left}
                y="4"
                width={width}
                height="76"
                rx="4"
                fill="var(--white)"
                stroke="var(--rule)"
                strokeWidth="1.2"
            />
            <rect
                x={left}
                y="4"
                width={width}
                height="13"
                rx="4"
                fill="var(--green-139)"
                opacity="0.55"
            />
            <text x={left + 8} y="13.5" className={styles.svgStrong}>
                Saat
            </text>
            <text
                x={left + 104}
                y="13.5"
                textAnchor="end"
                className={styles.svgStrong}
            >
                MWh
            </text>
            {file.rows.map((row, index) => {
                const y = startY + index * rowH;
                const barW = Math.max(4, r1(row.ratio * 66));
                return (
                    <g key={row.clock}>
                        <line
                            x1={left}
                            y1={y}
                            x2={left + width}
                            y2={y}
                            stroke="var(--line)"
                            strokeWidth="1"
                        />
                        <text
                            x={left + 8}
                            y={y + 9.5}
                            className={styles.svgMuted}
                        >
                            {row.clock}
                        </text>
                        <text
                            x={left + 104}
                            y={y + 9.5}
                            textAnchor="end"
                            className={styles.svgStrong}
                        >
                            {row.formattedTr}
                        </text>
                        <rect
                            x={left + 116}
                            y={y + 3.5}
                            width={barW}
                            height="5"
                            rx="1.5"
                            fill="var(--accent)"
                        />
                    </g>
                );
            })}
            <line
                x1={left}
                y1="76"
                x2={left + width}
                y2="76"
                stroke="var(--forest)"
                strokeWidth="1"
                opacity="0.35"
            />
        </svg>
    );
}
