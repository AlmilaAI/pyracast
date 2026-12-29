"use client";

import {
    useId,
    useState,
    useSyncExternalStore,
    type CSSProperties,
} from "react";
import { DragRange } from "../drag-range";
import {
    CITY_PRESETS,
    DATE_PRESETS,
    DEFAULT_CITY,
    DEFAULT_DATE,
    DEFAULT_SHIFT_MIN,
    MAX_DATE,
    MAX_SHIFT_MIN,
    MIN_DATE,
    MIN_SHIFT_MIN,
    PLOT_BOTTOM,
    PLOT_H,
    PLOT_LEFT,
    PLOT_RIGHT,
    PLOT_TOP,
    QUICK_SHIFTS,
    SHIFT_STEP_MIN,
    SVG_H,
    SVG_W,
    evaluateSunriseTest,
    formatMwh,
    formatPct,
    formatShiftDescription,
    formatShiftLabel,
    fracToX,
    isValidDateInRange,
    mwToY,
    type CityId,
    type ProfileMode,
    type SunriseEvaluation,
} from "./model";
import styles from "./page.module.css";

const Y_TICKS = [0, 2, 4, 6, 8, 10] as const;

const noopSubscribe = () => () => {};

function useHydrated(): boolean {
    return useSyncExternalStore(
        noopSubscribe,
        () => true,
        () => false,
    );
}

function verdictText(evalState: SunriseEvaluation): string {
    if (evalState.verdict === "dark-leak") {
        return `Dark-hour leak · ${evalState.darkQuarterCount} dark ${evalState.darkQuarterCount === 1 ? "quarter" : "quarters"}`;
    }
    if (evalState.verdict === "silent-shift") {
        return "Passes sunrise check · Still shifted";
    }
    if (evalState.verdict === "subtle-shift") {
        return "No dark-hour leak · Check hourly phase";
    }
    return "Aligned with solar window";
}

function dstSummaryText(evalState: SunriseEvaluation): string {
    const base = `${evalState.city.name} (${evalState.city.timeZone}) · ${evalState.date} · ${evalState.durationHours} h (${evalState.quarterCount} quarters)`;
    if (evalState.dstKind === "spring-forward") {
        return `${base} · Spring DST (${evalState.startOffsetLabel} → ${evalState.endOffsetLabel})`;
    }
    if (evalState.dstKind === "fall-back") {
        return `${base} · Fall DST (${evalState.startOffsetLabel} → ${evalState.endOffsetLabel})`;
    }
    return `${base} · ${evalState.startOffsetLabel}`;
}

