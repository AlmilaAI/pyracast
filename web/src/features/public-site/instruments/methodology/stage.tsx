"use client";

import {
    useId,
    useRef,
    useState,
    useSyncExternalStore,
    type ChangeEvent,
    type CSSProperties,
    type KeyboardEvent,
    type PointerEvent,
} from "react";
import {
    DAYLIGHT_START_HOURS,
    GATE_LOCK_STEP,
    MAX_STEP,
    PLOT_BOTTOM,
    PLOT_H,
    PLOT_LEFT,
    PLOT_RIGHT,
    PLOT_TOP,
    QUICK_JUMP_CHIPS,
    SCENARIOS,
    SCENARIO_LIST,
    SVG_H,
    SVG_W,
    edgeToX,
    evaluateScrubber,
    formatMw,
    formatMwhTenths,
    formatPct,
    tenthsToY,
    type ScenarioId,
    type ScenarioSpec,
    type ScrubberEvaluation,
} from "./model";
import styles from "./page.module.css";

const SWIPE_THRESHOLD_PX = 8;
const HORIZONTAL_RATIO = 1.25;
const Y_TICKS = [0, 20, 40, 60, 80, 100] as const;
const X_EDGE_LABELS = [0, 3, 6, 9, 12, 14] as const; // 06:00, 09:00, 12:00, 15:00, 18:00, 20:00

const noopSubscribe = () => () => {};

function useHydrated(): boolean {
    return useSyncExternalStore(
        noopSubscribe,
        () => true,
        () => false,
    );
}

function setDragging(input: HTMLInputElement) {
    const main = input.closest("main");
    if (!main || "dragging" in main.dataset) return;
    main.dataset.dragging = "";
    const ends = ["pointerup", "pointercancel", "keyup", "blur"];
    const release = () => {
        delete main.dataset.dragging;
        for (const end of ends) window.removeEventListener(end, release);
    };
    for (const end of ends) window.addEventListener(end, release);
}

function ScrubRange({
    label,
    name,
    min,
    max,
    value,
    valueText,
    disabled,
    onChange,
}: {
    label: string;
    name: string;
    min: number;
    max: number;
    value: number;
    valueText: string;
    disabled: boolean;
    onChange: (value: number) => void;
}) {
    const id = useId();
    const touch = useRef<{
        pointerId: number;
        x: number;
        y: number;
        mode: "pending" | "horizontal" | "vertical";
        held?: number;
    } | null>(null);

    return (
        <input
            id={id}
            name={name}
            className={styles.range}
            type="range"
            aria-label={label}
            aria-valuetext={valueText}
            min={min}
            max={max}
            step={1}
            value={value}
            disabled={disabled}
            onPointerDown={(event: PointerEvent<HTMLInputElement>) => {
                if (!event.isPrimary) {
                    // Multi-touch (pinch-zoom): lock out drag mutation for this gesture
                    if (touch.current) {
                        touch.current.mode = "vertical";
                        touch.current.held = undefined;
                    } else {
                        touch.current = {
                            pointerId: event.pointerId,
                            x: event.clientX,
                            y: event.clientY,
                            mode: "vertical",
                        };
                    }
                    return;
                }
                touch.current =
                    event.pointerType === "touch"
                        ? {
                              pointerId: event.pointerId,
                              x: event.clientX,
                              y: event.clientY,
                              mode: "pending",
                          }
                        : null;
            }}
            onPointerMove={(event: PointerEvent<HTMLInputElement>) => {
                const state = touch.current;
                if (state) {
                    if (event.pointerId !== state.pointerId) return;
                    if (state.mode === "pending") {
                        const dx = Math.abs(event.clientX - state.x);
                        const dy = Math.abs(event.clientY - state.y);
                        if (
                            dx > SWIPE_THRESHOLD_PX &&
                            dx >= HORIZONTAL_RATIO * dy
                        ) {
                            state.mode = "horizontal";
                            setDragging(event.currentTarget);
                            if (state.held !== undefined) {
                                const pending = state.held;
                                state.held = undefined;
                                onChange(pending);
                            }
                        } else if (dy >= SWIPE_THRESHOLD_PX) {
                            state.mode = "vertical";
                            state.held = undefined;
                        }
                    }
                } else if (event.buttons) {
                    setDragging(event.currentTarget);
                }
            }}
            onPointerUp={(event: PointerEvent<HTMLInputElement>) => {
                const state = touch.current;
                if (state && event.pointerId === state.pointerId) {
                    touch.current = null;
                    if (state.mode === "pending" && state.held !== undefined)
                        onChange(state.held);
                }
            }}
            onPointerCancel={() => {
                touch.current = null;
            }}
            onKeyDown={(event: KeyboardEvent<HTMLInputElement>) => {
                if (event.key !== "Tab") setDragging(event.currentTarget);
            }}
            onChange={(event: ChangeEvent<HTMLInputElement>) => {
                const next = event.currentTarget.valueAsNumber;
                const state = touch.current;
                if (!state || state.mode === "horizontal") onChange(next);
                else if (state.mode === "pending") state.held = next;
            }}
        />
    );
}

