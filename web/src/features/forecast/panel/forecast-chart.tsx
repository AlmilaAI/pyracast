"use client";
import { useTranslations } from "next-intl";
import { scaleDecimal } from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";
import { ZeroPrice } from "../zero-price";
import type { DayHour, DayView } from "./day-view";
import { SeriesMark, type FigureNames } from "./figure-names";
import styles from "./forecast-hours.module.css";
import { chartScale } from "./model";

type Energy = number | null | undefined;
type Percent = (energy: Energy) => number;

const NARROW_STOP = 0.18;

/** The figure the bars are measured against, as a line across the hours that have it. */
function stepPath(values: readonly Energy[], percent: Percent): string {
    let path = "";
    let drawn = false;
    values.forEach((value, index) => {
        if (value != null) {
            const y = 100 - percent(value);
            path += `${drawn ? "L" : "M"}${index * 10} ${y}L${(index + 1) * 10} ${y}`;
        }
        drawn = value != null;
    });
    return path;
}

/** Below the line where there is one, so the block never hides what was filed. */
function stopHeight(line: readonly Energy[], percent: Percent) {
    const filed = line.filter((value) => value != null && value > 0);
    return filed.length
        ? Math.max(18, Math.min(92, Math.min(...filed.map(percent)) - 3))
        : 55;
}

function HourColumn({
    hour,
    names,
    against,
    line,
    stopped,
    outlined,
    time,
    percent,
}: {
    hour: DayHour;
    names: FigureNames;
    against: DayView["against"];
    line: number;
    stopped: boolean;
    outlined: boolean;
    time: (value: string) => string;
    percent: Percent;
}) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    const units = usePlantUnits();
    const { bar, other } = hour;
    const isOutput = bar.kind === "output";
    const filed = hour.against[line];
    const short =
        filed?.act &&
        !stopped &&
        filed.value != null &&
        bar.value != null &&
        filed.value > bar.value
            ? percent(filed.value) - percent(bar.value)
            : 0;
    const title = [
        `${time(hour.start)} · ${isOutput ? names.name("output") : names.primary} ${format.hourly(bar.value, units)}`,
        ...(bar.provisional ? [t("provisionalOutput")] : []),
        ...against.map(({ kind }, index) => {
            const { value, delta } = hour.against[index]!;
            return `${names.column(kind)} ${format.hourly(value, units)}, ${t("difference")} ${format.signedHourly(delta, units)}`;
        }),
        ...(names.other
            ? [`${names.other} ${format.hourly(other, units)}`]
            : []),
    ].join(" · ");
    return (
        <div
            title={`${title} ${units.energy}`}
            className={[
                "chart-column",
                styles.column,
                hour.closed && styles.closed,
                (bar.value == null || hour.gap) && `missing ${styles.missing}`,
            ]
                .filter(Boolean)
                .join(" ")}
        >
            {short > 0 && (
                <span
                    className={styles.short}
                    style={{
                        bottom: `${percent(bar.value)}%`,
                        height: `${short}%`,
                    }}
                    aria-hidden="true"
                />
            )}
            <div
                className={[
                    styles.bar,
                    isOutput
                        ? styles.output
                        : outlined && (bar.value ?? 0) > 0 && styles.outlined,
                ]
                    .filter(Boolean)
                    .join(" ")}
                style={{ height: `${percent(bar.value)}%` }}
            />
            {other != null && (
                <div
                    className={styles.other}
                    style={{ height: `${percent(other)}%` }}
                />
            )}
        </div>
    );
}

function ChartKey({ view, names }: { view: DayView; names: FigureNames }) {
    const t = useTranslations("Forecast");
    const { hours } = view;
    const produced =
        view.primary === "forecast"
            ? hours.filter(({ bar }) => bar.kind === "output")
            : [];
    const gap = hours.find((hour) => hour.gap)?.gap;
    return (
        <>
            {(produced.length > 0 || names.other) && (
                <div className={`${styles.key} chart-legend`}>
                    {produced.length > 0 && (
                        <span>
                            <SeriesMark mark="output" />
                            {produced.some(({ bar }) => bar.provisional)
                                ? `${names.name("output")} (${t("provisionalOutput")})`
                                : names.name("output")}
                        </span>
                    )}
                    <span>
                        <SeriesMark mark="forecast" />
                        {names.primary}
                    </span>
                    {names.other && (
                        <span>
                            <SeriesMark mark="other" />
                            {names.other}
                        </span>
                    )}
                </div>
            )}
            {gap && (
                <div className={styles.key}>
                    <span>
                        <i className={styles.gapMark} aria-hidden="true" />
                        {t(
                            gap === "trial"
                                ? "missingTrial"
                                : "missingForecast",
                        )}
                    </span>
                </div>
            )}
        </>
    );
}

