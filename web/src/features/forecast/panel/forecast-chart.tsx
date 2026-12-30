"use client";
import { useTranslations } from "next-intl";
import { scaleDecimal } from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";
import styles from "./forecast-day-view.module.css";
import type {
    ComparisonSeries,
    HourlyRow,
    StopOverlay,
    UnifiedDayModel,
} from "./hourly-model";
import { chartScale } from "./model";

function buildStepPath(
    rows: readonly HourlyRow[],
    seriesIndex: number,
    scaleFactor: number,
    top: number,
): string {
    let d = "";
    let penDown = false;
    rows.forEach((row, index) => {
        const raw = row.comparisons[seriesIndex]?.valueMwh;
        if (raw == null || !Number.isFinite(raw)) {
            penDown = false;
            return;
        }
        const scaled = scaleDecimal(raw, scaleFactor as 1 | 1000);
        const y = (1 - scaled / top) * 100;
        const x1 = index * 10;
        const x2 = (index + 1) * 10;
        d += `${penDown ? "L" : "M"}${x1} ${y}L${x2} ${y}`;
        penDown = true;
    });
    return d;
}

function isCoveredByStop(index: number, stops: readonly StopOverlay[]) {
    return stops.some(
        (stop) => index >= stop.startIndex && index < stop.endIndex,
    );
}

function StopOverlayBlocks({
    stops,
    rows,
    lineSeriesIndex,
    scaleFactor,
    top,
    totalCount,
    narrow,
}: {
    stops: readonly StopOverlay[];
    rows: readonly HourlyRow[];
    lineSeriesIndex: number;
    scaleFactor: 1 | 1000;
    top: number;
    totalCount: number;
    narrow: boolean;
}) {
    if (!stops.length || totalCount === 0) return null;
    return (
        <>
            {stops.map((stop) => {
                const span = stop.endIndex - stop.startIndex;
                const slim = narrow && span / totalCount < 0.18;
                let heightPct = 55;
                if (lineSeriesIndex >= 0) {
                    const lineVals = rows
                        .slice(stop.startIndex, stop.endIndex)
                        .map(
                            (row) =>
                                row.comparisons[lineSeriesIndex]?.valueMwh ??
                                null,
                        )
                        .filter((v): v is number => v != null && v > 0);
                    if (lineVals.length) {
                        const minScaled = scaleDecimal(
                            Math.min(...lineVals),
                            scaleFactor,
                        );
                        heightPct = Math.max(
                            18,
                            Math.min(92, (minScaled / top) * 100 - 3),
                        );
                    }
                }
                return (
                    <div
                        key={`${stop.startIndex}-${stop.endIndex}`}
                        className={`${styles.stopBlock} ${slim ? styles.stopBlockSlim : ""}`}
                        style={{
                            left: `calc(${stop.startIndex} * 100% / ${totalCount} + 2px)`,
                            width: `calc(${span} * 100% / ${totalCount} - 4px)`,
                            height: `${heightPct}%`,
                        }}
                    >
                        <span>{stop.label}</span>
                    </div>
                );
            })}
        </>
    );
}

type QuarterBar = {
    key: string;
    start: string;
    barMwh: number | null;
    otherMwh: number | null;
    barKind: "forecast" | "output";
    closed: boolean;
};

function QuarterBarColumns({
    bars,
    primaryLabel,
    otherName,
    unit,
    outlined,
    time,
    heightPct,
    formatEnergy,
}: {
    bars: readonly QuarterBar[];
    primaryLabel: string;
    otherName: string | null;
    unit: string;
    outlined: boolean;
    time: (value: string) => string;
    heightPct: (energy: number | null | undefined) => string;
    formatEnergy: (value: number | null | undefined) => string;
}) {
    return (
        <>
            {bars.map((bar) => (
                <div
                    key={bar.key}
                    title={
                        otherName
                            ? `${time(bar.start)} · ${primaryLabel}: ${formatEnergy(bar.barMwh)} ${unit} · ${otherName}: ${formatEnergy(bar.otherMwh)} ${unit}`
                            : `${time(bar.start)} · ${primaryLabel}: ${formatEnergy(bar.barMwh)} ${unit}`
                    }
                    className={[
                        "chart-column",
                        styles.col,
                        bar.closed && styles.colClosed,
                        bar.barMwh == null && "missing",
                        bar.barMwh == null && styles.colMissing,
                    ]
                        .filter(Boolean)
                        .join(" ")}
                >
                    <div
                        className={[
                            styles.bar,
                            bar.barKind === "output" && styles.barOutput,
                            outlined &&
                                bar.barKind !== "output" &&
                                (bar.barMwh ?? 0) > 0 &&
                                styles.barOutlined,
                        ]
                            .filter(Boolean)
                            .join(" ")}
                        style={{ height: heightPct(bar.barMwh) }}
                    />
                    {otherName && bar.otherMwh != null && (
                        <div
                            className={styles.barOther}
                            style={{ height: heightPct(bar.otherMwh) }}
                        />
                    )}
                </div>
            ))}
        </>
    );
}

