"use client";

import {
    useCallback,
    useMemo,
    useState,
    useSyncExternalStore,
    type CSSProperties,
    type ReactNode,
} from "react";
import { DragRange } from "../drag-range";
import { linearScale } from "../drawing";
import kit from "../instrument.module.css";
import {
    BASELOAD_MAX,
    BASELOAD_MIN,
    BASELOAD_STEP,
    DEFAULT_STATE,
    DURATION_OPTIONS,
    LOAD_MAX,
    LOAD_MIN,
    LOAD_STEP,
    WORKED_EXAMPLE_STATE,
    clampState,
    evaluateSelfConsumption,
    formatHour,
    formatKwTr,
    formatKwhTr,
    formatTiedStartsTr,
    formatWindow,
    type HourEnergyBalance,
    type SelfConsumptionEvaluation,
    type SelfConsumptionInput,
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

const SVG_W = 440;
const SVG_H = 220;
const PAD_L = 48;
const PAD_R = 16;
const PAD_T = 34;
const PAD_B = 30;
const PLOT_H = SVG_H - PAD_T - PAD_B;
const HOUR_TICKS = [0, 6, 12, 18, 24] as const;

const xScale = linearScale([0, 24], [PAD_L, SVG_W - PAD_R]);
const roundCoord = (value: number) => Math.round(value * 10) / 10;

function percentPosition(value: number, min: number, max: number): number {
    if (max <= min) return 0;
    return Math.min(
        100,
        Math.max(0, Number((((value - min) / (max - min)) * 100).toFixed(2))),
    );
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

function buildSolarAreaPath(
    values: readonly (number | null)[],
    yScale: (kw: number) => number,
    baseY: number,
): string {
    const segments: string[] = [];
    let startIdx: number | null = null;

    const flush = (endIdx: number) => {
        if (startIdx === null) return;
        const firstX = roundCoord(xScale(startIdx));
        const lastX = roundCoord(xScale(endIdx));
        const cmds: string[] = [`M${firstX},${baseY}`];
        for (let h = startIdx; h < endIdx; h++) {
            const x1 = roundCoord(xScale(h));
            const x2 = roundCoord(xScale(h + 1));
            const y = roundCoord(yScale(values[h]!));
            cmds.push(`L${x1},${y} H${x2}`);
        }
        cmds.push(`L${lastX},${baseY} Z`);
        segments.push(cmds.join(" "));
        startIdx = null;
    };

    for (let h = 0; h < 24; h++) {
        const kw = values[h];
        if (kw === null || kw === undefined) {
            flush(h);
        } else if (startIdx === null) {
            startIdx = h;
        }
    }
    flush(24);
    return segments.join(" ");
}

function yAxisTicksFor(yMax: number): readonly number[] {
    if (yMax <= 600) return [0, 200, 400, 600];
    if (yMax <= 800) return [0, 200, 400, 600, 800];
    return [0, 250, 500, 750, 1000];
}

function ControlSlider({
    id,
    label,
    labelContent,
    displayValue,
    hint,
    min,
    max,
    step,
    stepUnit,
    value,
    valueText,
    disabled,
    onChange,
}: {
    id: string;
    label: string;
    labelContent?: ReactNode;
    displayValue: string;
    hint?: string;
    min: number;
    max: number;
    step: number;
    stepUnit: string;
    value: number;
    valueText: string;
    disabled: boolean;
    onChange: (next: number) => void;
}) {
    const at = percentPosition(value, min, max);
    return (
        <div className={styles.fieldGroup}>
            <div className={styles.fieldHeader}>
                <label htmlFor={id}>{labelContent ?? label}</label>
                <span className={styles.fieldValue}>{displayValue}</span>
            </div>
            <div className={styles.sliderRow}>
                <button
                    type="button"
                    className={styles.stepBtn}
                    aria-label={`${label}: ${step} ${stepUnit} azalt`}
                    disabled={disabled || value <= min}
                    onClick={() => onChange(Math.max(min, value - step))}
                >
                    −
                </button>
                <div
                    className={styles.railWrap}
                    style={{ "--at": at } as CSSProperties}
                >
                    <span className={styles.railFill} aria-hidden="true" />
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
                        className={styles.rangeInput}
                    />
                    <i
                        className={`${kit.handle} ${styles.thumb} ${kit.walk}`}
                        aria-hidden="true"
                    />
                </div>
                <button
                    type="button"
                    className={styles.stepBtn}
                    aria-label={`${label}: ${step} ${stepUnit} artır`}
                    disabled={disabled || value >= max}
                    onClick={() => onChange(Math.min(max, value + step))}
                >
                    +
                </button>
            </div>
            {hint && <span className={styles.fieldHint}>{hint}</span>}
        </div>
    );
}

function SolarCurveChart({
    evaluation,
}: {
    evaluation: SelfConsumptionEvaluation;
}) {
    const { input, current, optimal, isOptimal, allStartsEqual } = evaluation;
    const peakDemand = input.baseloadKw + input.loadKw;
    const yMax = Math.max(600, Math.ceil(peakDemand / 200) * 200);
    const yTicks = yAxisTicksFor(yMax);
    const yScale = useMemo(
        () => linearScale([0, yMax], [PAD_T + PLOT_H, PAD_T]),
        [yMax],
    );
    const baseY = roundCoord(yScale(0));
    const baseloadY = roundCoord(yScale(input.baseloadKw));

    const solarValues = useMemo(
        () => current.hours.map((h) => h.solarKw),
        [current.hours],
    );
    const clearValues = useMemo(
        () => current.hours.map((h) => h.clearSolarKw),
        [current.hours],
    );
    const solarAreaPath = useMemo(
        () => buildSolarAreaPath(solarValues, yScale, baseY),
        [solarValues, yScale, baseY],
    );
    const solarLinePath = useMemo(
        () => buildStepPath(solarValues, yScale),
        [solarValues, yScale],
    );
    const clearGhostPath = useMemo(
        () => (input.cloudStress ? buildStepPath(clearValues, yScale) : ""),
        [input.cloudStress, clearValues, yScale],
    );

    const activeHours: readonly HourEnergyBalance[] = current.hours.slice(
        input.startHour,
        input.startHour + input.durationHours,
    );
    const blockX = roundCoord(xScale(input.startHour));
    const blockW = roundCoord(
        xScale(input.startHour + input.durationHours) - blockX,
    );
    const blockTopY = roundCoord(yScale(peakDemand));
    const blockH = roundCoord(baseloadY - blockTopY);

    const showOptimalGhost =
        !isOptimal && !allStartsEqual && optimal !== null && input.loadKw > 0;
    const optX = optimal ? roundCoord(xScale(optimal.bestStartHour)) : 0;

    const windowLabel = formatWindow(input.startHour, input.durationHours);
    const ariaLabel = `24 saatlik örnek güneş eğrisi, ${formatKwTr(input.baseloadKw)} sabit taban yükü ve ${windowLabel} arasında ${formatKwTr(input.loadKw)} kaydırılabilir yük. Ek şebeke çekişi ${formatKwhTr(current.incrementalGridKwh)}.`;

    return (
        <figure className={`${styles.card} ${styles.figure}`}>
            <figcaption className={styles.figureHead}>
                <span>24 saatlik güç dengesi (kW)</span>
                <span className={styles.legend} aria-hidden="true">
                    <span className={styles.legendItem}>
                        <i
                            className={`${styles.swatch} ${styles.swatchSolar}`}
                        />
                        Brüt AC güneş
                    </span>
                    <span className={styles.legendItem}>
                        <i
                            className={`${styles.swatch} ${styles.swatchBase}`}
                        />
                        Taban yükü
                    </span>
                    <span className={styles.legendItem}>
                        <i
                            className={`${styles.swatch} ${styles.swatchCovered}`}
                        />
                        Güneşten yük
                    </span>
                    <span className={styles.legendItem}>
                        <i
                            className={`${styles.swatch} ${styles.swatchGrid}`}
                        />
                        Şebekeden ek çekiş
                    </span>
                </span>
            </figcaption>
            <div className={styles.svgFrame}>
                <svg
                    viewBox={`0 0 ${SVG_W} ${SVG_H}`}
                    role="img"
                    aria-label={ariaLabel}
                    className={styles.svg}
                    data-testid="self-consumption-svg"
                >
                    <defs>
                        <pattern
                            id="sc-grid-hatch"
                            width="8"
                            height="8"
                            patternUnits="userSpaceOnUse"
                            patternTransform="rotate(45)"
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
                        {yTicks.map((kw) => {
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
                                        y={y + 4.5}
                                        textAnchor="end"
                                        className={styles.axisLabel}
                                    >
                                        {kw}
                                    </text>
                                </g>
                            );
                        })}
                        <text
                            x={PAD_L - 6}
                            y={PAD_T - 18}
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

                    {/* Layer (a): hourly gross AC solar generation */}
                    <path
                        d={solarAreaPath}
                        className={styles.solarArea}
                        data-testid="solar-area"
                    />
                    {clearGhostPath && (
                        <path
                            d={clearGhostPath}
                            className={styles.clearGhostLine}
                            data-testid="clear-sky-ghost"
                        />
                    )}
                    <path d={solarLinePath} className={styles.solarLine} />

                    {/* Layer (b): constant baseload */}
                    {input.baseloadKw > 0 && (
                        <g data-testid="baseload-layer">
                            <rect
                                x={PAD_L}
                                y={baseloadY}
                                width={SVG_W - PAD_L - PAD_R}
                                height={roundCoord(baseY - baseloadY)}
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

                    {/* Optional dashed hint of optimal window */}
                    {showOptimalGhost && (
                        <rect
                            x={optX}
                            y={blockTopY}
                            width={blockW}
                            height={blockH}
                            className={styles.optimalGhost}
                            data-testid="optimal-ghost"
                        />
                    )}

                    {/* Layer (c): shiftable load block split into solar-covered vs grid-import slices */}
                    {input.loadKw > 0 && (
                        <g data-testid="shiftable-load-layer">
                            {activeHours.map((slot) => {
                                const sx = roundCoord(xScale(slot.hour));
                                const sw = roundCoord(
                                    xScale(slot.hour + 1) - sx,
                                );
                                const solarPart = slot.incrementalSolarKwh ?? 0;
                                const gridPart = slot.incrementalGridKwh ?? 0;
                                const solarTopY = roundCoord(
                                    yScale(input.baseloadKw + solarPart),
                                );
                                const solarH = roundCoord(
                                    baseloadY - solarTopY,
                                );
                                const gridH = roundCoord(solarTopY - blockTopY);
                                return (
                                    <g key={slot.hour}>
                                        {solarPart > 0 && (
                                            <rect
                                                x={sx}
                                                y={solarTopY}
                                                width={sw}
                                                height={solarH}
                                                className={styles.loadSolarRect}
                                            />
                                        )}
                                        {gridPart > 0 && (
                                            <rect
                                                x={sx}
                                                y={blockTopY}
                                                width={sw}
                                                height={gridH}
                                                className={styles.loadGridRect}
                                            />
                                        )}
                                    </g>
                                );
                            })}
                            <rect
                                x={blockX}
                                y={blockTopY}
                                width={blockW}
                                height={blockH}
                                className={styles.loadFrame}
                            />
                        </g>
                    )}
                </svg>
            </div>
            <p className={styles.chartCaption}>
                Örnek sentetik tesis (600 kW AC tepe üretim, saatlik brüt AC
                ortalaması). Kesikli yeşil çerçeve mevcut yük için en düşük
                şebeke çekişli pencereyi gösterir.
            </p>
        </figure>
    );
}

function ScheduleSummaryCard({
    evaluation,
    previousStart,
    onRevert,
}: {
    evaluation: SelfConsumptionEvaluation;
    previousStart: number | null;
    onRevert: () => void;
}) {
    const {
        input,
        current,
        optimal,
        avoidableGridKwh,
        isOptimal,
        allStartsEqual,
    } = evaluation;
    const currentWindow = formatWindow(input.startHour, input.durationHours);
    const optimalWindow = optimal
        ? formatWindow(optimal.bestStartHour, input.durationHours)
        : "—";

    const priorMetrics = useMemo(() => {
        if (previousStart === null || previousStart === input.startHour) {
            return null;
        }
        return evaluateSelfConsumption({
            ...input,
            startHour: previousStart,
        }).current;
    }, [previousStart, input]);

    const statusTone = !optimal
        ? "unknown"
        : allStartsEqual
          ? "neutral"
          : isOptimal
            ? "true"
            : "false";

    const headline = !optimal
        ? "Eksik güneş saatleri nedeniyle en uygun pencere hesaplanamadı"
        : allStartsEqual
          ? `Bu yük düzeyinde saati değiştirmek ek şebeke çekişini değiştirmiyor (${formatKwhTr(current.incrementalGridKwh)} ek çekiş)`
          : isOptimal
            ? `Seçili pencere (${currentWindow}) en düşük şebeke çekişini veriyor (${formatKwhTr(current.incrementalGridKwh)} ek çekiş)`
            : `${optimalWindow} penceresi ${formatKwhTr(avoidableGridKwh)} daha az şebeke çekişi sağlar`;

    const tieNote =
        optimal && !allStartsEqual && optimal.tiedStartHours.length > 1
            ? `Eşit minimum: ${formatTiedStartsTr(optimal.tiedStartHours)} aynı en düşük şebeke çekişini (${formatKwhTr(optimal.incrementalGridKwh)}) verir; yük karşılandıktan sonra kalan güneş üretimi en yüksek pencere ${optimalWindow} aralığındadır.`
            : null;

    return (
        <div
            className={styles.statusCard}
            role="status"
            aria-label="Yük zamanlama özeti"
            data-optimal={statusTone}
            data-testid="schedule-status"
        >
            <strong className={styles.statusHeadline}>{headline}</strong>
            {optimal && !allStartsEqual && !isOptimal && (
                <p className={styles.statusDetail}>
                    Aynı {formatKwhTr(current.loadWorkKwh)} elektrik tüketimi
                    için mevcut <strong>{currentWindow}</strong> (
                    {formatKwhTr(current.incrementalGridKwh)} ek çekiş) yerine{" "}
                    <strong>{optimalWindow}</strong> (
                    {formatKwhTr(optimal.incrementalGridKwh)} ek çekiş).
                </p>
            )}
            {optimal && !allStartsEqual && isOptimal && !priorMetrics && (
                <p className={styles.statusDetail}>
                    Seçili <strong>{currentWindow}</strong> penceresi{" "}
                    {formatKwhTr(current.loadWorkKwh)} elektrik tüketimi için
                    günün en düşük ek şebeke çekişini veriyor.
                </p>
            )}
            {priorMetrics && previousStart !== null && (
                <p className={styles.statusDetail} data-testid="prior-compare">
                    Önceki seçim{" "}
                    <strong>
                        {formatWindow(previousStart, input.durationHours)}
                    </strong>{" "}
                    ({formatKwhTr(priorMetrics.incrementalGridKwh)} ek çekiş) →
                    şimdi <strong>{currentWindow}</strong> (
                    {formatKwhTr(current.incrementalGridKwh)} ek çekiş).
                </p>
            )}
            {priorMetrics && (
                <div>
                    <button
                        type="button"
                        className={styles.revertAction}
                        onClick={onRevert}
                    >
                        Önceki saate dön ({formatHour(previousStart!)})
                    </button>
                </div>
            )}
            {tieNote && (
                <p className={styles.tieNote} data-testid="tie-note">
                    {tieNote}
                </p>
            )}
            {input.cloudStress && (
                <p className={styles.cloudNote} data-testid="cloud-note">
                    Sentetik stres testi (−%20): gerçek hava tahmini değildir;
                    güneş eğrisi %20 düştüğünde seçili pencerenin şebekeye düşüp
                    düşmediğini gösterir.
                </p>
            )}
        </div>
    );
}

export function SelfConsumptionStage() {
    const enabled = useClientEnabled();
    const [state, setState] = useState<SelfConsumptionInput>(DEFAULT_STATE);
    const [previousStart, setPreviousStart] = useState<number | null>(null);

    const evaluation = useMemo(() => evaluateSelfConsumption(state), [state]);
    const { input, maxStartHour, current, optimal, isOptimal, allStartsEqual } =
        evaluation;

    const updateState = useCallback(
        (updater: (prev: SelfConsumptionInput) => SelfConsumptionInput) => {
            setPreviousStart(null);
            setState((prev) => clampState(updater(prev)));
        },
        [],
    );

    const handleShowOptimal = useCallback(() => {
        if (!optimal || allStartsEqual) return;
        setPreviousStart(input.startHour);
        setState((prev) =>
            clampState({ ...prev, startHour: optimal.bestStartHour }),
        );
    }, [optimal, allStartsEqual, input.startHour]);

    const handleRevert = useCallback(() => {
        if (previousStart === null) return;
        const target = previousStart;
        setPreviousStart(null);
        setState((prev) => clampState({ ...prev, startHour: target }));
    }, [previousStart]);

    const handleToggleCloud = useCallback(() => {
        setPreviousStart(null);
        setState((prev) => ({ ...prev, cloudStress: !prev.cloudStress }));
    }, []);

    const handleApplyWorkedExample = useCallback(() => {
        setPreviousStart(null);
        setState(WORKED_EXAMPLE_STATE);
    }, []);

    const windowText = formatWindow(input.startHour, input.durationHours);
    const gridCardEmphasis =
        current.incrementalGridKwh === null
            ? "missing"
            : current.incrementalGridKwh > 0
              ? "grid"
              : "solar";
    const solarCardEmphasis =
        current.incrementalSolarKwh === null ? "missing" : "solar";

    return (
        <section
            id="oz-tuketim-araci"
            className={styles.stage}
            aria-label="Öz tüketim ve yük kaydırma simülatörü"
            data-stage=""
        >
            <div className={styles.controlsCol}>
                <div className={`${styles.card} ${styles.controlsCard}`}>
                    <ControlSlider
                        id="load-start-hour"
                        label="Yük başlangıç saati"
                        displayValue={windowText}
                        min={0}
                        max={maxStartHour}
                        step={1}
                        stepUnit="saat"
                        value={input.startHour}
                        valueText={`${windowText} arası`}
                        disabled={!enabled}
                        onChange={(next) =>
                            updateState((prev) => ({
                                ...prev,
                                startHour: next,
                            }))
                        }
                    />

                    <div className={styles.fieldGroup}>
                        <div className={styles.fieldHeader}>
                            <span id="duration-label">Çalışma süresi</span>
                            <span className={styles.fieldValue}>
                                {input.durationHours} saat
                            </span>
                        </div>
                        <div
                            className={styles.durationGrid}
                            role="group"
                            aria-labelledby="duration-label"
                        >
                            {DURATION_OPTIONS.map((hours) => (
                                <button
                                    key={hours}
                                    type="button"
                                    className={styles.durationBtn}
                                    aria-pressed={input.durationHours === hours}
                                    disabled={!enabled}
                                    onClick={() =>
                                        updateState((prev) => ({
                                            ...prev,
                                            durationHours: hours,
                                        }))
                                    }
                                >
                                    {hours} saat
                                </button>
                            ))}
                        </div>
                    </div>

                    <ControlSlider
                        id="shiftable-load-kw"
                        label="Kaydırılabilir yük gücü"
                        displayValue={formatKwTr(input.loadKw)}
                        hint={`Toplam kaydırılabilir tüketim: ${formatKwhTr(current.loadWorkKwh)}`}
                        min={LOAD_MIN}
                        max={LOAD_MAX}
                        step={LOAD_STEP}
                        stepUnit="kW"
                        value={input.loadKw}
                        valueText={formatKwTr(input.loadKw)}
                        disabled={!enabled}
                        onChange={(next) =>
                            updateState((prev) => ({ ...prev, loadKw: next }))
                        }
                    />

                    <ControlSlider
                        id="baseload-kw"
                        label="Sabit taban yükü (Bt)"
                        labelContent={
                            <>
                                Sabit taban yükü (B<sub>t</sub>)
                            </>
                        }
                        displayValue={formatKwTr(input.baseloadKw)}
                        hint="Kaydırılabilir yükü taban yüke ayrıca eklemeyin."
                        min={BASELOAD_MIN}
                        max={BASELOAD_MAX}
                        step={BASELOAD_STEP}
                        stepUnit="kW"
                        value={input.baseloadKw}
                        valueText={formatKwTr(input.baseloadKw)}
                        disabled={!enabled}
                        onChange={(next) =>
                            updateState((prev) => ({
                                ...prev,
                                baseloadKw: next,
                            }))
                        }
                    />

                    <div className={styles.actionRow}>
                        <button
                            type="button"
                            className={styles.primaryAction}
                            disabled={
                                !enabled ||
                                !optimal ||
                                allStartsEqual ||
                                (isOptimal &&
                                    input.startHour === optimal.bestStartHour)
                            }
                            onClick={handleShowOptimal}
                        >
                            En düşük şebeke çekişini göster
                        </button>
                        <button
                            type="button"
                            className={styles.stressToggle}
                            aria-pressed={input.cloudStress}
                            disabled={!enabled}
                            onClick={handleToggleCloud}
                        >
                            Bulut geçerse (−%20)?
                        </button>
                        <button
                            type="button"
                            className={styles.presetAction}
                            disabled={!enabled}
                            onClick={handleApplyWorkedExample}
                        >
                            Örnek pompa (200 kW · 2 saat)
                        </button>
                    </div>
                </div>

                <ScheduleSummaryCard
                    evaluation={evaluation}
                    previousStart={previousStart}
                    onRevert={handleRevert}
                />
            </div>

            <div className={styles.chartCol}>
                <SolarCurveChart evaluation={evaluation} />

                <div role="group" aria-label="Enerji dengesi (kWh)">
                    <dl className={styles.kpiGrid}>
                        <div
                            className={styles.kpiCard}
                            data-emphasis={gridCardEmphasis}
                        >
                            <dt className={styles.kpiLabel}>
                                Yükten doğan ek şebeke çekişi
                            </dt>
                            <dd
                                className={styles.kpiValue}
                                data-testid="incremental-grid-kwh"
                            >
                                {formatKwhTr(current.incrementalGridKwh)}
                            </dd>
                            <dd className={styles.kpiSub}>
                                Taban yüke kıyasla ({windowText})
                            </dd>
                        </div>

                        <div
                            className={styles.kpiCard}
                            data-emphasis={solarCardEmphasis}
                        >
                            <dt className={styles.kpiLabel}>
                                Yükün güneşten karşılanan payı
                            </dt>
                            <dd
                                className={styles.kpiValue}
                                data-testid="load-solar-kwh"
                            >
                                {formatKwhTr(current.incrementalSolarKwh)}
                            </dd>
                            <dd
                                className={styles.kpiSub}
                                data-testid="load-solar-share"
                            >
                                {current.loadSolarShareText} /{" "}
                                {formatKwhTr(current.loadWorkKwh)}
                            </dd>
                        </div>

                        <div className={styles.kpiCard}>
                            <dt className={styles.kpiLabel}>
                                Günlük toplam şebeke çekişi
                            </dt>
                            <dd
                                className={styles.kpiValue}
                                data-testid="total-grid-kwh"
                            >
                                {formatKwhTr(current.totalGridKwh)}
                            </dd>
                            <dd className={styles.kpiSub}>
                                E<sub>şebeke</sub> = Σ max(0, B<sub>t</sub> + L
                                <sub>t</sub> − G<sub>t</sub>) · Δt
                            </dd>
                        </div>

                        <div className={styles.kpiCard}>
                            <dt className={styles.kpiLabel}>
                                Günlük güneş öz tüketimi
                            </dt>
                            <dd
                                className={styles.kpiValue}
                                data-testid="total-self-kwh"
                            >
                                {formatKwhTr(current.totalSelfKwh)}
                            </dd>
                            <dd className={styles.kpiSub}>
                                E<sub>öz</sub> = Σ min(G<sub>t</sub>, B
                                <sub>t</sub> + L<sub>t</sub>) · Δt
                            </dd>
                        </div>
                    </dl>
                </div>

                <p className={styles.kwhCaveat} data-testid="kwh-caveat">
                    Yalnızca <strong>kWh</strong> enerji dengesidir. Kaçınılan
                    şebeke çekişi otomatik olarak TL fatura tasarrufuna eşit
                    değildir; satıştan vazgeçilen fazla enerji geliri, dağıtım
                    bedelleri ve saatlik mahsuplaşma kuralları tarifenize göre
                    değişir.
                </p>
            </div>
        </section>
    );
}