/** The hours of the day as bars; quarters stay in the table. */
export function ForecastChart({
    view,
    names,
    time,
    timezone,
    aligned,
}: {
    view: DayView;
    names: FigureNames;
    time: (value: string) => string;
    timezone: string;
    /** Whether the columns stand above those of the table. */
    aligned: boolean;
}) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    const units = usePlantUnits();
    const { hours, against, stops, firstOpen } = view;
    const line = against.findIndex((figure) => figure.line);
    const lineValues = hours.map((hour) => hour.against[line]?.value);
    const { top, values, decimals } = chartScale(
        scaleDecimal(
            Math.max(
                0,
                ...hours.flatMap((hour, index) => [
                    hour.bar.value ?? 0,
                    hour.other ?? 0,
                    lineValues[index] ?? 0,
                ]),
            ),
            units.scale,
        ),
    );
    const percent: Percent = (energy) =>
        Math.min(100, (scaleDecimal(energy ?? 0, units.scale) / top) * 100);
    const path = line < 0 ? "" : stepPath(lineValues, percent);
    const columns = {
        gridTemplateColumns: aligned
            ? `136px repeat(${hours.length}, minmax(0, 1fr)) 92px`
            : `38px repeat(${hours.length}, minmax(0, 1fr))`,
    };
    return (
        <div className={styles.chart}>
            <ChartKey view={view} names={names} />
            {firstOpen != null && (
                <div className={styles.openRow} style={columns}>
                    <div
                        className={styles.open}
                        style={{
                            gridColumn: `${2 + firstOpen} / ${2 + hours.length}`,
                        }}
                    >
                        {t("kgupEditable")}
                    </div>
                </div>
            )}
            <div className={styles.plotRow} style={columns}>
                <div
                    className={`${styles.scale} chart-values`}
                    aria-hidden="true"
                >
                    {values.toReversed().map((value) => (
                        <span key={value}>
                            {format.summary(value, {
                                scale: 1,
                                summary_decimals: decimals,
                            })}
                        </span>
                    ))}
                    <div>0</div>
                </div>
                <div
                    className={[
                        "chart",
                        styles.plot,
                        view.calculatedAfterwards && "outlined",
                        !aligned && styles.narrow,
                    ]
                        .filter(Boolean)
                        .join(" ")}
                    style={{
                        gridColumn: `2 / ${2 + hours.length}`,
                        gridTemplateColumns: `repeat(${hours.length}, minmax(0, 1fr))`,
                        backgroundSize: `100% ${100 / Math.max(1, values.length)}%`,
                    }}
                    role="img"
                    aria-label={t("hourly_production", { unit: units.energy })}
                >
                    {hours.map((hour, index) => (
                        <HourColumn
                            key={hour.start}
                            hour={hour}
                            names={names}
                            against={against}
                            line={line}
                            stopped={stops.some(
                                ({ from, to }) => index >= from && index < to,
                            )}
                            outlined={view.calculatedAfterwards}
                            time={time}
                            percent={percent}
                        />
                    ))}
                    {stops.map(({ from, to, zeroPrice }) => (
                        <div
                            key={`${from}-${to}`}
                            className={`${styles.stop} ${!aligned && (to - from) / hours.length < NARROW_STOP ? styles.slim : ""}`}
                            style={{
                                left: `calc(${(from / hours.length) * 100}% + 2px)`,
                                width: `calc(${((to - from) / hours.length) * 100}% - 4px)`,
                                height: `${stopHeight(lineValues.slice(from, to), percent)}%`,
                            }}
                        >
                            <span>
                                {zeroPrice ? <ZeroPrice /> : t("outageShort")}
                            </span>
                        </div>
                    ))}
                    {path && (
                        <svg
                            className={styles.line}
                            viewBox={`0 0 ${hours.length * 10} 100`}
                            preserveAspectRatio="none"
                            aria-hidden="true"
                        >
                            <path d={path} />
                            <path d={path} data-line={against[line]!.line} />
                        </svg>
                    )}
                </div>
            </div>
            {!aligned && (
                <div
                    className={styles.hours}
                    style={columns}
                    aria-hidden="true"
                >
                    <span />
                    {hours.map(({ start }) => (
                        <span key={start}>
                            {format.clock(start, timezone).slice(0, 2)}
                        </span>
                    ))}
                </div>
            )}
        </div>
    );
}
