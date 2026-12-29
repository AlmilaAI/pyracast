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
    CONTRACT_REGIMES,
    DEFAULT_PRICE_EUR,
    DEFAULT_QUARTER_TENTHS,
    EEG_AWARD_EUR,
    EEG_MARKET_VALUE_EUR,
    EEG_PREMIUM_EUR,
    FIXED_PPA_EUR,
    PRICE_MAX_EUR,
    PRICE_MIN_EUR,
    PRICE_STEP_EUR,
    QUARTER_MAX_TENTHS,
    QUARTER_MIN_TENTHS,
    SDAC_FLOOR_EUR,
    STAGE_6A_PRESETS,
    evaluateStage6a,
    evaluateStage6b,
    formatEurCents,
    formatMw,
    formatMwh,
    formatPrice,
    rebalanceTenths,
    type ContractRegime,
    type DispatchAction,
    type QuarterIndex,
    type QuarterTenths,
} from "./model";
import styles from "./page.module.css";

type HorizonView = "quarters" | "hourly";

const PRICE_PRESETS = [40, 0, -45, -120] as const;

const SWIPE_THRESHOLD_PX = 8;
const HORIZONTAL_RATIO = 1.25;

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
    step = 1,
    value,
    valueText,
    disabled,
    onChange,
}: {
    label: string;
    name: string;
    min: number;
    max: number;
    step?: number;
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
            step={step}
            value={value}
            disabled={disabled}
            onPointerDown={(event: PointerEvent<HTMLInputElement>) => {
                if (!event.isPrimary) {
                    touch.current = null;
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
                        } else if (dy >= SWIPE_THRESHOLD_PX) {
                            state.mode = "vertical";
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

export function Eu15Stage() {
    const hydrated = useHydrated();
    const [view, setView] = useState<HorizonView>("quarters");
    const [tenths, setTenths] = useState<QuarterTenths>(DEFAULT_QUARTER_TENTHS);
    const [regime, setRegime] = useState<ContractRegime>("merchant");
    const [priceEur, setPriceEur] = useState<number>(DEFAULT_PRICE_EUR);
    const [action, setAction] = useState<DispatchAction>("inject");

    const stage6a = evaluateStage6a(tenths);
    const stage6b = evaluateStage6b(
        regime,
        priceEur,
        action,
        stage6a.hourlySumTenths,
    );

    const activePreset =
        STAGE_6A_PRESETS.find((preset) =>
            preset.tenths.every((value, idx) => value === tenths[idx]),
        )?.id ?? null;

    const priceSpan = PRICE_MAX_EUR - PRICE_MIN_EUR;
    const zeroPct = ((0 - PRICE_MIN_EUR) / priceSpan) * 100;
    const thumbPct = ((priceEur - PRICE_MIN_EUR) / priceSpan) * 100;
    const fillLeft = Math.min(zeroPct, thumbPct);
    const fillWidth = Math.abs(thumbPct - zeroPct);
    const isNegative = priceEur < 0;

    const updateQuarter = (index: QuarterIndex, nextTenths: number) => {
        setTenths((current) => rebalanceTenths(current, index, nextTenths));
    };

    // Plot area reserves 38% above the €0 line and 62% below it, with 4% breathing room.
    const barHeightPct = (eur: number) => {
        if (eur >= 0) return Math.min(34, (eur / PRICE_MAX_EUR) * 34);
        return Math.min(58, (Math.abs(eur) / Math.abs(PRICE_MIN_EUR)) * 58);
    };

    return (
        <div className={styles.instrument} data-eu15-instrument="">
            <section
                id="four-quarters"
                className={styles.card}
                aria-labelledby="stage-6a-heading"
            >
                <div className={styles.cardHead}>
                    <div>
                        <h2 id="stage-6a-heading">
                            1 hour hides 4 quarter-hours
                        </h2>
                        <p>
                            Hourly volume stays locked at 6.0 MWh (MWh = MW ×
                            0.25). Adjust any quarter-hour to see how a zero
                            hourly error still creates quarter-hour deviations
                            against a flat hourly schedule.
                        </p>
                    </div>
                    <div
                        className={styles.segmented}
                        role="group"
                        aria-label="Settlement view"
                    >
                        <button
                            type="button"
                            disabled={!hydrated}
                            aria-pressed={view === "hourly"}
                            onClick={() => setView("hourly")}
                        >
                            Hourly average (6.0 MWh)
                        </button>
                        <button
                            type="button"
                            disabled={!hydrated}
                            aria-pressed={view === "quarters"}
                            onClick={() => setView("quarters")}
                        >
                            Four 15-min quarters
                        </button>
                    </div>
                </div>

                <div className={styles.metrics}>
                    <div className={styles.metric}>
                        <span>Hourly sum (locked)</span>
                        <output
                            aria-label="Hourly sum"
                            data-testid="hourly-sum"
                        >
                            {formatMwh(stage6a.hourlySumTenths)}
                        </output>
                    </div>
                    <div className={styles.metric}>
                        <span>Hourly forecast error</span>
                        <output
                            aria-label="Hourly forecast error"
                            data-testid="hourly-error"
                        >
                            {formatMwh(stage6a.hourlyErrorTenths)}
                        </output>
                    </div>
                    <div
                        className={styles.metric}
                        data-emphasis={
                            stage6a.sumAbsQuarterErrorTenths > 0
                                ? "error"
                                : "positive"
                        }
                    >
                        <span>Sum of 15-min absolute errors</span>
                        <output
                            aria-label="Sum of 15-minute absolute errors"
                            data-testid="quarter-abs-error"
                        >
                            {formatMwh(stage6a.sumAbsQuarterErrorTenths)}
                        </output>
                    </div>
                </div>

                <div className={styles.chartBox}>
                    <div className={styles.quarterStage}>
                        <div className={styles.averageLine} aria-hidden="true">
                            <span className={styles.averageTag}>
                                Hourly average · 1.5 MWh / qtr (6.0 MW)
                            </span>
                        </div>
                        {view === "hourly" ? (
                            <div
                                className={styles.hourlyBlock}
                                data-testid="hourly-block"
                            >
                                <span>
                                    6.0 MWh over the hour (6.0 MW average) —
                                    hourly error 0.0 MWh
                                </span>
                            </div>
                        ) : (
                            stage6a.quarters.map((quarter) => {
                                const share =
                                    quarter.tenths / QUARTER_MAX_TENTHS;
                                const side =
                                    quarter.signedErrorTenths < 0
                                        ? "under"
                                        : quarter.signedErrorTenths > 0
                                          ? "over"
                                          : "even";
                                return (
                                    <div
                                        key={quarter.label}
                                        className={styles.quarterCol}
                                    >
                                        <div
                                            className={styles.quarterBar}
                                            data-side={side}
                                            style={
                                                {
                                                    "--share": share,
                                                } as CSSProperties
                                            }
                                            aria-hidden="true"
                                        />
                                    </div>
                                );
                            })
                        )}
                    </div>

                    {view === "quarters" && (
                        <div className={styles.quarterReadouts}>
                            {stage6a.quarters.map((quarter) => {
                                const share =
                                    quarter.tenths / QUARTER_MAX_TENTHS;
                                const side =
                                    quarter.signedErrorTenths < 0
                                        ? "under"
                                        : quarter.signedErrorTenths > 0
                                          ? "over"
                                          : "even";
                                return (
                                    <div
                                        key={quarter.label}
                                        className={styles.quarterCard}
                                        data-testid={`quarter-${quarter.index}`}
                                    >
                                        <span className={styles.quarterTime}>
                                            {quarter.label}
                                        </span>
                                        <span
                                            className={styles.quarterMwh}
                                            data-testid={`quarter-${quarter.index}-mwh`}
                                        >
                                            {formatMwh(quarter.tenths)}
                                        </span>
                                        <span className={styles.quarterMw}>
                                            {formatMw(quarter.powerTenthsMw)}
                                        </span>
                                        <span
                                            className={styles.quarterDiff}
                                            data-side={side}
                                        >
                                            {formatMwh(
                                                quarter.signedErrorTenths,
                                                true,
                                            )}
                                        </span>
                                        <div
                                            className={styles.quarterSliderWrap}
                                        >
                                            <div
                                                className={styles.quarterTrack}
                                                aria-hidden="true"
                                            >
                                                <div
                                                    className={
                                                        styles.quarterTrackFill
                                                    }
                                                    style={
                                                        {
                                                            "--share": share,
                                                        } as CSSProperties
                                                    }
                                                />
                                            </div>
                                            <ScrubRange
                                                label={`Quarter ${quarter.label} energy in MWh`}
                                                name={`quarter-${quarter.index}`}
                                                min={QUARTER_MIN_TENTHS}
                                                max={QUARTER_MAX_TENTHS}
                                                step={1}
                                                value={quarter.tenths}
                                                valueText={`${formatMwh(quarter.tenths)} (${formatMw(quarter.powerTenthsMw)})`}
                                                disabled={!hydrated}
                                                onChange={(next) =>
                                                    updateQuarter(
                                                        quarter.index,
                                                        next,
                                                    )
                                                }
                                            />
                                            <span
                                                className={styles.quarterThumb}
                                                style={
                                                    {
                                                        "--share": share,
                                                    } as CSSProperties
                                                }
                                                aria-hidden="true"
                                            />
                                        </div>
                                        <div className={styles.stepperRow}>
                                            <button
                                                type="button"
                                                className={styles.stepper}
                                                aria-label={`Decrease quarter ${quarter.label} by 0.1 MWh`}
                                                disabled={
                                                    !hydrated ||
                                                    quarter.tenths <=
                                                        QUARTER_MIN_TENTHS
                                                }
                                                onClick={() =>
                                                    updateQuarter(
                                                        quarter.index,
                                                        quarter.tenths - 1,
                                                    )
                                                }
                                            >
                                                −
                                            </button>
                                            <button
                                                type="button"
                                                className={styles.stepper}
                                                aria-label={`Increase quarter ${quarter.label} by 0.1 MWh`}
                                                disabled={
                                                    !hydrated ||
                                                    quarter.tenths >=
                                                        QUARTER_MAX_TENTHS
                                                }
                                                onClick={() =>
                                                    updateQuarter(
                                                        quarter.index,
                                                        quarter.tenths + 1,
                                                    )
                                                }
                                            >
                                                +
                                            </button>
                                        </div>
                                    </div>
                                );
                            })}
                        </div>
                    )}
                </div>

                <div
                    className={styles.presetRow}
                    role="group"
                    aria-label="Quarter-hour profile presets"
                >
                    <span className={styles.presetLabel}>Profile:</span>
                    {STAGE_6A_PRESETS.map((preset) => (
                        <button
                            key={preset.id}
                            type="button"
                            disabled={!hydrated}
                            aria-pressed={activePreset === preset.id}
                            onClick={() => {
                                setView("quarters");
                                setTenths(preset.tenths);
                            }}
                        >
                            {preset.label}
                        </button>
                    ))}
                </div>

                <div className={styles.methodBox}>
                    <strong>How Pyracast builds 15-minute forecasts</strong>
                    Pyracast computes weather-to-power hourly and shapes each
                    issued hour into four 15-minute quarters using clear-sky
                    solar geometry, capping each quarter at the plant’s
                    in-service limit so the four quarters sum exactly to the
                    hour. Clear morning and evening ramps follow solar geometry;
                    intra-hour broken-sky cloud spikes remain residual imbalance
                    risk.
                </div>
            </section>

            <section
                id="negative-price-breakeven"
                className={styles.card}
                aria-labelledby="stage-6b-heading"
            >
                <div className={styles.cardHead}>
                    <div>
                        <h2 id="stage-6b-heading">
                            Contract-aware negative-price breakeven
                        </h2>
                        <p>
                            Whether curtailment saves money depends on your
                            contract, support rules, and whether you already
                            sold the volume day-ahead. Negative prices are never
                            clamped to zero.
                        </p>
                    </div>
                </div>

                <div
                    className={styles.regimeGrid}
                    role="group"
                    aria-label="Contract regime"
                >
                    {CONTRACT_REGIMES.map((item) => (
                        <button
                            key={item.id}
                            type="button"
                            className={styles.regimeBtn}
                            disabled={!hydrated}
                            aria-pressed={regime === item.id}
                            onClick={() => setRegime(item.id)}
                        >
                            <strong>{item.label}</strong>
                            <small>{item.shortRule}</small>
                        </button>
                    ))}
                </div>

                <div className={styles.priceControl}>
                    <div className={styles.priceTop}>
                        <span>
                            {regime === "fixed-ppa"
                                ? "Intraday buyback price"
                                : "Day-ahead / spot clearing price"}
                        </span>
                        <span
                            className={styles.priceBadge}
                            data-negative={isNegative}
                            data-testid="active-price"
                        >
                            {formatPrice(stage6b.priceEurPerMwh)}
                        </span>
                    </div>

                    <div className={styles.priceTrackBox}>
                        <div className={styles.priceRail} aria-hidden="true">
                            <span
                                className={styles.priceFill}
                                data-negative={isNegative}
                                style={
                                    {
                                        "--fill-left": `${fillLeft}%`,
                                        "--fill-width": `${fillWidth}%`,
                                    } as CSSProperties
                                }
                            />
                            <span
                                className={styles.priceZeroMark}
                                data-testid="price-zero-mark"
                                style={
                                    {
                                        "--zero-pct": `${zeroPct}%`,
                                    } as CSSProperties
                                }
                            />
                        </div>
                        <ScrubRange
                            label={
                                regime === "fixed-ppa"
                                    ? "Intraday buyback price in EUR per MWh"
                                    : "Spot clearing price in EUR per MWh"
                            }
                            name="price-eur-mwh"
                            min={PRICE_MIN_EUR}
                            max={PRICE_MAX_EUR}
                            step={PRICE_STEP_EUR}
                            value={priceEur}
                            valueText={formatPrice(stage6b.priceEurPerMwh)}
                            disabled={!hydrated}
                            onChange={setPriceEur}
                        />
                        <span
                            className={styles.priceThumb}
                            style={
                                {
                                    "--thumb-pct": `${thumbPct}%`,
                                } as CSSProperties
                            }
                            aria-hidden="true"
                        />
                    </div>

                    <div className={styles.priceAxisLabels} aria-hidden="true">
                        <span>−€150</span>
                        <span
                            className={styles.priceAxisZero}
                            data-testid="price-zero-label"
                            style={
                                {
                                    "--zero-pct": `${zeroPct}%`,
                                } as CSSProperties
                            }
                        >
                            €0
                        </span>
                        <span data-testid="price-max-label">
                            +€60
                            <span className={styles.priceAxisUnit}>/MWh</span>
                        </span>
                    </div>

                    <div
                        className={styles.presetRow}
                        role="group"
                        aria-label="Sample price points"
                    >
                        <span className={styles.presetLabel}>Jump to:</span>
                        {PRICE_PRESETS.map((sample) => (
                            <button
                                key={sample}
                                type="button"
                                disabled={!hydrated}
                                aria-pressed={priceEur === sample}
                                onClick={() => setPriceEur(sample)}
                            >
                                {sample < 0
                                    ? `−€${Math.abs(sample)}`
                                    : sample > 0
                                      ? `+€${sample}`
                                      : "€0"}
                            </button>
                        ))}
                    </div>
                </div>

                <div
                    className={styles.zeroAxisChart}
                    aria-label={`Four quarter-hours at ${formatPrice(stage6b.priceEurPerMwh)}`}
                >
                    <div className={styles.zeroAxisPlot}>
                        <div
                            className={styles.zeroAxisLine}
                            aria-hidden="true"
                        />
                        <span
                            className={styles.zeroAxisLabel}
                            data-testid="zero-axis-label"
                            aria-hidden="true"
                        >
                            €0/MWh
                        </span>
                        {stage6a.quarters.map((quarter) => (
                            <div
                                key={quarter.label}
                                className={styles.priceSlot}
                            >
                                <span
                                    data-testid={`price-bar-${quarter.index}`}
                                    className={
                                        isNegative
                                            ? styles.priceBarNeg
                                            : styles.priceBarPos
                                    }
                                    style={
                                        {
                                            "--bar-h": `${barHeightPct(priceEur)}%`,
                                        } as CSSProperties
                                    }
                                    aria-hidden="true"
                                />
                            </div>
                        ))}
                    </div>
                    <div className={styles.priceChartLabels}>
                        {stage6a.quarters.map((quarter) => (
                            <span
                                key={quarter.label}
                                className={styles.priceSlotTag}
                                data-testid={`price-tag-${quarter.index}`}
                            >
                                {quarter.label} · {formatMwh(quarter.tenths)}
                            </span>
                        ))}
                    </div>
                </div>

                <div className={styles.decisionRow}>
                    <div
                        className={styles.segmented}
                        role="group"
                        aria-label="Dispatch choice"
                    >
                        <button
                            type="button"
                            disabled={!hydrated}
                            aria-pressed={action === "inject"}
                            onClick={() => setAction("inject")}
                        >
                            Inject 6.0 MWh
                        </button>
                        <button
                            type="button"
                            disabled={!hydrated}
                            aria-pressed={action === "curtail"}
                            onClick={() => setAction("curtail")}
                        >
                            {regime === "fixed-ppa"
                                ? "Curtail + buy back"
                                : "Curtail pre-gate"}
                        </button>
                    </div>
                    <span className={styles.presetLabel}>
                        {stage6b.thresholdLabel}:{" "}
                        <strong data-testid="breakeven-price">
                            {formatPrice(stage6b.thresholdEurPerMwh)}
                        </strong>
                    </span>
                </div>

                <div className={styles.metrics}>
                    <div
                        className={styles.metric}
                        data-emphasis={
                            stage6b.injectCents < 0 ? "negative" : "positive"
                        }
                    >
                        <span>Inject 6.0 MWh net</span>
                        <output
                            aria-label="Inject net revenue"
                            data-testid="inject-revenue"
                        >
                            {formatEurCents(stage6b.injectCents, true)}
                        </output>
                    </div>
                    <div
                        className={styles.metric}
                        data-emphasis={
                            stage6b.curtailCents < 0 ? "negative" : "positive"
                        }
                    >
                        <span>
                            {regime === "fixed-ppa"
                                ? "Curtail + buyback net"
                                : "Curtail pre-gate net"}
                        </span>
                        <output
                            aria-label="Curtail net revenue"
                            data-testid="curtail-revenue"
                        >
                            {formatEurCents(stage6b.curtailCents, true)}
                        </output>
                    </div>
                    <div
                        className={styles.metric}
                        data-emphasis={
                            stage6b.activeCents < 0 ? "negative" : "positive"
                        }
                    >
                        <span>
                            Selected (
                            {action === "inject" ? "Inject" : "Curtail"})
                        </span>
                        <output
                            aria-label="Selected dispatch revenue"
                            data-testid="selected-revenue"
                        >
                            {formatEurCents(stage6b.activeCents, true)}
                        </output>
                    </div>
                    <div
                        className={styles.metric}
                        data-emphasis={
                            stage6b.curtailAdvantageCents > 0
                                ? "negative"
                                : "positive"
                        }
                    >
                        <span>Curtail vs inject delta</span>
                        <output
                            aria-label="Curtailment advantage"
                            data-testid="curtail-delta"
                        >
                            {formatEurCents(
                                stage6b.curtailAdvantageCents,
                                true,
                            )}
                        </output>
                    </div>
                </div>

                <p
                    className={styles.breakevenNote}
                    data-positive={!isNegative}
                    data-testid="breakeven-note"
                >
                    {stage6b.breakevenNote}
                </p>

                {regime === "fixed-ppa" && (
                    <p className={styles.boundaryNote}>
                        Assumes a fixed-volume D-1 sale at €{FIXED_PPA_EUR}/MWh
                        with full intraday buyback before gate closure.
                        Deliberately curtailing without buying back violates
                        standard balancing-group rules (which reserve balancing
                        energy for unforeseen deviations) and exposes you to
                        realized imbalance settlement risk.
                    </p>
                )}

                {regime === "eeg" && (
                    <p className={styles.boundaryNote}>
                        Illustrative €{EEG_AWARD_EUR}/MWh reference value (
                        <em>anzulegender Wert</em>) and €{EEG_MARKET_VALUE_EUR}
                        /MWh solar market value (+€{EEG_PREMIUM_EUR}/MWh market
                        premium under EEG Anlage 1, using monthly or annual
                        market values by commissioning cohort). Under EEG 2023 §
                        51 Abs. 1 (effective 25 February 2025), support drops to
                        €0 from the first negative quarter-hour; § 51a Abs. 2
                        converts zero-remunerated solar quarter-hours at 0.5×
                        (rounded up) into full-load quarter-hour quotas ending
                        at the close of the final quota month, while § 51 Abs. 2
                        and § 100(46)–(47) govern small-system exemptions,
                        tender-date transitions, and voluntary opt-in.
                    </p>
                )}

                <p className={styles.floorNote}>
                    Axis shows +€60 to −€150/MWh so typical negative-price hours
                    remain legible. Under the All NEMO Committee HMMCP rule, the
                    SDAC harmonised minimum clearing price stepped down from
                    −€500/MWh to{" "}
                    <strong>−€{Math.abs(SDAC_FLOOR_EUR)}/MWh</strong> on trading
                    day 28 May 2026 (delivery day 29 May 2026).
                </p>
            </section>
        </div>
    );
}
