"use client";

import type { DeliveryGates } from "../gates";
import {
    memo,
    useCallback,
    useLayoutEffect,
    useMemo,
    useRef,
    useState,
    useSyncExternalStore,
    type CSSProperties,
} from "react";
import { DragRange } from "../drag-range";
import { linearScale, linePath, type Point } from "../drawing";
import kit from "../instrument.module.css";
import {
    DAYLIGHT_HOURS,
    DBP_WINDOW_MIN,
    DEFAULT_STATE,
    DELAY_MAX,
    DELAY_MIN,
    DELAY_PRESETS,
    MAX_FAULT_START_MIN,
    MAX_RETURN_MIN,
    MIN_FAULT_START_MIN,
    MIN_RETURN_MIN,
    PLANT_CAPACITY_MW,
    PRE_FAULT_MW,
    STATION_MW,
    STATION_NAMES,
    TIME_BUTTON_STEP_MIN,
    TIME_STEP_MIN,
    clock,
    evaluateOutage,
    formatClockWithDay,
    formatDurationTr,
    formatLossMwhTr,
    normalizeWindow,
    type GateKind,
    type HourImpact,
    type OutageInput,
    type Regime,
    type StationIndex,
} from "./model";
import styles from "./page.module.css";

const noopSubscribe = () => () => {};
function useClientEnabled(): boolean {
    return useSyncExternalStore(
        noopSubscribe,
        () => true,
        () => false,
    );
}

const SVG_W = 640;
const SVG_H = 228;
const PAD_L = 42;
const PAD_R = 16;
const PAD_T = 30;
const PAD_B = 30;
const PLOT_H = SVG_H - PAD_T - PAD_B;
const DAY_START_MIN = DAYLIGHT_HOURS[0] * 60; // 06:00 (360)
const DAY_END_MIN = (DAYLIGHT_HOURS[DAYLIGHT_HOURS.length - 1]! + 1) * 60; // 20:00 (1200)

const xScale = linearScale(
    [DAY_START_MIN, DAY_END_MIN],
    [PAD_L, SVG_W - PAD_R],
);
const yScale = linearScale([0, PLANT_CAPACITY_MW], [PAD_T + PLOT_H, PAD_T]);
const roundCoord = (value: number) => Math.round(value * 10) / 10;

const GRID_MW_TICKS = [0, 10, 20, 30, 40] as const;
const GRID_HOUR_TICKS = [6, 8, 10, 12, 14, 16, 18, 20] as const;

function curvePoints(values: readonly number[]): Point[] {
    const points: Point[] = [
        [roundCoord(xScale(DAY_START_MIN)), roundCoord(yScale(0))],
    ];
    for (let i = 0; i < DAYLIGHT_HOURS.length; i++) {
        const hour = DAYLIGHT_HOURS[i]!;
        points.push([
            roundCoord(xScale(hour * 60 + 30)),
            roundCoord(yScale(values[i] ?? 0)),
        ]);
    }
    points.push([roundCoord(xScale(DAY_END_MIN)), roundCoord(yScale(0))]);
    return points;
}

const PRE_FAULT_DAYLIGHT = DAYLIGHT_HOURS.map((h) => PRE_FAULT_MW[h]!);
const PRE_FAULT_POINTS = curvePoints(PRE_FAULT_DAYLIGHT);
const PRE_FAULT_PATH = linePath(PRE_FAULT_POINTS);
const BASELINE_Y = roundCoord(yScale(0));

const StaticCurveGrid = memo(function StaticCurveGrid() {
    return (
        <g aria-hidden="true">
            {GRID_MW_TICKS.map((mw) => {
                const y = roundCoord(yScale(mw));
                return (
                    <g key={mw}>
                        <line
                            x1={PAD_L}
                            y1={y}
                            x2={SVG_W - PAD_R}
                            y2={y}
                            className={
                                mw === 0 ? styles.axisLine : styles.gridLine
                            }
                        />
                        <text
                            x={PAD_L - 8}
                            y={y + 4}
                            textAnchor="end"
                            className={styles.axisLabel}
                        >
                            {mw}
                        </text>
                    </g>
                );
            })}
            <text
                x={PAD_L - 8}
                y={PAD_T - 16}
                textAnchor="end"
                className={styles.axisUnit}
            >
                MW
            </text>
            {GRID_HOUR_TICKS.map((hour) => {
                const x = roundCoord(xScale(hour * 60));
                return (
                    <g key={hour}>
                        <line
                            x1={x}
                            y1={BASELINE_Y}
                            x2={x}
                            y2={BASELINE_Y + 5}
                            className={styles.axisLine}
                        />
                        <text
                            x={x}
                            y={BASELINE_Y + 20}
                            textAnchor="middle"
                            className={styles.axisLabel}
                        >
                            {String(hour).padStart(2, "0")}:00
                        </text>
                    </g>
                );
            })}
            <path d={PRE_FAULT_PATH} className={styles.ghostLine} />
        </g>
    );
});

