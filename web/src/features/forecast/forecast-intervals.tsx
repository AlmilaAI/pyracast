"use client";
import { useTranslations } from "next-intl";
import { Fragment, useEffect, useId, useRef, useState } from "react";
import { MISSING } from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";
import { HourToggle } from "./hour-toggle";
import styles from "./panel/forecast-day-view.module.css";
import type {
    ComparisonSeries,
    HourlyComparisonCell,
    UnifiedDayModel,
} from "./panel/hourly-model";

export type ForecastInterval = {
    start: string;
    end: string;
    mean_power_mw?: number | null;
    energy_mwh?: number | null;
    quality_flags?: string[];
    other_mean_power_mw?: number | null;
    other_energy_mwh?: number | null;
};

function swatchClass(lineStyle: ComparisonSeries["lineStyle"]) {
    if (lineStyle === "solid") return `${styles.swatch} ${styles.swatchSolid}`;
    if (lineStyle === "dashed")
        return `${styles.swatch} ${styles.swatchDashed}`;
    return styles.swatchNone;
}

function DeltaContent({
    cell,
    closed,
}: {
    cell: HourlyComparisonCell | undefined;
    closed: boolean;
}) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    const units = usePlantUnits();
    const text =
        cell?.deltaMwh == null
            ? MISSING
            : format.signedHourly(cell.deltaMwh, units);
    if (cell?.actionable) {
        return (
            <span
                className={styles.actionPill}
                aria-label={`${text} (${t("actionableHint")})`}
            >
                {text}
            </span>
        );
    }
    return (
        <span
            className={
                cell?.significant
                    ? styles.cellSignificant
                    : closed
                      ? styles.cellClosed
                      : styles.cellSmall
            }
        >
            {text}
        </span>
    );
}

function EnergyValue({
    value,
    power,
    showPower = false,
}: {
    value: number | null | undefined;
    power?: number | null;
    showPower?: boolean;
}) {
    const t = useTranslations("ForecastIntervals");
    const format = useFormat();
    const units = usePlantUnits();
    return (
        <>
            <span
                className="interval-value"
                aria-hidden={value == null ? "true" : undefined}
            >
                {value == null ? MISSING : format.hourly(value, units)}
            </span>
            {value == null && (
                <span className="sr-only">{t("data_unavailable")}</span>
            )}
            {showPower && (
                <span className="sr-only">
                    {power == null
                        ? t("_average_power_unavailable")
                        : t("average_power", {
                              power: format.summary(power, units),
                              unit: units.power,
                          })}
                </span>
            )}
        </>
    );
}

function TotalValue({ value }: { value: number | null | undefined }) {
    const t = useTranslations("ForecastIntervals");
    const format = useFormat();
    const units = usePlantUnits();
    return (
        <>
            <span aria-hidden={value == null ? "true" : undefined}>
                {value == null ? MISSING : format.hourly(value, units)}
            </span>
            {value == null && (
                <span className="sr-only">{t("data_unavailable")}</span>
            )}
        </>
    );
}