function ForecastChart({
    scenario,
    evalState,
    showBaseline,
}: {
    scenario: ScenarioSpec;
    evalState: ScrubberEvaluation;
    showBaseline: boolean;
}) {
    const clipId = useId();
    const hatchId = useId();
    const cursorDeltaX = evalState.cursorX - PLOT_LEFT;
    const cursorDeltaY = evalState.cursorY - PLOT_TOP;
    const hasOutage = scenario.curtailedIndices.length > 0;
    const outageStartX = hasOutage ? edgeToX(scenario.curtailedIndices[0]!) : 0;
    const outageEndX = hasOutage
        ? edgeToX(
              scenario.curtailedIndices[scenario.curtailedIndices.length - 1]! +
                  1,
          )
        : 0;

    return (
        <div className={styles.chartBox}>
            <div className={styles.legend}>
                <span className={styles.legendItem}>
                    <span
                        className={styles.swatchForecast}
                        aria-hidden="true"
                    />
                    {evalState.isLocked
                        ? "Frozen D-1 forecast (00Z pre-gate)"
                        : `Forecast (${evalState.timeline.runLabel})`}
                </span>
                <span className={styles.legendItem}>
                    <span className={styles.swatchActual} aria-hidden="true" />
                    Metered output (D)
                </span>
                {showBaseline && (
                    <span className={styles.legendItem}>
                        <span
                            className={styles.swatchBaseline}
                            aria-hidden="true"
                        />
                        Same as yesterday (prior completed day)
                    </span>
                )}
                {hasOutage && (
                    <span className={styles.legendItem}>
                        <span
                            className={styles.swatchOutage}
                            aria-hidden="true"
                        />
                        Curtailed meter hours 11:00–14:00 (excluded)
                    </span>
                )}
            </div>

            <svg
                className={styles.chartSvg}
                viewBox={`0 0 ${SVG_W} ${SVG_H}`}
                role="img"
                aria-label={`${scenario.label} solar power curve from 06:00 to 20:00 showing ${evalState.timeline.fullLabel}`}
            >
                <title>
                    {`${scenario.label}: ${evalState.timeline.fullLabel}`}
                </title>
                <defs>
                    <clipPath id={clipId}>
                        <rect
                            data-testid="actual-clip-rect"
                            x={PLOT_LEFT}
                            y={0}
                            width={evalState.revealWidth}
                            height={SVG_H}
                        />
                    </clipPath>
                    <pattern
                        id={hatchId}
                        width="8"
                        height="8"
                        patternUnits="userSpaceOnUse"
                        patternTransform="rotate(45)"
                    >
                        <line
                            x1="0"
                            y1="0"
                            x2="0"
                            y2="8"
                            className={styles.outageHatchStroke}
                        />
                    </pattern>
                </defs>

                {Y_TICKS.map((tick) => {
                    const y = tenthsToY(tick);
                    return (
                        <g key={tick}>
                            <line
                                x1={PLOT_LEFT}
                                y1={y}
                                x2={PLOT_RIGHT}
                                y2={y}
                                className={styles.gridLine}
                            />
                            <text
                                x={PLOT_LEFT - 8}
                                y={y + 4}
                                textAnchor="end"
                                className={styles.axisText}
                            >
                                {`${tick / 10} MW`}
                            </text>
                        </g>
                    );
                })}

                {hasOutage && (
                    <g data-testid="outage-band">
                        <rect
                            x={outageStartX}
                            y={PLOT_TOP}
                            width={outageEndX - outageStartX}
                            height={PLOT_H}
                            className={styles.outageFill}
                        />
                        <rect
                            x={outageStartX}
                            y={PLOT_TOP}
                            width={outageEndX - outageStartX}
                            height={PLOT_H}
                            fill={`url(#${hatchId})`}
                        />
                        <text
                            data-testid="outage-band-label"
                            x={(outageStartX + outageEndX) / 2}
                            y={PLOT_BOTTOM - 12}
                            textAnchor="middle"
                            className={styles.outageTagText}
                        >
                            Curtailed
                        </text>
                    </g>
                )}

                <g
                    className={styles.gateLockGroup}
                    data-testid="gate-lock-line"
                    data-locked={evalState.isLocked ? "true" : "false"}
                >
                    <line
                        x1={PLOT_LEFT}
                        y1={PLOT_TOP - 8}
                        x2={PLOT_LEFT}
                        y2={PLOT_BOTTOM}
                        className={
                            evalState.isLocked
                                ? styles.gateLineLocked
                                : styles.gateLineOpen
                        }
                    />
                    <text
                        data-testid="gate-lock-label"
                        x={PLOT_LEFT + 6}
                        y={20}
                        className={
                            evalState.isLocked
                                ? styles.gateTextLocked
                                : styles.gateTextOpen
                        }
                    >
                        {evalState.isLocked
                            ? "Gate Lock · 12:00 CET / 15:30 TR"
                            : "Gate open · Pre-cutoff"}
                    </text>
                </g>

                {showBaseline && (
                    <path
                        data-testid="baseline-path"
                        d={scenario.paths.baseline}
                        className={styles.baselinePath}
                    />
                )}

                <g clipPath={`url(#${clipId})`}>
                    <path
                        d={scenario.paths.actualArea}
                        className={styles.actualArea}
                    />
                    <path
                        data-testid="actual-path"
                        d={scenario.paths.actual}
                        className={styles.actualPath}
                    />
                </g>

                {DAYLIGHT_START_HOURS.slice(0, evalState.completedCount).map(
                    (hour, idx) => (
                        <circle
                            key={hour}
                            cx={edgeToX(idx + 1)}
                            cy={tenthsToY(scenario.actual[idx]!)}
                            r={3.5}
                            className={
                                scenario.curtailedIndices.includes(idx)
                                    ? styles.actualDotOutage
                                    : styles.actualDot
                            }
                        />
                    ),
                )}

                <path
                    data-testid="forecast-path"
                    d={evalState.forecastPath}
                    className={
                        evalState.isLocked
                            ? styles.forecastPathLocked
                            : styles.forecastPathPre
                    }
                />

                {evalState.completedCount > 0 && (
                    <g data-testid="delivery-cursor">
                        <line
                            x1={PLOT_LEFT}
                            y1={PLOT_TOP}
                            x2={PLOT_LEFT}
                            y2={PLOT_BOTTOM}
                            className={styles.cursorLine}
                            style={
                                {
                                    "--cursor-x": `${cursorDeltaX.toFixed(1)}px`,
                                } as CSSProperties
                            }
                        />
                        <circle
                            cx={PLOT_LEFT}
                            cy={PLOT_TOP}
                            r={5.5}
                            className={styles.cursorDot}
                            style={
                                {
                                    "--cursor-x": `${cursorDeltaX.toFixed(1)}px`,
                                    "--cursor-y": `${cursorDeltaY.toFixed(1)}px`,
                                } as CSSProperties
                            }
                        />
                    </g>
                )}

                {X_EDGE_LABELS.map((edge) => (
                    <text
                        key={edge}
                        x={edgeToX(edge)}
                        y={PLOT_BOTTOM + 24}
                        textAnchor="middle"
                        className={styles.axisText}
                    >
                        {`${String(6 + edge).padStart(2, "0")}:00`}
                    </text>
                ))}
            </svg>
        </div>
    );
}