function SunriseChart({ evalState }: { evalState: SunriseEvaluation }) {
    const sunriseX = fracToX(evalState.sunriseFrac);
    const sunsetX = fracToX(evalState.sunsetFrac);
    const dstX =
        evalState.dstMarkerFrac !== null
            ? fracToX(evalState.dstMarkerFrac)
            : null;
    const sunriseAnchor = sunriseX < PLOT_LEFT + 76 ? "start" : "middle";
    const sunsetAnchor = sunsetX > PLOT_RIGHT - 76 ? "end" : "middle";

    return (
        <div className={styles.chartBox}>
            <div className={styles.chartMeta}>
                <div className={styles.legend}>
                    <span className={styles.legendItem}>
                        <span
                            className={styles.swatchMeter}
                            aria-hidden="true"
                        />
                        Metered output (daylight)
                    </span>
                    <span className={styles.legendItem}>
                        <span
                            className={styles.swatchLeak}
                            aria-hidden="true"
                        />
                        Dark-hour energy leak
                    </span>
                    <span className={styles.legendItem}>
                        <span className={styles.swatchSun} aria-hidden="true" />
                        Solar elevation envelope
                    </span>
                    {evalState.shiftMinutes !== 0 && (
                        <span className={styles.legendItem}>
                            <span
                                className={styles.swatchRef}
                                aria-hidden="true"
                            />
                            Unshifted true meter (0 min)
                        </span>
                    )}
                    <span className={styles.legendItem}>
                        <span
                            className={styles.swatchNight}
                            aria-hidden="true"
                        />
                        Night (sun below horizon)
                    </span>
                </div>
                <p className={styles.sunWindow} data-testid="sun-window">
                    {`Sunrise ${evalState.sunriseClock} · Sunset ${evalState.sunsetClock} (${evalState.startOffsetLabel === evalState.endOffsetLabel ? evalState.startOffsetLabel : `${evalState.startOffsetLabel} → ${evalState.endOffsetLabel}`})`}
                </p>
            </div>

            <svg
                className={styles.chartSvg}
                viewBox={`0 0 ${SVG_W} ${SVG_H}`}
                role="img"
                aria-label={`Synthetic 10 MW AC solar meter profile for ${evalState.city.name} on ${evalState.date} (${evalState.durationHours} hours, ${evalState.quarterCount} quarters) shifted by ${formatShiftLabel(evalState.shiftMinutes)} against sunrise ${evalState.sunriseClock} and sunset ${evalState.sunsetClock}`}
            >
                <title>
                    {`Sunrise Test for ${evalState.city.name} on ${evalState.date} at ${formatShiftLabel(evalState.shiftMinutes)} shift`}
                </title>

                <rect
                    data-testid="night-band-morning"
                    x={PLOT_LEFT}
                    y={PLOT_TOP}
                    width={Math.max(0, sunriseX - PLOT_LEFT)}
                    height={PLOT_H}
                    className={styles.nightBand}
                />
                <rect
                    data-testid="night-band-evening"
                    x={sunsetX}
                    y={PLOT_TOP}
                    width={Math.max(0, PLOT_RIGHT - sunsetX)}
                    height={PLOT_H}
                    className={styles.nightBand}
                />

                {Y_TICKS.map((tick) => {
                    const y = mwToY(tick);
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
                                {`${tick} MW`}
                            </text>
                        </g>
                    );
                })}

                {dstX !== null && evalState.dstMarkerLabel && (
                    <g data-testid="dst-marker">
                        <line
                            x1={dstX}
                            y1={PLOT_TOP}
                            x2={dstX}
                            y2={PLOT_BOTTOM}
                            className={styles.dstLine}
                        />
                        <text
                            x={dstX + 5}
                            y={PLOT_TOP + 16}
                            textAnchor="start"
                            className={styles.dstText}
                        >
                            {evalState.dstMarkerLabel}
                        </text>
                    </g>
                )}

                <g data-testid="sunrise-line">
                    <line
                        x1={sunriseX}
                        y1={PLOT_TOP - 8}
                        x2={sunriseX}
                        y2={PLOT_BOTTOM}
                        className={styles.sunMarkerLine}
                    />
                    <text
                        x={sunriseAnchor === "start" ? PLOT_LEFT + 4 : sunriseX}
                        y={20}
                        textAnchor={sunriseAnchor}
                        className={styles.sunMarkerText}
                    >
                        {`Sunrise ${evalState.sunriseClock}`}
                    </text>
                </g>

                <g data-testid="sunset-line">
                    <line
                        x1={sunsetX}
                        y1={PLOT_TOP - 8}
                        x2={sunsetX}
                        y2={PLOT_BOTTOM}
                        className={styles.sunMarkerLine}
                    />
                    <text
                        x={sunsetAnchor === "end" ? PLOT_RIGHT - 4 : sunsetX}
                        y={20}
                        textAnchor={sunsetAnchor}
                        className={styles.sunMarkerText}
                    >
                        {`Sunset ${evalState.sunsetClock}`}
                    </text>
                </g>

                {evalState.daylightBarsPath && (
                    <path
                        data-testid="daylight-bars"
                        d={evalState.daylightBarsPath}
                        className={styles.barDaylight}
                    />
                )}

                {evalState.leakBarsPath && (
                    <path
                        data-testid="leak-bars"
                        data-leak="true"
                        d={evalState.leakBarsPath}
                        className={styles.barLeak}
                    />
                )}

                <path
                    data-testid="elevation-path"
                    d={evalState.elevationPath}
                    className={styles.elevationPath}
                />

                {evalState.shiftMinutes !== 0 && (
                    <path
                        data-testid="reference-path"
                        d={evalState.referencePath}
                        className={styles.referencePath}
                    />
                )}

                {evalState.ticks.map((tick, idx) => (
                    <text
                        key={tick.label}
                        x={fracToX(tick.frac)}
                        y={PLOT_BOTTOM + 24}
                        textAnchor={
                            idx === 0
                                ? "start"
                                : idx === evalState.ticks.length - 1
                                  ? "end"
                                  : "middle"
                        }
                        className={styles.axisText}
                    >
                        {tick.label}
                    </text>
                ))}
            </svg>
        </div>
    );
}