type CopyState =
    { kind: "idle" } | { kind: "copied" } | { kind: "failed"; text: string };

function percentPos(value: number, min: number, max: number): number {
    if (max <= min) return 0;
    return Math.min(
        100,
        Math.max(0, Number((((value - min) / (max - min)) * 100).toFixed(2))),
    );
}

function stripDbpStatusText(reportDelayMin: number): string {
    if (reportDelayMin < DBP_WINDOW_MIN) {
        return reportDelayMin === 0
            ? "anında"
            : `${DBP_WINDOW_MIN - reportDelayMin} dk kaldı`;
    }
    if (reportDelayMin === DBP_WINDOW_MIN) {
        return "tam sınırda";
    }
    return `${reportDelayMin - DBP_WINDOW_MIN} dk geçti`;
}

function syncLiveStripHeight(
    panel: HTMLDivElement | null,
    strip: HTMLDivElement | null,
) {
    if (!panel || !strip) return;
    const height = Math.ceil(strip.getBoundingClientRect().height);
    if (height > 0) {
        panel.style.setProperty("--live-strip-height", `${height}px`);
    } else {
        panel.style.removeProperty("--live-strip-height");
    }
}

function ScrubberRow({
    id,
    label,
    displayValue,
    min,
    max,
    step,
    buttonStep,
    value,
    valueText,
    disabled,
    cliffPercent,
    onChange,
}: {
    id: string;
    label: string;
    displayValue: string;
    min: number;
    max: number;
    step: number;
    buttonStep: number;
    value: number;
    valueText: string;
    disabled: boolean;
    cliffPercent?: number;
    onChange: (next: number) => void;
}) {
    const at = percentPos(value, min, max);
    return (
        <div className={styles.scrubberRow}>
            <div className={styles.scrubberHeader}>
                <label htmlFor={id}>{label}</label>
                <output htmlFor={id} className={styles.scrubberValue}>
                    {displayValue}
                </output>
            </div>
            <div className={styles.scrubberControls}>
                <button
                    type="button"
                    className={styles.stepButton}
                    aria-label={`${label}: ${buttonStep} dakika azalt`}
                    disabled={disabled || value <= min}
                    onClick={() => onChange(Math.max(min, value - buttonStep))}
                >
                    −
                </button>
                <div
                    className={styles.trackRail}
                    style={{ "--at": at } as CSSProperties}
                >
                    <span className={styles.trackFill} aria-hidden="true" />
                    {cliffPercent !== undefined && (
                        <span
                            className={styles.cliffMark}
                            style={{ "--cliff": cliffPercent } as CSSProperties}
                            aria-hidden="true"
                        />
                    )}
                    <DragRange
                        id={id}
                        name={id}
                        label={label}
                        min={min}
                        max={max}
                        step={step}
                        value={value}
                        valueText={valueText}
                        disabled={disabled}
                        onChange={onChange}
                        className={styles.sliderInput}
                    />
                    <i
                        className={`${kit.handle} ${styles.railHandle} ${kit.walk}`}
                        aria-hidden="true"
                    />
                </div>
                <button
                    type="button"
                    className={styles.stepButton}
                    aria-label={`${label}: ${buttonStep} dakika artır`}
                    disabled={disabled || value >= max}
                    onClick={() => onChange(Math.min(max, value + buttonStep))}
                >
                    +
                </button>
            </div>
        </div>
    );
}