function MetricsSummary({
    scenario,
    evalState,
    showBaseline,
}: {
    scenario: ScenarioSpec;
    evalState: ScrubberEvaluation;
    showBaseline: boolean;
}) {
    const hasOutage = scenario.curtailedIndices.length > 0;
    const hasDaylight =
        evalState.daylightMaeMw !== null && evalState.errorSharePct !== null;
    const hasBaseline =
        evalState.baselineMaeMw !== null &&
        evalState.baselineErrorSharePct !== null;
    const hasPadded =
        evalState.padded24hMaeMw !== null &&
        evalState.padded24hAccuracyPct !== null;

    return (
        <div className={styles.metrics}>
            <div className={styles.metric}>
                <span>
                    {evalState.scoredHourCount > 0
                        ? `Daylight weather error (${evalState.scoredHourCount} scored h)`
                        : "Daylight weather error"}
                </span>
                <output
                    aria-label="Daylight weather error"
                    data-testid="daylight-error"
                >
                    {hasDaylight
                        ? `${formatMwhTenths(evalState.scoredAbsErrorTenths)} · ${formatPct(evalState.errorSharePct!)}`
                        : "Awaiting delivery"}
                </output>
                <small>
                    {hasDaylight
                        ? `Daylight MAE ${formatMw(evalState.daylightMaeMw!)} (night zeros excluded)`
                        : "Forecast updates until gate lock, then freezes"}
                </small>
            </div>

            {showBaseline && (
                <div className={styles.metric}>
                    <span>Same as yesterday (baseline)</span>
                    <output
                        aria-label="Same as yesterday error"
                        data-testid="baseline-error"
                    >
                        {hasBaseline
                            ? `${formatMwhTenths(evalState.baselineAbsErrorTenths)} · ${formatPct(evalState.baselineErrorSharePct!)}`
                            : "Awaiting delivery"}
                    </output>
                    <small>
                        {hasBaseline
                            ? `Daylight MAE ${formatMw(evalState.baselineMaeMw!)} using prior completed day`
                            : "Prior completed day’s profile (naive persistence)"}
                    </small>
                </div>
            )}

            {hasOutage ? (
                <div className={styles.metric} data-emphasis="outage">
                    <span>Separated curtailed hours</span>
                    <output
                        aria-label="Separated curtailed shortfall"
                        data-testid="outage-shortfall"
                    >
                        {evalState.excludedOutageCount > 0
                            ? `${formatMwhTenths(evalState.outageShortfallTenths)} (${evalState.excludedOutageCount} h excluded)`
                            : "0.0 MWh so far"}
                    </output>
                    <small data-testid="outage-separation-note">
                        {evalState.rawUnseparatedSharePct !== null &&
                        evalState.excludedOutageCount > 0
                            ? `Unseparated raw miss would be ${formatMwhTenths(evalState.rawUnseparatedAbsErrorTenths)} (${formatPct(evalState.rawUnseparatedSharePct)})`
                            : "Curtailed meter hours 11:00–14:00 are excluded from weather error"}
                    </small>
                </div>
            ) : (
                <div className={styles.metric} data-emphasis="warn">
                    <span>24h night-padded comparison</span>
                    <output
                        aria-label="24-hour night-padded comparison"
                        data-testid="padded-illusion"
                    >
                        {hasPadded
                            ? `${formatPct(evalState.padded24hAccuracyPct!)} “accuracy”`
                            : "Reveal full day to compare"}
                    </output>
                    <small>
                        {hasPadded
                            ? `Dividing by 24h shrinks MAE to ${formatMw(evalState.padded24hMaeMw!)} using 10 dark hours`
                            : "Adding 10 zero-output night hours shrinks headline MAE by 42%"}
                    </small>
                </div>
            )}
        </div>
    );
}