function MetricsStrip({ evalState }: { evalState: SunriseEvaluation }) {
    const leakEmphasis = evalState.darkQuarterCount > 0 ? "leak" : undefined;
    const nmaeEmphasis =
        evalState.verdict === "silent-shift"
            ? "warn"
            : evalState.darkQuarterCount > 0
              ? "leak"
              : undefined;

    return (
        <div className={styles.metrics}>
            <div className={styles.metric}>
                <span>Daily energy &amp; total error</span>
                <output
                    aria-label="Daily energy and total error"
                    data-testid="daily-energy"
                >
                    {`${formatMwh(evalState.dailyEnergyMwh, 1)} · ${formatPct(Math.abs(evalState.dailyErrorPct), 1)}`}
                </output>
                <small>
                    Daily MWh sum stays unchanged even when timestamps are off
                    by ±60 min
                </small>
            </div>

            <div className={styles.metric} data-emphasis={leakEmphasis}>
                <span>Dark-hour energy leak</span>
                <output
                    aria-label="Dark-hour energy leak"
                    data-testid="dark-leak"
                >
                    {`${formatMwh(evalState.darkEnergyMwh, 2)} (${evalState.darkQuarterCount}q)`}
                </output>
                <small>
                    {evalState.singleDayCheckPasses
                        ? "Single-day check passes (0 dark quarters ≥ 50 kW at quarter midpoint)"
                        : "Quarters ≥ 50 kW whose midpoint falls outside sunrise–sunset"}
                </small>
            </div>

            <div className={styles.metric} data-emphasis={nmaeEmphasis}>
                <span>Daylight nMAE (10 MW AC)</span>
                <output
                    aria-label="Daylight normalized mean absolute error"
                    data-testid="daylight-nmae"
                >
                    {formatPct(evalState.daylightNmaePct, 2)}
                </output>
                <small>
                    {`Baseline at 0 min: ${formatPct(evalState.baselineNmaePct, 2)} across ${evalState.daylightHourCount} daylight h`}
                </small>
            </div>

            <div className={styles.metric}>
                <span>True civil day length</span>
                <output
                    aria-label="True civil day length"
                    data-testid="day-length"
                >
                    {`${evalState.durationHours} h · ${evalState.quarterCount} quarters`}
                </output>
                <small>
                    {evalState.dstKind === "spring-forward"
                        ? `Spring-forward DST (${evalState.startOffsetLabel} → ${evalState.endOffsetLabel})`
                        : evalState.dstKind === "fall-back"
                          ? `Fall-back DST (${evalState.startOffsetLabel} → ${evalState.endOffsetLabel})`
                          : `Standard 24h day (${evalState.startOffsetLabel})`}
                </small>
            </div>
        </div>
    );
}

function scenarioExplanation(evalState: SunriseEvaluation): string {
    if (evalState.mode === "midday-counterexample") {
        if (evalState.shiftMinutes === 0) {
            return "Midday-only counterexample (Berlin, 21 June 2026, 10 MW AC): generation runs strictly 08:00–17:00 CEST (50.0 MWh). Shift the meter to +30 min or +60 min to watch daily energy stay at 50.0 MWh and dark-hour leaks stay at 0.00 MWh while daylight nMAE climbs from 5.00% to 10.11%.";
        }
        return `Midday-only counterexample at ${formatShiftLabel(evalState.shiftMinutes)}: every shifted quarter stays inside Berlin’s 04:43–21:33 daylight window, so daily energy matches 50.0 MWh (0.0% error) and dark-hour leak is 0.00 MWh—yet daylight nMAE jumps from 5.00% to ${formatPct(evalState.daylightNmaePct, 2)}.`;
    }
    if (evalState.shiftMinutes === 0) {
        return `Aligned clear-day profile for ${evalState.city.name} on ${evalState.date}: all metered generation sits inside ${evalState.sunriseClock}–${evalState.sunsetClock} (${evalState.durationHours} h, ${evalState.quarterCount} true UTC quarters) with 0.00 MWh dark-hour leakage.`;
    }
    const direction =
        evalState.shiftMinutes > 0
            ? "later (typical when interval-end timestamps are parsed as interval-start)"
            : "earlier (typical when UTC or winter-only timestamps are parsed as local summer time)";
    return `Shifting the clear-day meter ${formatShiftLabel(evalState.shiftMinutes)} moves generation ${direction}. Daily energy stays ${formatMwh(evalState.dailyEnergyMwh, 1)} (0.0% error), while ${formatMwh(evalState.darkEnergyMwh, 2)} spills into dark hours and daylight nMAE rises from ${formatPct(evalState.baselineNmaePct, 2)} to ${formatPct(evalState.daylightNmaePct, 2)}.`;
}

