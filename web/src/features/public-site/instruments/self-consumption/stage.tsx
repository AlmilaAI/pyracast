"use client";

import { useId, useMemo, useState, type CSSProperties } from "react";
import {
    NumberField,
    useClientEnabled,
} from "@/features/public-site/calculator-parts";
import { DragRange } from "../drag-range";
import { linearScale } from "../drawing";
import { InlineNumber } from "../inline-number";
import kit from "../instrument.module.css";
import { Ridge } from "../ridge";
import shared from "../stage.module.css";
import {
    BASE_SOLAR_PEAK_KW,
    DEFAULT_STATE,
    clampState,
    equalStartsHeadline,
    evaluateSelfConsumption,
    formatHour,
    formatKwTr,
    formatKwhTr,
    formatNumberTr,
    formatTieNoteTr,
    formatWindow,
    parseDurationHours,
    parseLoadKw,
    parseSiteKw,
    type HourEnergyBalance,
    type SelfConsumptionEvaluation,
    type SelfConsumptionInput,
} from "./model";
import styles from "./page.module.css";

const SVG_W = 560;
const SVG_H = 276;
const PAD_L = 46;
const PAD_R = 14;
const PAD_T = 26;
const PAD_B = 34;
const PLOT_W = SVG_W - PAD_L - PAD_R;
const PLOT_H = SVG_H - PAD_T - PAD_B;
const HOUR_TICKS = [0, 6, 12, 18, 24] as const;
const BEST_PILL_W = 94;
const BEST_PILL_H = 22;
const DRAG_TAG_HALF_W = 46;

const xScale = linearScale([0, 24], [PAD_L, SVG_W - PAD_R]);
const roundCoord = (value: number) => Math.round(value * 10) / 10;

const NICE_MULTIPLIERS = [2, 5, 1, 2.5, 4, 3] as const;

function niceYMax(maxKw: number): { yMax: number; ticks: readonly number[] } {
    const target = Math.max(10, maxKw);
    const exp = Math.floor(Math.log10(target));
    let best: {
        yMax: number;
        step: number;
        count: number;
        rank: number;
    } | null = null;

    for (let e = exp - 1; e <= exp; e++) {
        const mag = 10 ** e;
        for (let rank = 0; rank < NICE_MULTIPLIERS.length; rank++) {
            const step = NICE_MULTIPLIERS[rank]! * mag;
            const count = Math.ceil(target / step - 1e-9);
            if (count < 3 || count > 5) continue;
            const yMax = Math.round(count * step * 100) / 100;
            if (
                !best ||
                yMax < best.yMax - 1e-9 ||
                (Math.abs(yMax - best.yMax) <= 1e-9 && rank < best.rank)
            ) {
                best = { yMax, step, count, rank };
            }
        }
    }

    const chosen = best ?? {
        yMax: Math.ceil(target / 100) * 100,
        step: (Math.ceil(target / 100) * 100) / 4,
        count: 4,
        rank: 0,
    };
    const ticks: number[] = [];
    for (let i = 0; i <= chosen.count; i++) {
        ticks.push(Math.round(i * chosen.step * 100) / 100);
    }
    return { yMax: chosen.yMax, ticks };
}

function buildStepPath(
    values: readonly (number | null)[],
    yScale: (kw: number) => number,
): string {
    const parts: string[] = [];
    let drawing = false;
    for (let h = 0; h < 24; h++) {
        const kw = values[h];
        if (kw === null || kw === undefined) {
            drawing = false;
            continue;
        }
        const x1 = roundCoord(xScale(h));
        const x2 = roundCoord(xScale(h + 1));
        const y = roundCoord(yScale(kw));
        if (!drawing) {
            parts.push(`M${x1},${y} H${x2}`);
            drawing = true;
        } else {
            parts.push(`V${y} H${x2}`);
        }
    }
    return parts.join(" ");
}