function HourlyBarColumns({
    model,
    otherName,
    lineDataIndex,
    unit,
    outlined,
    time,
    heightPct,
    format,
    units,
    t,
}: {
    model: UnifiedDayModel;
    otherName: string | null;
    lineDataIndex: number;
    unit: string;
    outlined: boolean;
    time: (value: string) => string;
    heightPct: (energy: number | null | undefined) => string;
    format: ReturnType<typeof useFormat>;
    units: ReturnType<typeof usePlantUnits>;
    t: ReturnType<typeof useTranslations<"Forecast">>;
}) {
    const { rows, activeComparisons, stops } = model;
    return (
        <>
            {rows.map((row, index) => {
                const compCell =
                    lineDataIndex >= 0
                        ? row.comparisons[lineDataIndex]
                        : undefined;
                const planVal = compCell?.valueMwh ?? null;
                const barVal = row.barMwh;
                const showMiss =
                    Boolean(compCell?.actionable) &&
                    planVal != null &&
                    barVal != null &&
                    planVal > barVal &&
                    !isCoveredByStop(index, stops);

                const parts = [
                    `${time(row.start)} · ${row.barKind === "output" ? t("output") : model.primaryLabel} ${format.hourly(barVal, units)}`,
                ];
                if (row.barProvisional) {
                    parts.push(t("provisionalOutput"));
                }
                for (const comp of activeComparisons) {
                    const idx = model.comparisons.findIndex(
                        (c) => c.id === comp.id,
                    );
                    const cell = row.comparisons[idx];
                    if (cell) {
                        parts.push(
                            `${comp.columnLabel} ${format.hourly(cell.valueMwh, units)}, ${t("difference")} ${format.signedHourly(cell.deltaMwh, units)}`,
                        );
                    }
                }
                if (otherName) {
                    parts.push(
                        `${otherName} ${format.hourly(row.otherMwh, units)}`,
                    );
                }

                return (
                    <div
                        key={row.key}
                        title={`${parts.join(" · ")} ${unit}`}
                        className={[
                            "chart-column",
                            styles.col,
                            row.closed && styles.colClosed,
                            barVal == null && "missing",
                            barVal == null && styles.colMissing,
                        ]
                            .filter(Boolean)
                            .join(" ")}
                    >
                        {showMiss && (
                            <span
                                className={styles.missFill}
                                style={{
                                    bottom: heightPct(barVal),
                                    height: heightPct(planVal - barVal),
                                }}
                                aria-hidden="true"
                            />
                        )}
                        <div
                            className={[
                                styles.bar,
                                row.barKind === "output" && styles.barOutput,
                                outlined &&
                                    row.barKind !== "output" &&
                                    (barVal ?? 0) > 0 &&
                                    styles.barOutlined,
                            ]
                                .filter(Boolean)
                                .join(" ")}
                            style={{ height: heightPct(barVal) }}
                        />
                        {otherName && row.otherMwh != null && (
                            <div
                                className={styles.barOther}
                                style={{
                                    height: heightPct(row.otherMwh),
                                }}
                            />
                        )}
                    </div>
                );
            })}
        </>
    );
}