export function MethodologyStage() {
    const hydrated = useHydrated();
    const [scenarioId, setScenarioId] = useState<ScenarioId>("fog");
    const [step, setStep] = useState<number>(MAX_STEP);
    const [showBaseline, setShowBaseline] = useState<boolean>(false);

    const scenario = SCENARIOS[scenarioId];
    const evalState = evaluateScrubber(scenarioId, step);
    const stepShare = step / MAX_STEP;
    const gateLockShare = GATE_LOCK_STEP / MAX_STEP;

    return (
        <div className={styles.instrument} data-methodology-instrument="">
            <section
                id="forecast-freeze"
                className={styles.card}
                aria-labelledby="scrubber-heading"
            >
                <div className={styles.cardHead}>
                    <div>
                        <h2 id="scrubber-heading">Forecast-freeze scrubber</h2>
                        <p>
                            Scrub from D-1 published weather runs through market
                            gate closure and across delivery day D. Watch the
                            forecast lock permanently at cutoff while metered
                            generation unfolds hour by hour.
                        </p>
                    </div>
                    <p
                        className={styles.truthBadge}
                        data-testid="synthetic-disclaimer"
                    >
                        Illustrative synthetic day — method demonstration, not
                        an accuracy claim
                    </p>
                </div>

                <div className={styles.controlsRow}>
                    <div
                        className={styles.segmented}
                        role="group"
                        aria-label="Scenario"
                    >
                        {SCENARIO_LIST.map((item) => (
                            <button
                                key={item.id}
                                type="button"
                                disabled={!hydrated}
                                aria-pressed={scenarioId === item.id}
                                onClick={() => setScenarioId(item.id)}
                            >
                                {item.label}
                            </button>
                        ))}
                    </div>

                    <button
                        type="button"
                        className={styles.baselineToggle}
                        disabled={!hydrated}
                        aria-pressed={showBaseline}
                        data-testid="baseline-toggle"
                        onClick={() => setShowBaseline((current) => !current)}
                    >
                        Same as yesterday
                    </button>
                </div>

                <div
                    className={styles.statusBar}
                    data-locked={evalState.isLocked ? "true" : "false"}
                >
                    <span
                        className={styles.phasePill}
                        data-phase={evalState.timeline.phase}
                        data-testid="phase-badge"
                    >
                        {evalState.isLocked
                            ? "Gate locked · Forecast frozen"
                            : "Pre-cutoff · Updating"}
                    </span>
                    <output
                        className={styles.clockReadout}
                        aria-label="Selected timeline moment"
                        data-testid="timeline-label"
                    >
                        {evalState.timeline.fullLabel}
                    </output>
                </div>

                <ForecastChart
                    scenario={scenario}
                    evalState={evalState}
                    showBaseline={showBaseline}
                />

                <div className={styles.scrubberBox}>
                    <div className={styles.scrubberHeader}>
                        <span className={styles.scrubberTitle}>
                            Timeline scrubber
                        </span>
                        <span className={styles.scrubberRangeHint}>
                            D-1 09:00 → Gate Lock (12:00 CET / 15:30 TR) → D
                            20:00
                        </span>
                    </div>

                    <div className={styles.scrubberRow}>
                        <button
                            type="button"
                            className={styles.stepper}
                            aria-label="Previous timeline step"
                            disabled={!hydrated || step <= 0}
                            onClick={() => setStep((s) => Math.max(0, s - 1))}
                        >
                            −
                        </button>

                        <div className={styles.trackWrap}>
                            <div
                                className={styles.trackRail}
                                aria-hidden="true"
                            >
                                <div
                                    className={styles.trackFill}
                                    data-locked={
                                        evalState.isLocked ? "true" : "false"
                                    }
                                    style={
                                        {
                                            "--share": stepShare,
                                        } as CSSProperties
                                    }
                                />
                                <span
                                    className={styles.gateTick}
                                    style={
                                        {
                                            "--gate-share": gateLockShare,
                                        } as CSSProperties
                                    }
                                />
                            </div>
                            <ScrubRange
                                label="Forecast freeze timeline"
                                name="forecast-freeze-step"
                                min={0}
                                max={MAX_STEP}
                                value={step}
                                valueText={evalState.timeline.fullLabel}
                                disabled={!hydrated}
                                onChange={setStep}
                            />
                            <span
                                className={styles.trackThumb}
                                data-locked={
                                    evalState.isLocked ? "true" : "false"
                                }
                                style={
                                    {
                                        "--share": stepShare,
                                    } as CSSProperties
                                }
                                aria-hidden="true"
                            />
                        </div>

                        <button
                            type="button"
                            className={styles.stepper}
                            aria-label="Next timeline step"
                            disabled={!hydrated || step >= MAX_STEP}
                            onClick={() =>
                                setStep((s) => Math.min(MAX_STEP, s + 1))
                            }
                        >
                            +
                        </button>
                    </div>

                    <div
                        className={styles.chipRow}
                        role="group"
                        aria-label="Quick jump timeline moments"
                    >
                        {QUICK_JUMP_CHIPS.map((chip) => (
                            <button
                                key={chip.step}
                                type="button"
                                className={styles.jumpChip}
                                disabled={!hydrated}
                                aria-pressed={step === chip.step}
                                onClick={() => setStep(chip.step)}
                            >
                                {chip.label}
                            </button>
                        ))}
                    </div>
                </div>

                <MetricsSummary
                    scenario={scenario}
                    evalState={evalState}
                    showBaseline={showBaseline}
                />

                <p className={styles.scenarioNote} data-testid="scenario-note">
                    {scenario.summary}
                </p>
            </section>
        </div>
    );
}