function SelfConsumptionDrawing({
    evaluation,
    enabled,
    onDragStart,
}: {
    evaluation: SelfConsumptionEvaluation;
    enabled: boolean;
    onDragStart: (hour: number) => void;
}) {
    const hatchId = useId();
    const { input, maxStartHour, current, optimal, allStartsEqual } =
        evaluation;
    const peakDemand = input.baseloadKw + input.loadKw;
    const peakSolar = Math.max(
        input.solarPeakKw,
        ...current.hours.map((h) => h.solarKw ?? 0),
    );
    let peakSolarHour = 13;
    let peakSolarVal = 0;
    for (const slot of current.hours) {
        const kw = slot.solarKw ?? 0;
        if (kw > peakSolarVal) {
            peakSolarVal = kw;
            peakSolarHour = slot.hour;
        }
    }
    const sunAtPct = Number(
        ((xScale(peakSolarHour + 0.5) / SVG_W) * 100).toFixed(2),
    );

    const { yMax, ticks } = useMemo(
        () => niceYMax(Math.max(peakSolar, peakDemand)),
        [peakSolar, peakDemand],
    );
    const yScale = useMemo(
        () => linearScale([0, yMax], [PAD_T + PLOT_H, PAD_T]),
        [yMax],
    );
    const baseY = roundCoord(yScale(0));
    const baseloadY = roundCoord(yScale(input.baseloadKw));
    const blockTopY = roundCoord(yScale(peakDemand));
    const blockH = Math.max(0, roundCoord(baseloadY - blockTopY));

    const solarLinePath = useMemo(
        () =>
            buildStepPath(
                current.hours.map((h) => h.solarKw),
                yScale,
            ),
        [current.hours, yScale],
    );

    const bestStart =
        !allStartsEqual && optimal !== null ? optimal.bestStartHour : null;
    const bestHours: readonly HourEnergyBalance[] =
        bestStart !== null && optimal
            ? optimal.hours.slice(bestStart, bestStart + input.durationHours)
            : [];
    const draggedHours: readonly HourEnergyBalance[] = current.hours.slice(
        input.startHour,
        input.startHour + input.durationHours,
    );

    const draggedX = roundCoord(xScale(input.startHour));
    const blockW = roundCoord(
        xScale(input.startHour + input.durationHours) - draggedX,
    );
    const bestX = bestStart !== null ? roundCoord(xScale(bestStart)) : 0;

    const draggedCenterHour = input.startHour + input.durationHours / 2;
    const handleAtPct = Number(
        ((xScale(draggedCenterHour) / SVG_W) * 100).toFixed(2),
    );
    const handleTopPct = Number(((baseloadY / SVG_H) * 100).toFixed(2));
    const rangeLeftPct = Number(((PAD_L / SVG_W) * 100).toFixed(2));
    const rangeWidthPct = Number(((PLOT_W / SVG_W) * 100).toFixed(2));
    const halfBlockPct = Number(
        (((input.durationHours / 2 / 24) * PLOT_W) / SVG_W) * 100,
    );

    const bestPillCx =
        bestStart !== null
            ? roundCoord(
                  Math.min(
                      SVG_W - PAD_R - BEST_PILL_W / 2,
                      Math.max(PAD_L + BEST_PILL_W / 2, bestX + blockW / 2),
                  ),
              )
            : null;
    const bestPillLeft =
        bestPillCx !== null ? roundCoord(bestPillCx - BEST_PILL_W / 2) : null;
    const bestPillRight =
        bestPillCx !== null ? roundCoord(bestPillCx + BEST_PILL_W / 2) : null;

    const dragTagX = roundCoord(
        Math.min(
            SVG_W - PAD_R - DRAG_TAG_HALF_W,
            Math.max(PAD_L + DRAG_TAG_HALF_W, draggedX + blockW / 2),
        ),
    );
    const dragLabelLeft = dragTagX - DRAG_TAG_HALF_W;
    const dragLabelRight = dragTagX + DRAG_TAG_HALF_W;
    let maxKwUnderDragLabel = peakDemand;
    for (const slot of current.hours) {
        const sx1 = xScale(slot.hour);
        const sx2 = xScale(slot.hour + 1);
        if (sx2 >= dragLabelLeft && sx1 <= dragLabelRight) {
            const kw = slot.solarKw ?? 0;
            if (kw > maxKwUnderDragLabel) maxKwUnderDragLabel = kw;
        }
    }
    const dragTagY = Math.max(15, roundCoord(yScale(maxKwUnderDragLabel) - 8));

    const draggedWindow = formatWindow(input.startHour, input.durationHours);
    const bestWindow =
        bestStart !== null
            ? formatWindow(bestStart, input.durationHours)
            : null;
    const ariaLabel = bestWindow
        ? `24 saatlik güneş ve yük çizimi. En iyi pencere ${bestWindow}, karşılaştırılan pencere ${draggedWindow}.`
        : `24 saatlik güneş ve yük çizimi. Seçili pencere ${draggedWindow}.`;

    const colGap = 1.6;
    const colW = roundCoord(PLOT_W / 24 - colGap);

    return (
        <div
            className={styles.scene}
            style={{ "--sun-at": `${sunAtPct}%` } as CSSProperties}
        >
            <Ridge className={styles.ridge} />
            <div className={styles.sky} aria-hidden="true">
                <span className={styles.sun} />
            </div>

            <div className={styles.plot}>
                <svg
                    viewBox={`0 0 ${SVG_W} ${SVG_H}`}
                    role="img"
                    aria-label={ariaLabel}
                    className={styles.svg}
                    data-testid="self-consumption-svg"
                >
                    <defs>
                        <pattern
                            id={hatchId}
                            width="8"
                            height="8"
                            patternUnits="userSpaceOnUse"
                            patternTransform="rotate(-45)"
                        >
                            <rect
                                width="8"
                                height="8"
                                className={styles.hatchBg}
                            />
                            <line
                                x1="0"
                                y1="0"
                                x2="0"
                                y2="8"
                                className={styles.hatchStroke}
                            />
                        </pattern>
                    </defs>

                    <g aria-hidden="true">
                        {ticks.map((kw) => {
                            const y = roundCoord(yScale(kw));
                            return (
                                <g key={kw}>
                                    <line
                                        x1={PAD_L}
                                        y1={y}
                                        x2={SVG_W - PAD_R}
                                        y2={y}
                                        className={
                                            kw === 0
                                                ? styles.axisLine
                                                : styles.gridLine
                                        }
                                    />
                                    <text
                                        x={PAD_L - 6}
                                        y={y + 4}
                                        textAnchor="end"
                                        className={styles.axisLabel}
                                    >
                                        {formatNumberTr(kw, 0)}
                                    </text>
                                </g>
                            );
                        })}
                        <text
                            x={PAD_L - 6}
                            y={PAD_T - 10}
                            textAnchor="end"
                            className={styles.axisUnit}
                        >
                            kW
                        </text>

                        {HOUR_TICKS.map((hour) => {
                            const x = roundCoord(xScale(hour));
                            const anchor =
                                hour === 0
                                    ? "start"
                                    : hour === 24
                                      ? "end"
                                      : "middle";
                            const tickLeft =
                                anchor === "start"
                                    ? x
                                    : anchor === "end"
                                      ? x - 40
                                      : x - 21;
                            const tickRight =
                                anchor === "start"
                                    ? x + 40
                                    : anchor === "end"
                                      ? x
                                      : x + 21;
                            const collidesPill =
                                bestPillLeft !== null &&
                                bestPillRight !== null &&
                                tickRight + 6 >= bestPillLeft &&
                                tickLeft - 6 <= bestPillRight;
                            if (collidesPill) return null;
                            return (
                                <g key={hour}>
                                    <line
                                        x1={x}
                                        y1={baseY}
                                        x2={x}
                                        y2={baseY + 5}
                                        className={styles.axisLine}
                                    />
                                    <text
                                        x={x}
                                        y={baseY + 21}
                                        textAnchor={anchor}
                                        className={styles.axisLabel}
                                    >
                                        {formatHour(hour)}
                                    </text>
                                </g>
                            );
                        })}
                    </g>

                    {/* Solar hourly columns and curve */}
                    <g data-testid="solar-columns" aria-hidden="true">
                        {current.hours.map((slot) => {
                            const kw = slot.solarKw ?? 0;
                            if (kw <= 0) return null;
                            const x = roundCoord(
                                xScale(slot.hour) + colGap / 2,
                            );
                            const y = roundCoord(yScale(kw));
                            const h = Math.max(0, roundCoord(baseY - y));
                            return (
                                <rect
                                    key={slot.hour}
                                    x={x}
                                    y={y}
                                    width={colW}
                                    height={h}
                                    rx="1.5"
                                    className={styles.solarCol}
                                />
                            );
                        })}
                    </g>
                    <path
                        d={solarLinePath}
                        className={styles.solarLine}
                        aria-hidden="true"
                    />

                    {/* Filled base load floor */}
                    {input.baseloadKw > 0 && (
                        <g data-testid="baseload-layer" aria-hidden="true">
                            <rect
                                x={PAD_L}
                                y={baseloadY}
                                width={PLOT_W}
                                height={Math.max(
                                    0,
                                    roundCoord(baseY - baseloadY),
                                )}
                                className={styles.baseloadBand}
                            />
                            <line
                                x1={PAD_L}
                                y1={baseloadY}
                                x2={SVG_W - PAD_R}
                                y2={baseloadY}
                                className={styles.baseloadLine}
                            />
                        </g>
                    )}

                    {/* Best window: solid block on top of base load (with grid hatch if any part exceeds solar) */}
                    {bestStart !== null && input.loadKw > 0 && (
                        <g data-testid="best-window-block" aria-hidden="true">
                            {bestHours.map((slot) => {
                                const sx = roundCoord(xScale(slot.hour));
                                const sw = roundCoord(
                                    xScale(slot.hour + 1) - sx,
                                );
                                const solarPart = slot.incrementalSolarKwh ?? 0;
                                const gridPart = slot.incrementalGridKwh ?? 0;
                                const solarTopY = roundCoord(
                                    yScale(input.baseloadKw + solarPart),
                                );
                                const solarH = Math.max(
                                    0,
                                    roundCoord(baseloadY - solarTopY),
                                );
                                const gridH = Math.max(
                                    0,
                                    roundCoord(solarTopY - blockTopY),
                                );
                                return (
                                    <g key={slot.hour}>
                                        {solarPart > 0 && (
                                            <rect
                                                x={sx}
                                                y={solarTopY}
                                                width={sw}
                                                height={solarH}
                                                className={styles.bestSolarRect}
                                            />
                                        )}
                                        {gridPart > 0 && (
                                            <rect
                                                x={sx}
                                                y={blockTopY}
                                                width={sw}
                                                height={gridH}
                                                fill={`url(#${hatchId})`}
                                            />
                                        )}
                                    </g>
                                );
                            })}
                            <rect
                                x={bestX}
                                y={blockTopY}
                                width={blockW}
                                height={blockH}
                                className={styles.bestFrame}
                            />
                            {bestPillCx !== null && bestPillLeft !== null && (
                                <g data-testid="best-window-pill">
                                    <rect
                                        x={bestPillLeft}
                                        y={baseY + 5}
                                        width={BEST_PILL_W}
                                        height={BEST_PILL_H}
                                        rx="6"
                                        className={styles.bestPill}
                                    />
                                    <text
                                        x={bestPillCx}
                                        y={baseY + 20.5}
                                        textAnchor="middle"
                                        className={styles.bestPillText}
                                    >
                                        {bestWindow}
                                    </text>
                                </g>
                            )}
                        </g>
                    )}

                    {/* Dragged position: outline on top of base load, grid part hatched */}
                    {input.loadKw > 0 && (
                        <g
                            data-testid="dragged-window-block"
                            aria-hidden="true"
                        >
                            {draggedHours.map((slot) => {
                                const sx = roundCoord(xScale(slot.hour));
                                const sw = roundCoord(
                                    xScale(slot.hour + 1) - sx,
                                );
                                const solarPart = slot.incrementalSolarKwh ?? 0;
                                const gridPart = slot.incrementalGridKwh ?? 0;
                                const solarTopY = roundCoord(
                                    yScale(input.baseloadKw + solarPart),
                                );
                                const gridH = Math.max(
                                    0,
                                    roundCoord(solarTopY - blockTopY),
                                );
                                if (gridPart <= 0) return null;
                                return (
                                    <rect
                                        key={slot.hour}
                                        x={sx}
                                        y={blockTopY}
                                        width={sw}
                                        height={gridH}
                                        fill={`url(#${hatchId})`}
                                    />
                                );
                            })}
                            <rect
                                x={draggedX}
                                y={blockTopY}
                                width={blockW}
                                height={blockH}
                                className={styles.dragOutline}
                            />
                            {bestStart !== input.startHour && (
                                <text
                                    data-testid="dragged-window-tag"
                                    x={dragTagX}
                                    y={dragTagY}
                                    textAnchor="middle"
                                    className={styles.dragTag}
                                >
                                    {draggedWindow}
                                </text>
                            )}
                        </g>
                    )}
                </svg>

                <div
                    className={styles.dragLayer}
                    style={
                        {
                            "--at": handleAtPct,
                            "--handle-y": `${handleTopPct}%`,
                            "--left": `${(rangeLeftPct + halfBlockPct).toFixed(2)}%`,
                            "--width": `${Math.max(10, rangeWidthPct - 2 * halfBlockPct).toFixed(2)}%`,
                        } as CSSProperties
                    }
                >
                    <DragRange
                        id="compare-start-hour"
                        name="startHour"
                        label="Karşılaştırma başlangıç saati"
                        min={0}
                        max={maxStartHour}
                        step={1}
                        value={input.startHour}
                        valueText={`${draggedWindow} arası, şebekeden ${formatKwhTr(current.incrementalGridKwh)}`}
                        disabled={!enabled}
                        onChange={onDragStart}
                        className={styles.plotRange}
                    />
                    <i
                        className={`${kit.handle} ${styles.plotHandle} ${kit.walk}`}
                        aria-hidden="true"
                    />
                </div>
            </div>
        </div>
    );
}