function CapacityCurve({
    daylightHours,
    faultStartMin,
    expectedReturnMin,
    noticeMin,
    trippedCount,
    lostMw,
    lostMwhText,
}: {
    daylightHours: readonly HourImpact[];
    faultStartMin: number;
    expectedReturnMin: number;
    noticeMin: number;
    trippedCount: number;
    lostMw: number;
    lostMwhText: string;
}) {
    const remainingPoints = useMemo(
        () => curvePoints(daylightHours.map((h) => h.remainingMw)),
        [daylightHours],
    );
    const remainingPath = useMemo(
        () => linePath(remainingPoints),
        [remainingPoints],
    );
    const remainingAreaPath = useMemo(() => {
        if (!remainingPath) return "";
        const lastX = roundCoord(xScale(DAY_END_MIN));
        const firstX = roundCoord(xScale(DAY_START_MIN));
        return `${remainingPath} L${lastX},${BASELINE_Y} L${firstX},${BASELINE_Y} Z`;
    }, [remainingPath]);

    const lossPolygonPath = useMemo(() => {
        if (trippedCount === 0) return "";
        const reversed = [...remainingPoints].reverse();
        const top = PRE_FAULT_POINTS.map(([x, y]) => `${x},${y}`).join(" ");
        const bottom = reversed.map(([x, y]) => `${x},${y}`).join(" ");
        return `M${top} L${bottom} Z`;
    }, [remainingPoints, trippedCount]);

    const bandStart = Math.max(
        DAY_START_MIN,
        Math.min(DAY_END_MIN, faultStartMin),
    );
    const bandEnd = Math.max(
        DAY_START_MIN,
        Math.min(DAY_END_MIN, expectedReturnMin),
    );
    const showBand = trippedCount > 0 && bandEnd > bandStart;
    const bandX = roundCoord(xScale(bandStart));
    const bandW = roundCoord(xScale(bandEnd) - bandX);

    const noticeInDaylight =
        noticeMin >= DAY_START_MIN && noticeMin <= DAY_END_MIN;
    const noticeX = roundCoord(
        xScale(Math.max(DAY_START_MIN, Math.min(DAY_END_MIN, noticeMin))),
    );

    return (
        <figure className={styles.curveBox}>
            <figcaption className={styles.curveHead}>
                <span>Kapasite eğrisi (06:00–20:00)</span>
                <span className={styles.curveLegend} aria-hidden="true">
                    <span className={styles.legendGhost}>
                        Arıza öncesi tahmin
                    </span>
                    <span className={styles.legendRemain}>Kalan kapasite</span>
                </span>
            </figcaption>
            <div className={styles.svgFrame}>
                <svg
                    viewBox={`0 0 ${SVG_W} ${SVG_H}`}
                    role="img"
                    aria-label={
                        trippedCount === 0
                            ? "40 MW örnek sentetik santral tam kapasitede; arıza kaybı yok."
                            : `40 MW örnek sentetik santralde ${lostMw} MW devre dışı; gün ışığı üretim kaybı ${lostMwhText}.`
                    }
                    className={styles.svg}
                >
                    {showBand && (
                        <rect
                            x={bandX}
                            y={PAD_T}
                            width={bandW}
                            height={PLOT_H}
                            className={styles.faultBand}
                        />
                    )}
                    <StaticCurveGrid />
                    <path d={remainingAreaPath} className={styles.remainArea} />
                    {lossPolygonPath && (
                        <path
                            d={lossPolygonPath}
                            className={styles.lossArea}
                            data-testid="loss-polygon"
                        />
                    )}
                    <path
                        d={remainingPath}
                        className={styles.remainLine}
                        data-testid="remaining-curve"
                    />
                    {noticeInDaylight && (
                        <line
                            x1={noticeX}
                            y1={PAD_T}
                            x2={noticeX}
                            y2={BASELINE_Y}
                            className={styles.noticeLine}
                        />
                    )}
                </svg>
            </div>
            <p className={styles.syntheticNote}>
                Örnek sentetik santral (40 MW) — kendi santralinizde değerler
                farklı olabilir.
            </p>
        </figure>
    );
}