export function WideAlignedTable({
    model,
    otherName,
    formatTime,
    focusedStart,
    label,
}: {
    model: UnifiedDayModel;
    otherName?: string | null;
    formatTime: (value: string) => string;
    focusedStart?: string | null;
    label: string;
}) {
    const t = useTranslations("ForecastIntervals");
    const format = useFormat();
    const units = usePlantUnits();
    const focusRef = useRef<HTMLTableCellElement | null>(null);
    const { rows, activeComparisons } = model;

    useEffect(() => {
        if (focusedStart && focusRef.current) {
            focusRef.current.scrollIntoView({
                block: "center",
                behavior: "smooth",
            });
            focusRef.current.focus();
        }
    }, [focusedStart]);

    if (!rows.length) return null;
    const hasMissing = rows.some(
        (row) =>
            row.primaryMwh == null ||
            (otherName && row.otherMwh == null) ||
            activeComparisons.some((comp) => {
                const idx = model.comparisons.findIndex(
                    (c) => c.id === comp.id,
                );
                const cell = row.comparisons[idx];
                return cell?.valueMwh == null || cell?.deltaMwh == null;
            }),
    );

    return (
        <div className="interval-section">
            <table className={`forecast-interval-table ${styles.wideTable}`}>
                <caption className="sr-only">{label}</caption>
                <colgroup>
                    <col style={{ width: "136px" }} />
                    {rows.map((row) => (
                        <col key={row.key} />
                    ))}
                    <col style={{ width: "92px" }} />
                </colgroup>
                <thead>
                    <tr>
                        <th scope="col">{units.energy}</th>
                        {rows.map((row) => (
                            <th
                                key={row.key}
                                scope="col"
                                tabIndex={
                                    focusedStart === row.start ? -1 : undefined
                                }
                                ref={
                                    focusedStart === row.start
                                        ? focusRef
                                        : undefined
                                }
                                className={[
                                    row.closed && styles.cellClosed,
                                    focusedStart === row.start &&
                                        styles.cellFocused,
                                ]
                                    .filter(Boolean)
                                    .join(" ")}
                            >
                                <time dateTime={row.start}>
                                    {formatTime(row.start)}
                                </time>
                            </th>
                        ))}
                        <th scope="col" className={styles.totalCol}>
                            {t("total")}
                        </th>
                    </tr>
                </thead>
                <tbody>
                    <tr>
                        <th scope="row">
                            <span className={styles.rowLabel}>
                                {activeComparisons.length > 0 && (
                                    <i
                                        className={`${styles.swatch} ${model.primaryKind === "output" ? styles.swatchOutput : styles.swatchForecast}`}
                                        aria-hidden="true"
                                    />
                                )}
                                {model.primaryLabel}
                            </span>
                        </th>
                        {rows.map((row) => (
                            <td
                                key={row.key}
                                className={[
                                    row.closed && styles.cellClosed,
                                    focusedStart === row.start &&
                                        styles.cellFocused,
                                ]
                                    .filter(Boolean)
                                    .join(" ")}
                            >
                                <EnergyValue
                                    value={row.primaryMwh}
                                    power={row.primaryMeanPowerMw}
                                    showPower={
                                        row.primaryMeanPowerMw !== undefined
                                    }
                                />
                            </td>
                        ))}
                        <td className={styles.totalCol}>
                            <TotalValue value={model.primaryTotalMwh} />
                        </td>
                    </tr>

                    {activeComparisons.map((comp) => {
                        const idx = model.comparisons.findIndex(
                            (c) => c.id === comp.id,
                        );
                        return (
                            <Fragment key={comp.id}>
                                <tr>
                                    <th scope="row">
                                        <span className={styles.rowLabel}>
                                            <i
                                                className={swatchClass(
                                                    comp.lineStyle,
                                                )}
                                                aria-hidden="true"
                                            />
                                            {comp.columnLabel}
                                        </span>
                                    </th>
                                    {rows.map((row) => (
                                        <td
                                            key={row.key}
                                            className={[
                                                row.closed && styles.cellClosed,
                                                focusedStart === row.start &&
                                                    styles.cellFocused,
                                            ]
                                                .filter(Boolean)
                                                .join(" ")}
                                        >
                                            <EnergyValue
                                                value={
                                                    row.comparisons[idx]
                                                        ?.valueMwh
                                                }
                                            />
                                        </td>
                                    ))}
                                    <td className={styles.totalCol}>
                                        <TotalValue value={comp.totalMwh} />
                                    </td>
                                </tr>
                                <tr className={styles.diffRow}>
                                    <th scope="row">
                                        <span className={styles.diffLabel}>
                                            {t("difference")}
                                        </span>
                                    </th>
                                    {rows.map((row) => {
                                        const cell = row.comparisons[idx];
                                        return (
                                            <td
                                                key={row.key}
                                                data-actionable={
                                                    cell?.actionable ||
                                                    undefined
                                                }
                                                className={
                                                    focusedStart === row.start
                                                        ? styles.cellFocused
                                                        : undefined
                                                }
                                            >
                                                <DeltaContent
                                                    cell={cell}
                                                    closed={row.closed}
                                                />
                                            </td>
                                        );
                                    })}
                                    <td className={styles.totalCol}>
                                        {comp.totalDeltaMwh == null
                                            ? MISSING
                                            : format.signedHourly(
                                                  comp.totalDeltaMwh,
                                                  units,
                                              )}
                                    </td>
                                </tr>
                            </Fragment>
                        );
                    })}

                    {otherName && (
                        <tr>
                            <th scope="row">
                                <span className={styles.rowLabel}>
                                    <i
                                        className={`${styles.swatch} ${styles.swatchOther}`}
                                        aria-hidden="true"
                                    />
                                    {otherName}
                                </span>
                            </th>
                            {rows.map((row) => (
                                <td
                                    key={row.key}
                                    className={
                                        row.closed
                                            ? styles.cellClosed
                                            : undefined
                                    }
                                >
                                    <EnergyValue
                                        value={row.otherMwh}
                                        power={row.otherMeanPowerMw}
                                        showPower={
                                            row.otherMeanPowerMw !== undefined
                                        }
                                    />
                                </td>
                            ))}
                            <td className={styles.totalCol}>
                                <TotalValue value={model.otherTotalMwh} />
                            </td>
                        </tr>
                    )}
                </tbody>
            </table>
            {hasMissing && (
                <p className="fine">{t("_data_unavailable_not_zero")}</p>
            )}
        </div>
    );
}