function ChartLegend({
    model,
    otherName,
}: {
    model: UnifiedDayModel;
    otherName: string | null;
}) {
    const t = useTranslations("Forecast");
    if (!otherName && !model.hasTodayOutputBars) return null;
    return (
        <div className={`${styles.chartLegend} chart-legend`}>
            {model.hasTodayOutputBars && (
                <span className={styles.chartLegendItem}>
                    <i
                        className={`${styles.swatch} ${styles.swatchOutput}`}
                        aria-hidden="true"
                    />
                    {model.hasProvisionalOutput
                        ? `${t("output")} (${t("provisionalOutput")})`
                        : t("output")}
                </span>
            )}
            <span className={styles.chartLegendItem}>
                <i
                    className={`${styles.swatch} ${styles.swatchForecast}`}
                    aria-hidden="true"
                />
                {model.primaryLabel}
            </span>
            {otherName && (
                <span className={styles.chartLegendItem}>
                    <i
                        className={`${styles.swatch} ${styles.swatchOther}`}
                        aria-hidden="true"
                    />
                    {otherName}
                </span>
            )}
        </div>
    );
}

function chartLayoutData(
    model: UnifiedDayModel,
    scale: 1 | 1000,
): {
    lineComp: ComparisonSeries | null;
    lineDataIndex: number;
    quarterBars: QuarterBar[];
    useQuarterBars: boolean;
    top: number;
    values: number[];
    decimals: number;
} {
    const { rows, activeComparisons } = model;
    const lineCompIndex = activeComparisons.findIndex(
        (item) => item.lineStyle !== "none",
    );
    const lineComp: ComparisonSeries | null =
        lineCompIndex >= 0 ? (activeComparisons[lineCompIndex] ?? null) : null;
    const lineDataIndex = lineComp
        ? model.comparisons.findIndex((item) => item.id === lineComp.id)
        : -1;
    const shown = (energy: number | null | undefined) =>
        scaleDecimal(energy ?? 0, scale);
    const quarterBars: QuarterBar[] = model.isQuarter
        ? rows.flatMap((row) =>
              (row.quarters ?? []).map((q) => ({
                  key: `${q.start}|${q.end}`,
                  start: q.start,
                  barMwh: q.energy_mwh ?? null,
                  otherMwh: q.other_energy_mwh ?? null,
                  barKind: row.barKind,
                  closed: row.closed,
              })),
          )
        : [];
    const useQuarterBars = model.isQuarter && quarterBars.length > 0;
    const peak = Math.max(
        0,
        ...(useQuarterBars
            ? quarterBars.flatMap((q) => [shown(q.barMwh), shown(q.otherMwh)])
            : rows.flatMap((row) => [
                  shown(row.barMwh),
                  shown(row.otherMwh),
                  ...(lineDataIndex >= 0
                      ? [shown(row.comparisons[lineDataIndex]?.valueMwh)]
                      : []),
              ])),
    );
    const { top, values, decimals } = chartScale(peak);
    return {
        lineComp,
        lineDataIndex,
        quarterBars,
        useQuarterBars,
        top,
        values,
        decimals,
    };
}