export function OutageRippleStage({ gates }: { gates: DeliveryGates }) {
    const gateMeta: Record<GateKind, { symbol: string; ariaLabel: string }> = {
        sale_and_plan: {
            symbol: "●",
            ariaLabel: `Satış ve plan açık (H−${gates.intradayGate})`,
        },
        plan_only: {
            symbol: "◐",
            ariaLabel: `Yalnız plan açık (H−${gates.planGate})`,
        },
        locked: { symbol: "×", ariaLabel: "Kilitli" },
    };
    const enabled = useClientEnabled();
    const [state, setState] = useState<OutageInput>(DEFAULT_STATE);
    const [copyState, setCopyState] = useState<CopyState>({ kind: "idle" });
    const copySeqRef = useRef(0);
    const controlPanelRef = useRef<HTMLDivElement>(null);
    const liveStripRef = useRef<HTMLDivElement>(null);

    const evaluation = useMemo(
        () => evaluateOutage(state, gates),
        [state, gates],
    );

    useLayoutEffect(() => {
        syncLiveStripHeight(controlPanelRef.current, liveStripRef.current);
    }, [evaluation]);

    useLayoutEffect(() => {
        const panel = controlPanelRef.current;
        const strip = liveStripRef.current;
        if (!panel || !strip) return;
        syncLiveStripHeight(panel, strip);
        if (typeof ResizeObserver === "undefined") {
            return () => {
                panel.style.removeProperty("--live-strip-height");
            };
        }
        const observer = new ResizeObserver(() =>
            syncLiveStripHeight(panel, strip),
        );
        observer.observe(strip);
        return () => {
            observer.disconnect();
            panel.style.removeProperty("--live-strip-height");
        };
    }, []);

    const resetCopy = useCallback(() => {
        copySeqRef.current += 1;
        setCopyState((prev) =>
            prev.kind === "idle" ? prev : { kind: "idle" },
        );
    }, []);

    const setRegime = useCallback(
        (regime: Regime) => {
            resetCopy();
            setState((prev) =>
                prev.regime === regime ? prev : { ...prev, regime },
            );
        },
        [resetCopy],
    );

    const toggleStation = useCallback(
        (index: StationIndex) => {
            resetCopy();
            setState((prev) => {
                const next = [...prev.tripped] as [
                    boolean,
                    boolean,
                    boolean,
                    boolean,
                ];
                next[index] = !next[index];
                return { ...prev, tripped: next };
            });
        },
        [resetCopy],
    );

    const setFaultStart = useCallback(
        (nextStart: number) => {
            resetCopy();
            setState((prev) => {
                const win = normalizeWindow(
                    nextStart,
                    prev.expectedReturnMin,
                    "start",
                );
                return { ...prev, ...win };
            });
        },
        [resetCopy],
    );

    const setExpectedReturn = useCallback(
        (nextEnd: number) => {
            resetCopy();
            setState((prev) => {
                const win = normalizeWindow(prev.faultStartMin, nextEnd, "end");
                return { ...prev, ...win };
            });
        },
        [resetCopy],
    );

    const setReportDelay = useCallback(
        (nextDelay: number) => {
            resetCopy();
            setState((prev) => ({
                ...prev,
                reportDelayMin: Math.min(
                    DELAY_MAX,
                    Math.max(DELAY_MIN, Math.round(nextDelay)),
                ),
            }));
        },
        [resetCopy],
    );

    const copyHandoff = useCallback(async () => {
        const seq = ++copySeqRef.current;
        const text = evaluation.handoffText;
        try {
            if (!navigator.clipboard?.writeText) {
                throw new Error("clipboard unavailable");
            }
            await navigator.clipboard.writeText(text);
            if (seq === copySeqRef.current) {
                setCopyState({ kind: "copied" });
            }
        } catch {
            if (seq === copySeqRef.current) {
                setCopyState({ kind: "failed", text });
            }
        }
    }, [evaluation.handoffText]);

    const endFormatted = formatClockWithDay(evaluation.expectedReturnMin).text;
    const lostMwhText = formatLossMwhTr(
        evaluation.lostTotalMwh,
        evaluation.hasDaylightLoss,
    );
    const cliffPercent = percentPos(DBP_WINDOW_MIN, DELAY_MIN, DELAY_MAX);

    return (
        <section
            id="ariza-etkisi"
            className={styles.stage}
            aria-label="Arıza etkisi ve bildirim akışı simülatörü"
            data-stage=""
        >
            {/* Left column on desktop, top flow on mobile: regime, breakers, timing scrubbers */}
            <div ref={controlPanelRef} className={styles.controlPanel}>
                <div
                    ref={liveStripRef}
                    className={styles.liveStrip}
                    data-tone={evaluation.dbp.tone}
                    data-testid="mobile-live-summary"
                    aria-hidden="true"
                >
                    <span className={styles.liveMetric}>
                        {evaluation.trippedCount === 0 ? (
                            <>
                                <strong>0 MW</strong> · Arıza yok
                            </>
                        ) : (
                            <>
                                <strong>−{evaluation.lostMw} MW</strong> ·{" "}
                                {lostMwhText} kayıp
                            </>
                        )}
                    </span>
                    <span className={styles.liveVerdict}>
                        {evaluation.trippedCount === 0 ? (
                            `${evaluation.availableMw} MW emre amade`
                        ) : (
                            <>
                                {evaluation.dbp.mandatoryThresholdMet
                                    ? `DBP sınırı ${evaluation.dbp.deadlineClock}`
                                    : `Eşik altı · DBP ${evaluation.dbp.deadlineClock}`}{" "}
                                ·{" "}
                                <strong>
                                    {stripDbpStatusText(
                                        evaluation.reportDelayMin,
                                    )}
                                </strong>
                            </>
                        )}
                    </span>
                </div>

                <div className={styles.panelBlock}>
                    <span className={styles.blockLabel} id="regime-label">
                        Satış ve bildirim düzeni
                    </span>
                    <div
                        className={styles.regimeGroup}
                        role="group"
                        aria-labelledby="regime-label"
                    >
                        <button
                            type="button"
                            className={styles.regimeButton}
                            aria-pressed={evaluation.regime === "direct"}
                            disabled={!enabled}
                            onClick={() => setRegime("direct")}
                        >
                            Doğrudan satış (≥30 MW)
                        </button>
                        <button
                            type="button"
                            className={styles.regimeButton}
                            aria-pressed={evaluation.regime === "aggregator"}
                            disabled={!enabled}
                            onClick={() => setRegime("aggregator")}
                        >
                            Toplayıcı altında
                        </button>
                    </div>
                </div>

                <div className={styles.panelBlock}>
                    <div className={styles.blockHeadRow}>
                        <span className={styles.blockLabel} id="breakers-label">
                            Köşk / trafo kesicileri (4 × {STATION_MW} MW)
                        </span>
                        <span className={styles.blockHint}>
                            Kapatmak için dokunun
                        </span>
                    </div>
                    <div
                        className={styles.breakerGrid}
                        role="group"
                        aria-labelledby="breakers-label"
                    >
                        {STATION_NAMES.map((name, idx) => {
                            const index = idx as StationIndex;
                            const isOff = state.tripped[index];
                            return (
                                <button
                                    key={name}
                                    type="button"
                                    className={styles.breakerTile}
                                    aria-pressed={isOff}
                                    data-tripped={isOff}
                                    disabled={!enabled}
                                    onClick={() => toggleStation(index)}
                                >
                                    <span className={styles.breakerName}>
                                        {name}
                                    </span>
                                    <span className={styles.breakerState}>
                                        {isOff
                                            ? `Devre dışı · −${STATION_MW} MW`
                                            : `Devrede · ${STATION_MW} MW`}
                                    </span>
                                </button>
                            );
                        })}
                    </div>
                </div>

                <div className={styles.scrubbersBox}>
                    <ScrubberRow
                        id="fault-start"
                        label="Arıza başlangıcı"
                        displayValue={clock(evaluation.faultStartMin)}
                        min={MIN_FAULT_START_MIN}
                        max={MAX_FAULT_START_MIN}
                        step={TIME_STEP_MIN}
                        buttonStep={TIME_BUTTON_STEP_MIN}
                        value={evaluation.faultStartMin}
                        valueText={`Arıza başlangıcı ${clock(evaluation.faultStartMin)}`}
                        disabled={!enabled}
                        onChange={setFaultStart}
                    />
                    <ScrubberRow
                        id="expected-return"
                        label="Beklenen dönüş"
                        displayValue={endFormatted}
                        min={MIN_RETURN_MIN}
                        max={MAX_RETURN_MIN}
                        step={TIME_STEP_MIN}
                        buttonStep={TIME_BUTTON_STEP_MIN}
                        value={evaluation.expectedReturnMin}
                        valueText={`Beklenen dönüş ${endFormatted}`}
                        disabled={!enabled}
                        onChange={setExpectedReturn}
                    />
                    <ScrubberRow
                        id="report-delay"
                        label="Bildirim gecikmesi (DBP 1 saat sınırı)"
                        displayValue={`${evaluation.reportDelayMin} dk`}
                        min={DELAY_MIN}
                        max={DELAY_MAX}
                        step={1}
                        buttonStep={1}
                        value={evaluation.reportDelayMin}
                        valueText={`${evaluation.reportDelayMin} dakika gecikme · ${evaluation.dbp.badge}`}
                        disabled={!enabled}
                        cliffPercent={cliffPercent}
                        onChange={setReportDelay}
                    />
                    <div
                        className={styles.delayPresets}
                        role="group"
                        aria-label="Hızlı DBP gecikme eşikleri"
                    >
                        {DELAY_PRESETS.map((preset) => (
                            <button
                                key={preset}
                                type="button"
                                className={styles.presetButton}
                                aria-pressed={
                                    evaluation.reportDelayMin === preset
                                }
                                data-cliff={preset >= DBP_WINDOW_MIN}
                                disabled={!enabled}
                                onClick={() => setReportDelay(preset)}
                            >
                                {preset} dk
                            </button>
                        ))}
                    </div>
                </div>
            </div>

            {/* Right column on desktop, immediately below scrubbers on mobile: curve, DBP decision, KPIs, hourly gate matrix */}
            <div className={styles.visualPanel}>
                <CapacityCurve
                    daylightHours={evaluation.daylightHours}
                    faultStartMin={evaluation.faultStartMin}
                    expectedReturnMin={evaluation.expectedReturnMin}
                    noticeMin={evaluation.noticeMin}
                    trippedCount={evaluation.trippedCount}
                    lostMw={evaluation.lostMw}
                    lostMwhText={lostMwhText}
                />

                <div
                    className={styles.dbpCard}
                    role="status"
                    aria-label="DBP bildirim durumu"
                    data-tone={evaluation.dbp.tone}
                    data-testid="dbp-verdict"
                >
                    <div className={styles.dbpHeader}>
                        <strong className={styles.dbpHeadline}>
                            {evaluation.dbp.headline}
                        </strong>
                        <span className={styles.dbpBadge}>
                            {evaluation.dbp.badge}
                        </span>
                    </div>
                    <p className={styles.dbpDetail}>{evaluation.dbp.detail}</p>
                    <p className={styles.dbpThreshold}>
                        {evaluation.dbp.thresholdNote}
                    </p>
                    {evaluation.dbp.nightNote && (
                        <p
                            className={styles.dbpNightNote}
                            data-testid="night-dbp-note"
                        >
                            {evaluation.dbp.nightNote}
                        </p>
                    )}
                </div>

                <div
                    className={styles.kpiGrid}
                    aria-label="Anlık kapasite özeti"
                >
                    <div className={styles.kpiCard}>
                        <span className={styles.kpiLabel}>Devre dışı güç</span>
                        <output
                            className={styles.kpiValue}
                            data-testid="lost-mw"
                        >
                            {evaluation.lostMw} MW
                        </output>
                    </div>
                    <div className={styles.kpiCard}>
                        <span className={styles.kpiLabel}>
                            Kalan emre amade
                        </span>
                        <output
                            className={styles.kpiValue}
                            data-testid="available-mw"
                        >
                            {evaluation.availableMw} MW
                        </output>
                    </div>
                    <div className={styles.kpiCard}>
                        <span className={styles.kpiLabel}>Gün ışığı kaybı</span>
                        <output
                            className={styles.kpiValue}
                            data-testid="lost-mwh"
                        >
                            {lostMwhText}
                        </output>
                    </div>
                    <div className={styles.kpiCard}>
                        <span className={styles.kpiLabel}>Arıza süresi</span>
                        <output
                            className={styles.kpiValue}
                            data-testid="fault-duration"
                        >
                            {evaluation.trippedCount === 0
                                ? "0 dk"
                                : formatDurationTr(evaluation.durationMin)}
                        </output>
                    </div>
                </div>

                <div
                    className={styles.gateBox}
                    aria-label="Saatlik piyasa kapıları"
                >
                    <div className={styles.gateHead}>
                        <span>
                            Piyasa kapıları · Bildirim anı{" "}
                            <strong data-testid="notice-clock">
                                {evaluation.noticeClock}
                            </strong>
                        </span>
                        <span className={styles.gateSummary}>
                            {evaluation.trippedCount === 0
                                ? "Etkilenen saat yok"
                                : `${evaluation.affectedHours.length} saat etkileniyor`}
                        </span>
                    </div>
                    <ol className={styles.gateStrip} data-testid="gate-strip">
                        {evaluation.daylightHours.map((slot) => {
                            const meta = gateMeta[slot.gate];
                            return (
                                <li
                                    key={slot.hour}
                                    className={styles.gateCell}
                                    data-gate={slot.gate}
                                    data-affected={slot.affected}
                                    title={`${slot.span}: ${meta.ariaLabel}${slot.affected ? " (arıza aralığında)" : ""}`}
                                >
                                    <span
                                        className={styles.gateSymbol}
                                        aria-hidden="true"
                                    >
                                        {meta.symbol}
                                    </span>
                                    <span className={styles.gateHour}>
                                        {String(slot.hour).padStart(2, "0")}
                                    </span>
                                    <span className="sr-only">
                                        {slot.span}: {meta.ariaLabel}
                                        {slot.affected
                                            ? ", arıza aralığında"
                                            : ""}
                                    </span>
                                </li>
                            );
                        })}
                    </ol>
                    <div className={styles.gateLegend}>
                        <span
                            className={styles.legendChip}
                            data-gate="sale_and_plan"
                        >
                            <span aria-hidden="true">●</span> Satış ve plan
                            {`(H−${gates.intradayGate})`}
                        </span>
                        <span
                            className={styles.legendChip}
                            data-gate="plan_only"
                        >
                            <span aria-hidden="true">◐</span> Yalnız plan{" "}
                            {`(H−${gates.planGate})`}
                        </span>
                        <span className={styles.legendChip} data-gate="locked">
                            <span aria-hidden="true">×</span> Kilitli
                        </span>
                        <span
                            className={styles.legendChip}
                            data-affected-key="true"
                        >
                            Çerçeveli: arıza saati
                        </span>
                    </div>
                    {evaluation.affectedNightHours.length > 0 && (
                        <p
                            className={styles.nightHoursNote}
                            data-testid="affected-night-hours"
                        >
                            Gece aralığı etkileniyor:{" "}
                            {evaluation.affectedNightHours
                                .map((h) => clock(h * 60))
                                .join(", ")}{" "}
                            (üretim 0,0 MWh).
                        </p>
                    )}
                    <p className={styles.caveat} data-testid="teias-caveat">
                        TEİAŞ talimatı veya kısıt listesi KGÜP&apos;ü daha erken
                        kilitleyebilir.
                    </p>
                </div>
            </div>

            {/* Bottom full-width / secondary card: WhatsApp / DBP Handoff Message */}
            <div className={styles.handoffCard}>
                <div className={styles.handoffHead}>
                    <div>
                        <h2 className={styles.handoffTitle}>
                            WhatsApp / DBP bildirim metni
                        </h2>
                        <p className={styles.handoffSub}>
                            Saha mühendisinden ticaret masasına veya toplayıcıya
                            tek dokunuşla iletilecek özet.
                        </p>
                    </div>
                    <button
                        type="button"
                        className={styles.copyButton}
                        disabled={!enabled || evaluation.trippedCount === 0}
                        onClick={() => void copyHandoff()}
                    >
                        Mesajı kopyala
                    </button>
                </div>
                <pre
                    className={styles.handoffPreview}
                    data-testid="handoff-preview"
                >
                    {evaluation.handoffText}
                </pre>
                <div
                    role="status"
                    aria-label="Kopyalama durumu"
                    className={styles.copyStatus}
                    data-copy-state={copyState.kind}
                >
                    {copyState.kind === "copied" && "Mesaj kopyalandı."}
                    {copyState.kind === "failed" &&
                        "Kopyalanamadı. Metni seçip kopyalayın."}
                </div>
                {copyState.kind === "failed" && (
                    <textarea
                        className={kit.manual}
                        aria-label="Kopyalanacak arıza mesajı"
                        readOnly
                        value={copyState.text}
                        onFocus={(event) => event.currentTarget.select()}
                    />
                )}
            </div>
        </section>
    );
}