export function ForecastIntervals({
    model,
    resetKey,
    otherName,
    label,
    formatTime,
    focusedStart,
}: {
    model: UnifiedDayModel;
    resetKey?: string;
    otherName?: string | null;
    label: string;
    formatTime: (value: string) => string;
    focusedStart?: string | null;
}) {
    const t = useTranslations("ForecastIntervals");
    const pf = useTranslations("ForecastPerformance");
    const format = useFormat();
    const units = usePlantUnits();
    const tableId = useId();
    const focusRowRef = useRef<HTMLTableRowElement | null>(null);
    const [openState, setOpenState] = useState<{
        resetKey: string | undefined;
        keys: Set<string>;
    }>(() => ({ resetKey, keys: new Set() }));
    const openHours =
        openState.resetKey === resetKey ? openState.keys : new Set<string>();
    const toggleHour = (key: string) =>
        setOpenState((current) => {
            const next = new Set(
                current.resetKey === resetKey ? current.keys : [],
            );
            if (next.has(key)) next.delete(key);
            else next.add(key);
            return { resetKey, keys: next };
        });

    useEffect(() => {
        if (focusedStart && focusRowRef.current) {
            focusRowRef.current.scrollIntoView({
                block: "center",
                behavior: "smooth",
            });
            focusRowRef.current.focus();
        }
    }, [focusedStart]);

    const { rows, activeComparisons } = model;
    if (!rows.length) return null;

    const totalCols = 2 + activeComparisons.length * 2 + (otherName ? 1 : 0);
    const colWidths =
        totalCols >= 6
            ? ["14%", "16%", "16%", "18%", "18%", "18%"]
            : totalCols === 5
              ? ["16%", "21%", "21%", "21%", "21%"]
              : totalCols === 4
                ? ["18%", "29%", "27%", "26%"]
                : totalCols === 3
                  ? ["22%", "39%", "39%"]
                  : ["28%", "72%"];

    const hasMissing = rows.some(
        (row) =>
            row.primaryMwh == null ||
            (otherName && row.otherMwh == null) ||
            activeComparisons.some((comp) => {
                const idx = model.comparisons.findIndex(
                    (c) => c.id === comp.id,
                );
                const cell = row.comparisons[idx];
                return cell?.valueMwh == null || cell?.deltaMwh == null;
            }),
    );

    return (
        <div className={`${styles.verticalWrap} interval-section`}>
            <table
                className={`forecast-interval-table ${styles.verticalTable} ${totalCols >= 5 ? styles.fiveCols : ""}`}
            >
                <caption className="sr-only">{label}</caption>
                <colgroup>
                    {colWidths.slice(0, totalCols).map((width, i) => (
                        <col key={i} style={{ width }} />
                    ))}
                </colgroup>
                <thead>
                    <tr>
                        <th scope="col">{units.energy}</th>
                        <th scope="col">{model.primaryLabel}</th>
                        {activeComparisons.map((comp) => (
                            <Fragment key={comp.id}>
                                <th scope="col">{comp.columnLabel}</th>
                                <th scope="col">{t("difference")}</th>
                            </Fragment>
                        ))}
                        {otherName && <th scope="col">{otherName}</th>}
                    </tr>
                </thead>
                <tbody>
                    {rows.map((row, index) => {
                        const expandable = Boolean(
                            row.quarters?.length || row.pastQuarters?.length,
                        );
                        const open = expandable && openHours.has(row.key);
                        const quarterCount =
                            row.quarters?.length ??
                            row.pastQuarters?.length ??
                            0;
                        const rowIds = Array.from(
                            { length: quarterCount },
                            (_, i) => `${tableId}-h${index}-q${i}`,
                        );
                        const isFocused = focusedStart === row.start;
                        const anyActionable = activeComparisons.some((comp) => {
                            const idx = model.comparisons.findIndex(
                                (c) => c.id === comp.id,
                            );
                            return row.comparisons[idx]?.actionable;
                        });
                        const timeNode = (
                            <>
                                <time dateTime={row.start}>
                                    {expandable
                                        ? `${formatTime(row.start)}–${formatTime(row.end)}`
                                        : formatTime(row.start)}
                                </time>
                                {(row.outage || row.curtailed) && (
                                    <span className={styles.rowMarks}>
                                        {row.outage && (
                                            <span>{pf("outage")}</span>
                                        )}
                                        {row.curtailed && (
                                            <span>{pf("curtailed")}</span>
                                        )}
                                    </span>
                                )}
                            </>
                        );
                        return (
                            <Fragment key={row.key}>
                                <tr
                                    ref={isFocused ? focusRowRef : undefined}
                                    tabIndex={isFocused ? -1 : undefined}
                                    className={
                                        expandable
                                            ? "forecast-hour-row"
                                            : undefined
                                    }
                                    data-closed={row.closed || undefined}
                                    data-first-open={row.firstOpen || undefined}
                                    data-actionable={anyActionable || undefined}
                                    data-focused={isFocused || undefined}
                                >
                                    <th scope="row">
                                        {expandable ? (
                                            <HourToggle
                                                open={open}
                                                rowIds={rowIds}
                                                onToggle={() =>
                                                    toggleHour(row.key)
                                                }
                                            >
                                                {timeNode}
                                            </HourToggle>
                                        ) : (
                                            timeNode
                                        )}
                                    </th>
                                    <td>
                                        <EnergyValue
                                            value={row.primaryMwh}
                                            power={row.primaryMeanPowerMw}
                                            showPower={
                                                row.primaryMeanPowerMw !==
                                                undefined
                                            }
                                        />
                                    </td>
                                    {activeComparisons.map((comp) => {
                                        const idx = model.comparisons.findIndex(
                                            (c) => c.id === comp.id,
                                        );
                                        const cell = row.comparisons[idx];
                                        return (
                                            <Fragment key={comp.id}>
                                                <td>
                                                    <EnergyValue
                                                        value={cell?.valueMwh}
                                                    />
                                                </td>
                                                <td
                                                    data-actionable={
                                                        cell?.actionable ||
                                                        undefined
                                                    }
                                                >
                                                    <DeltaContent
                                                        cell={cell}
                                                        closed={row.closed}
                                                    />
                                                </td>
                                            </Fragment>
                                        );
                                    })}
                                    {otherName && (
                                        <td>
                                            <EnergyValue
                                                value={row.otherMwh}
                                                power={row.otherMeanPowerMw}
                                                showPower={
                                                    row.otherMeanPowerMw !==
                                                    undefined
                                                }
                                            />
                                        </td>
                                    )}
                                </tr>

                                {open &&
                                    row.quarters?.map((part, i) => (
                                        <tr
                                            key={part.start}
                                            id={rowIds[i]}
                                            className="forecast-quarter-row"
                                            data-closed={
                                                row.closed || undefined
                                            }
                                        >
                                            <th scope="row">
                                                <time dateTime={part.start}>
                                                    {formatTime(part.start)}–
                                                    {formatTime(part.end)}
                                                </time>
                                            </th>
                                            <td>
                                                <EnergyValue
                                                    value={part.energy_mwh}
                                                    power={part.mean_power_mw}
                                                    showPower={
                                                        "mean_power_mw" in part
                                                    }
                                                />
                                            </td>
                                            {activeComparisons.map((comp) => (
                                                <Fragment key={comp.id}>
                                                    <td />
                                                    <td />
                                                </Fragment>
                                            ))}
                                            {otherName && (
                                                <td>
                                                    <EnergyValue
                                                        value={
                                                            part.other_energy_mwh
                                                        }
                                                        power={
                                                            part.other_mean_power_mw
                                                        }
                                                        showPower={
                                                            "mean_power_mw" in
                                                            part
                                                        }
                                                    />
                                                </td>
                                            )}
                                        </tr>
                                    ))}

                                {open &&
                                    row.pastQuarters?.map((part, i) => (
                                        <tr
                                            key={part.start}
                                            id={rowIds[i]}
                                            className="forecast-quarter-row"
                                            data-closed
                                        >
                                            <th scope="row">
                                                <time dateTime={part.start}>
                                                    {formatTime(part.start)}–
                                                    {formatTime(part.end)}
                                                </time>
                                            </th>
                                            <td>
                                                <EnergyValue
                                                    value={
                                                        part.actual_energy_mwh
                                                    }
                                                />
                                            </td>
                                            {activeComparisons.map((comp) => (
                                                <Fragment key={comp.id}>
                                                    <td>
                                                        {comp.kind ===
                                                            "forecast" && (
                                                            <EnergyValue
                                                                value={
                                                                    part.forecast_energy_mwh
                                                                }
                                                            />
                                                        )}
                                                    </td>
                                                    <td />
                                                </Fragment>
                                            ))}
                                        </tr>
                                    ))}
                            </Fragment>
                        );
                    })}
                </tbody>
                <tfoot>
                    <tr>
                        <th scope="row">{t("total")}</th>
                        <td>
                            <TotalValue value={model.primaryTotalMwh} />
                        </td>
                        {activeComparisons.map((comp) => (
                            <Fragment key={comp.id}>
                                <td>
                                    <TotalValue value={comp.totalMwh} />
                                </td>
                                <td>
                                    {comp.totalDeltaMwh == null
                                        ? MISSING
                                        : format.signedHourly(
                                              comp.totalDeltaMwh,
                                              units,
                                          )}
                                </td>
                            </Fragment>
                        ))}
                        {otherName && (
                            <td>
                                <TotalValue value={model.otherTotalMwh} />
                            </td>
                        )}
                    </tr>
                </tfoot>
            </table>
            {hasMissing && (
                <p className="fine">{t("_data_unavailable_not_zero")}</p>
            )}
        </div>
    );
}