export function ForecastChart({
    model,
    otherName,
    time,
    timezone,
    wideAligned = false,
}: {
    model: UnifiedDayModel;
    otherName: string | null;
    time: (value: string) => string;
    timezone: string;
    wideAligned?: boolean;
}) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    const units = usePlantUnits();
    const unit = units.energy;
    const { rows, stops, firstOpenIndex, mode } = model;
    if (!rows.length) return null;

    const outlined = mode === "retrospective";
    const {
        lineComp,
        lineDataIndex,
        quarterBars,
        useQuarterBars,
        top,
        values,
        decimals,
    } = chartLayoutData(model, units.scale);
    const heightPct = (energy: number | null | undefined) =>
        `${Math.max(0, Math.min(100, (scaleDecimal(energy ?? 0, units.scale) / top) * 100))}%`;
    const stepPath =
        !useQuarterBars && lineComp && lineDataIndex >= 0
            ? buildStepPath(rows, lineDataIndex, units.scale, top)
            : "";
    const title = t(
        useQuarterBars ? "quarter_production" : "hourly_production",
        { unit },
    );
    const count = useQuarterBars ? quarterBars.length : rows.length;
    const gridTemplate = wideAligned
        ? `136px repeat(${count}, minmax(0, 1fr)) 92px`
        : `38px repeat(${count}, minmax(0, 1fr))`;
    const hourGridTemplate = wideAligned
        ? `136px repeat(${rows.length}, minmax(0, 1fr)) 92px`
        : `38px repeat(${rows.length}, minmax(0, 1fr))`;

    return (
        <div className={styles.chartSection}>
            <ChartLegend model={model} otherName={otherName} />

            {firstOpenIndex != null && (
                <div
                    className={styles.openBracketRow}
                    style={{ gridTemplateColumns: hourGridTemplate }}
                >
                    <div />
                    {firstOpenIndex > 0 && (
                        <div
                            style={{ gridColumn: `2 / span ${firstOpenIndex}` }}
                        />
                    )}
                    <div
                        className={styles.openBracket}
                        style={{
                            gridColumn: `${2 + firstOpenIndex} / ${2 + rows.length}`,
                        }}
                    >
                        {t("kgupEditable")}
                    </div>
                    {wideAligned && <div />}
                </div>
            )}

            <div
                className={styles.plotRow}
                style={{ gridTemplateColumns: gridTemplate }}
            >
                <div
                    className={`${styles.yAxis} chart-values`}
                    aria-hidden="true"
                >
                    {values.toReversed().map((val) => (
                        <span key={val}>
                            {format.summary(val, {
                                scale: 1,
                                summary_decimals: decimals,
                            })}
                        </span>
                    ))}
                    <div className={styles.yAxisSpacer}>0</div>
                </div>

                <div
                    className={[
                        "chart",
                        outlined && "outlined",
                        useQuarterBars && "quarter",
                        styles.plot,
                        !wideAligned && styles.plotNarrow,
                    ]
                        .filter(Boolean)
                        .join(" ")}
                    style={{
                        gridColumn: `2 / ${2 + count}`,
                        gridTemplateColumns: `repeat(${count}, minmax(0, 1fr))`,
                        backgroundSize: `100% ${100 / Math.max(1, values.length)}%`,
                    }}
                    role="img"
                    aria-label={title}
                >
                    {useQuarterBars ? (
                        <QuarterBarColumns
                            bars={quarterBars}
                            primaryLabel={model.primaryLabel}
                            otherName={otherName}
                            unit={unit}
                            outlined={outlined}
                            time={time}
                            heightPct={heightPct}
                            formatEnergy={(v) => format.hourly(v, units)}
                        />
                    ) : (
                        <HourlyBarColumns
                            model={model}
                            otherName={otherName}
                            lineDataIndex={lineDataIndex}
                            unit={unit}
                            outlined={outlined}
                            time={time}
                            heightPct={heightPct}
                            format={format}
                            units={units}
                            t={t}
                        />
                    )}

                    <StopOverlayBlocks
                        stops={stops}
                        rows={rows}
                        lineSeriesIndex={lineDataIndex}
                        scaleFactor={units.scale}
                        top={top}
                        totalCount={rows.length}
                        narrow={!wideAligned}
                    />

                    {stepPath && (
                        <svg
                            className={styles.stepSvg}
                            viewBox={`0 0 ${count * 10} 100`}
                            preserveAspectRatio="none"
                            aria-hidden="true"
                        >
                            <path
                                d={stepPath}
                                fill="none"
                                stroke="var(--white)"
                                strokeWidth="5"
                                vectorEffect="non-scaling-stroke"
                            />
                            <path
                                d={stepPath}
                                fill="none"
                                stroke="var(--forest)"
                                strokeWidth="2"
                                strokeDasharray={
                                    lineComp?.lineStyle === "dashed"
                                        ? "5 3"
                                        : undefined
                                }
                                vectorEffect="non-scaling-stroke"
                            />
                        </svg>
                    )}
                </div>

                {wideAligned && <div />}
            </div>

            {!wideAligned && (
                <div
                    className={styles.narrowAxis}
                    style={{ gridTemplateColumns: hourGridTemplate }}
                    aria-hidden="true"
                >
                    <div />
                    {rows.map((row) => {
                        const hh = format
                            .clock(row.start, timezone)
                            .slice(0, 2);
                        return (
                            <div
                                key={row.key}
                                className={`${styles.narrowTick} ${row.closed ? styles.narrowTickClosed : ""}`}
                            >
                                {hh}
                            </div>
                        );
                    })}
                </div>
            )}
        </div>
    );
}