export function SelfConsumptionStage() {
    const enabled = useClientEnabled();
    const [state, setState] = useState<SelfConsumptionInput>(DEFAULT_STATE);
    const [edited, setEdited] = useState(false);

    const [loadText, setLoadText] = useState(() =>
        formatNumberTr(DEFAULT_STATE.loadKw),
    );
    const [durationText, setDurationText] = useState(() =>
        String(DEFAULT_STATE.durationHours),
    );
    const [solarText, setSolarText] = useState(() =>
        formatNumberTr(DEFAULT_STATE.solarPeakKw),
    );
    const [baseText, setBaseText] = useState(() =>
        formatNumberTr(DEFAULT_STATE.baseloadKw),
    );

    const [loadProblem, setLoadProblem] = useState<string>();
    const [durationProblem, setDurationProblem] = useState<string>();
    const [solarProblem, setSolarProblem] = useState<string>();
    const [baseProblem, setBaseProblem] = useState<string>();

    const evaluation = useMemo(() => evaluateSelfConsumption(state), [state]);
    const {
        input,
        optimal,
        avoidableGridKwh,
        allStartsEqual,
        allStartsEqualReason,
    } = evaluation;

    const handleLoadChange = (raw: string) => {
        setEdited(true);
        setLoadText(raw);
        const parsed = parseLoadKw(raw);
        if (parsed.value !== undefined) {
            setLoadProblem(undefined);
            setState((prev) => clampState({ ...prev, loadKw: parsed.value! }));
        } else {
            setLoadProblem(parsed.problem);
        }
    };

    const handleDurationChange = (raw: string) => {
        setEdited(true);
        setDurationText(raw);
        const parsed = parseDurationHours(raw);
        if (parsed.value !== undefined) {
            setDurationProblem(undefined);
            setState((prev) =>
                clampState({ ...prev, durationHours: parsed.value! }),
            );
        } else {
            setDurationProblem(parsed.problem);
        }
    };

    const handleSolarChange = (raw: string) => {
        setEdited(true);
        setSolarText(raw);
        const parsed = parseSiteKw(raw);
        if (parsed.value !== undefined) {
            setSolarProblem(undefined);
            setState((prev) =>
                clampState({ ...prev, solarPeakKw: parsed.value! }),
            );
        } else {
            setSolarProblem(parsed.problem);
        }
    };

    const handleBaseChange = (raw: string) => {
        setEdited(true);
        setBaseText(raw);
        const parsed = parseSiteKw(raw);
        if (parsed.value !== undefined) {
            setBaseProblem(undefined);
            setState((prev) =>
                clampState({ ...prev, baseloadKw: parsed.value! }),
            );
        } else {
            setBaseProblem(parsed.problem);
        }
    };

    const handleSettleLoad = () => {
        if (!loadProblem) setLoadText(formatNumberTr(input.loadKw));
    };

    const handleSettleDuration = () => {
        if (!durationProblem) setDurationText(String(input.durationHours));
    };

    const handleSettleSite = () => {
        if (!solarProblem) setSolarText(formatNumberTr(input.solarPeakKw));
        if (!baseProblem) setBaseText(formatNumberTr(input.baseloadKw));
    };

    const handleDragStart = (nextHour: number) => {
        setEdited(true);
        setState((prev) => clampState({ ...prev, startHour: nextHour }));
    };

    const stale = Boolean(
        loadProblem || durationProblem || solarProblem || baseProblem,
    );
    const defaultSite =
        input.solarPeakKw === BASE_SOLAR_PEAK_KW &&
        input.baseloadKw === DEFAULT_STATE.baseloadKw;

    const bestWindow = optimal
        ? formatWindow(optimal.bestStartHour, input.durationHours)
        : "—";
    const draggedWindow = formatWindow(input.startHour, input.durationHours);

    const bigAnswer =
        allStartsEqual && allStartsEqualReason
            ? equalStartsHeadline(allStartsEqualReason)
            : optimal
              ? `${bestWindow} arasında`
              : "—";

    const breakdownLine = optimal
        ? `${formatKwhTr(optimal.loadWorkKwh)} yük: ${formatNumberTr(optimal.incrementalSolarKwh)} güneşten, ${formatNumberTr(optimal.incrementalGridKwh)} şebekeden.`
        : null;

    const compareLine =
        optimal && !allStartsEqual
            ? avoidableGridKwh !== null && avoidableGridKwh > 0
                ? `${draggedWindow} arasında çalışırsa şebekeden ${formatKwhTr(avoidableGridKwh)} daha çekilir.`
                : input.startHour === optimal.bestStartHour
                  ? `${draggedWindow} en düşük şebeke çekişli aralık.`
                  : `${draggedWindow} arasında da şebekeden aynı miktar çekilir.`
            : null;

    const tieLine =
        optimal && !allStartsEqual
            ? formatTieNoteTr(optimal.bestStartHour, optimal.tiedStartHours)
            : null;

    return (
        <form
            id="oz-tuketim-araci"
            aria-label="Öz tüketim hesaplayıcı"
            className={shared.stage}
            data-stage=""
            onSubmit={(event) => event.preventDefault()}
        >
            <div className={shared.ask}>
                <strong data-testid="state-badge">
                    {edited ? "Sizin hesabınız" : "Örnek"}
                </strong>
                <p className={shared.sentence}>
                    <InlineNumber
                        name="loadKw"
                        label="Ek yük gücü (kW)"
                        value={loadText}
                        problem={loadProblem}
                        onChange={handleLoadChange}
                        onSettle={handleSettleLoad}
                    />{" "}
                    kW yük,{" "}
                    <InlineNumber
                        name="durationHours"
                        label="Çalışma süresi (saat)"
                        value={durationText}
                        problem={durationProblem}
                        onChange={handleDurationChange}
                        onSettle={handleSettleDuration}
                    />{" "}
                    saat çalışacak.
                </p>

                <div
                    className={`${shared.result} ${styles.result}`}
                    data-stale={stale}
                    id="tutar"
                >
                    <output
                        className={styles.answer}
                        data-equal={allStartsEqual || undefined}
                        data-testid="best-window-answer"
                    >
                        {bigAnswer}
                    </output>
                    {breakdownLine && (
                        <p data-testid="load-breakdown">{breakdownLine}</p>
                    )}
                    {compareLine && (
                        <p data-testid="drag-comparison">{compareLine}</p>
                    )}
                    {tieLine && <p data-testid="tie-note">{tieLine}</p>}
                </div>

                <details
                    className={`${shared.assumptions} ${styles.assumptions}`}
                >
                    <summary>
                        <span>
                            {defaultSite ? "Örnek tesis" : "Tesisiniz"}:{" "}
                            {formatKwTr(input.solarPeakKw)} güneş,{" "}
                            {formatKwTr(input.baseloadKw)} sabit yük, açık gün
                        </span>{" "}
                        <span className={`${shared.change} ${kit.controls}`}>
                            Değiştir
                        </span>
                    </summary>
                    <fieldset
                        className={shared.settings}
                        disabled={!enabled}
                        onBlur={handleSettleSite}
                    >
                        <div className={shared.prices}>
                            <NumberField
                                name="solarPeakKw"
                                label="Güneş tepe gücü (kW AC)"
                                value={solarText}
                                problem={solarProblem}
                                onChange={handleSolarChange}
                            />
                            <NumberField
                                name="baseloadKw"
                                label="Sabit yük (kW)"
                                value={baseText}
                                problem={baseProblem}
                                onChange={handleBaseChange}
                            />
                        </div>
                        <p>
                            Örnek açık gün eğrisi tepe güce göre ölçeklenir. Ek
                            yükü sabit yüke ayrıca eklemeyin.
                        </p>
                    </fieldset>
                </details>

                <p
                    className={`${shared.whoPays} ${styles.scopeNote}`}
                    data-testid="meter-scope-note"
                >
                    Aynı çift yönlü sayacın arkasındaki yük için geçerlidir;
                    sayaçlar arası mahsuplaşmayı ve TL tasarrufunu hesaplamaz.
                </p>
            </div>

            <div className={shared.picture}>
                <SelfConsumptionDrawing
                    evaluation={evaluation}
                    enabled={enabled}
                    onDragStart={handleDragStart}
                />
                <p className={styles.key} aria-hidden="true">
                    <span data-look="solar">Güneş</span>
                    <span data-look="base">Sabit yük</span>
                    <span data-look="load">Ek yük</span>
                    <span data-look="grid">Şebekeden</span>
                </p>
                <p className={`${shared.line} ${kit.controls}`}>
                    Kesikli çerçeveyi sürükleyip başka bir başlangıç saatiyle
                    karşılaştırın.
                </p>
            </div>
        </form>
    );
}