export function TimestampAlignmentStage() {
    const hydrated = useHydrated();
    const dateInputId = useId();
    const dateHintId = useId();
    const [cityId, setCityId] = useState<CityId>(DEFAULT_CITY);
    const [date, setDate] = useState<string>(DEFAULT_DATE);
    const [dateDraft, setDateDraft] = useState<string>(DEFAULT_DATE);
    const [mode, setMode] = useState<ProfileMode>("clear-day");
    const [shiftMinutes, setShiftMinutes] = useState<number>(DEFAULT_SHIFT_MIN);

    const evalState = evaluateSunriseTest(cityId, date, mode, shiftMinutes);
    const dateDraftInvalid = !isValidDateInRange(dateDraft);
    const share =
        (evalState.shiftMinutes - MIN_SHIFT_MIN) /
        (MAX_SHIFT_MIN - MIN_SHIFT_MIN);

    const selectCity = (nextCity: CityId) => {
        setCityId(nextCity);
        if (nextCity !== "berlin" && mode === "midday-counterexample") {
            setMode("clear-day");
        }
    };

    const selectPresetDate = (nextDate: string) => {
        setDate(nextDate);
        setDateDraft(nextDate);
        if (nextDate !== "2026-06-21" && mode === "midday-counterexample") {
            setMode("clear-day");
        }
    };

    const handleDateInput = (nextRaw: string) => {
        setDateDraft(nextRaw);
        if (!isValidDateInRange(nextRaw)) return;
        setDate(nextRaw);
        if (nextRaw !== "2026-06-21" && mode === "midday-counterexample") {
            setMode("clear-day");
        }
    };

    const selectMode = (nextMode: ProfileMode) => {
        setMode(nextMode);
        if (nextMode === "midday-counterexample") {
            setCityId("berlin");
            setDate("2026-06-21");
            setDateDraft("2026-06-21");
        }
    };

    return (
        <div className={styles.instrument} data-sunrise-instrument="">
            <section
                id="sunrise-test"
                className={styles.card}
                aria-labelledby="sunrise-heading"
            >
                <div className={styles.cardHead}>
                    <div>
                        <h2 id="sunrise-heading">
                            Interactive Sunrise Test Explorer
                        </h2>
                        <p>
                            Compare a synthetic 10 MW AC meter curve against
                            astronomical sunrise and sunset across true 23-hour,
                            24-hour, and 25-hour local days. Shift the meter
                            timestamps to see dark-hour leaks appear—and switch
                            to the midday-only counterexample to see when a
                            single-day check stays silent.
                        </p>
                    </div>
                    <p
                        className={styles.truthBadge}
                        data-testid="synthetic-disclaimer"
                    >
                        Synthetic 10 MW AC diagnostic · Browser-only solar
                        geometry (no file upload, zero network calls)
                    </p>
                </div>

                <div className={styles.controlsGrid}>
                    <div className={styles.controlGroup}>
                        <span className={styles.groupLabel}>Profile</span>
                        <div
                            className={styles.segmented}
                            role="group"
                            aria-label="Meter profile"
                        >
                            <button
                                type="button"
                                disabled={!hydrated}
                                aria-pressed={mode === "clear-day"}
                                onClick={() => selectMode("clear-day")}
                            >
                                Clear-day meter
                            </button>
                            <button
                                type="button"
                                disabled={!hydrated}
                                aria-pressed={mode === "midday-counterexample"}
                                onClick={() =>
                                    selectMode("midday-counterexample")
                                }
                            >
                                Midday-only counterexample
                            </button>
                        </div>
                    </div>

                    <div className={styles.controlGroup}>
                        <span className={styles.groupLabel}>Location</span>
                        <div
                            className={styles.segmented}
                            role="group"
                            aria-label="Location preset"
                        >
                            {CITY_PRESETS.map((preset) => (
                                <button
                                    key={preset.id}
                                    type="button"
                                    disabled={!hydrated}
                                    aria-pressed={
                                        evalState.city.id === preset.id
                                    }
                                    onClick={() => selectCity(preset.id)}
                                >
                                    {preset.shortLabel}
                                </button>
                            ))}
                        </div>
                    </div>

                    <div className={styles.controlGroup}>
                        <div className={styles.datePickerWrap}>
                            <label
                                htmlFor={dateInputId}
                                className={styles.groupLabel}
                            >
                                Date
                            </label>
                            <input
                                id={dateInputId}
                                name="sunrise-date"
                                type="date"
                                min={MIN_DATE}
                                max={MAX_DATE}
                                value={dateDraft}
                                disabled={!hydrated}
                                aria-invalid={dateDraftInvalid || undefined}
                                aria-describedby={
                                    dateDraftInvalid ? dateHintId : undefined
                                }
                                className={styles.dateInput}
                                onChange={(e) =>
                                    handleDateInput(e.target.value)
                                }
                            />
                        </div>
                        <div
                            className={styles.segmented}
                            role="group"
                            aria-label="Date preset"
                        >
                            {DATE_PRESETS.map((preset) => (
                                <button
                                    key={preset.date}
                                    type="button"
                                    disabled={!hydrated}
                                    aria-pressed={
                                        evalState.date === preset.date
                                    }
                                    onClick={() =>
                                        selectPresetDate(preset.date)
                                    }
                                >
                                    {preset.label}
                                </button>
                            ))}
                        </div>
                        {dateDraftInvalid && (
                            <p
                                id={dateHintId}
                                role="status"
                                className={styles.dateHint}
                                data-testid="date-range-note"
                            >
                                {`Enter a complete date between ${MIN_DATE} and ${MAX_DATE} (showing ${evalState.date}).`}
                            </p>
                        )}
                    </div>
                </div>

                <div
                    className={styles.statusBar}
                    data-verdict={evalState.verdict}
                >
                    <span
                        className={styles.verdictPill}
                        data-verdict={evalState.verdict}
                        data-testid="verdict-badge"
                    >
                        {verdictText(evalState)}
                    </span>
                    <output
                        className={styles.daySummary}
                        aria-label="Selected location, date, and civil day length"
                        data-testid="day-summary"
                    >
                        {dstSummaryText(evalState)}
                    </output>
                </div>

                <SunriseChart evalState={evalState} />

                <div className={styles.scrubberBox}>
                    <div className={styles.scrubberHeader}>
                        <span className={styles.scrubberTitle}>
                            Meter timestamp shift
                        </span>
                        <output
                            className={styles.scrubberReadout}
                            aria-label="Selected timestamp shift"
                            data-testid="shift-readout"
                        >
                            {formatShiftLabel(evalState.shiftMinutes)}
                        </output>
                    </div>

                    <div className={styles.scrubberRow}>
                        <button
                            type="button"
                            className={styles.stepper}
                            aria-label="Shift meter 15 minutes earlier"
                            disabled={
                                !hydrated ||
                                evalState.shiftMinutes <= MIN_SHIFT_MIN
                            }
                            onClick={() =>
                                setShiftMinutes((v) =>
                                    Math.max(MIN_SHIFT_MIN, v - SHIFT_STEP_MIN),
                                )
                            }
                        >
                            −
                        </button>

                        <div className={styles.trackWrap}>
                            <div
                                className={styles.trackRail}
                                aria-hidden="true"
                            >
                                <span className={styles.trackZeroTick} />
                            </div>
                            <DragRange
                                label="Meter timestamp shift in minutes"
                                name="meter-timestamp-shift"
                                min={MIN_SHIFT_MIN}
                                max={MAX_SHIFT_MIN}
                                step={SHIFT_STEP_MIN}
                                value={evalState.shiftMinutes}
                                valueText={formatShiftDescription(
                                    evalState.shiftMinutes,
                                )}
                                disabled={!hydrated}
                                onChange={setShiftMinutes}
                            />
                            <span
                                className={styles.trackThumb}
                                data-shifted={
                                    evalState.shiftMinutes !== 0
                                        ? "true"
                                        : "false"
                                }
                                style={{ "--share": share } as CSSProperties}
                                aria-hidden="true"
                            />
                        </div>

                        <button
                            type="button"
                            className={styles.stepper}
                            aria-label="Shift meter 15 minutes later"
                            disabled={
                                !hydrated ||
                                evalState.shiftMinutes >= MAX_SHIFT_MIN
                            }
                            onClick={() =>
                                setShiftMinutes((v) =>
                                    Math.min(MAX_SHIFT_MIN, v + SHIFT_STEP_MIN),
                                )
                            }
                        >
                            +
                        </button>
                    </div>

                    <div
                        className={styles.chipRow}
                        role="group"
                        aria-label="Quick shift presets"
                    >
                        {QUICK_SHIFTS.map((minutes) => (
                            <button
                                key={minutes}
                                type="button"
                                className={styles.chipButton}
                                disabled={!hydrated}
                                aria-pressed={
                                    evalState.shiftMinutes === minutes
                                }
                                onClick={() => setShiftMinutes(minutes)}
                            >
                                {formatShiftLabel(minutes)}
                            </button>
                        ))}
                    </div>
                </div>

                <MetricsStrip evalState={evalState} />

                <p className={styles.scenarioNote} data-testid="scenario-note">
                    {scenarioExplanation(evalState)}
                </p>
            </section>
        </div>
    );
}
