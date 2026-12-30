"use client";
import { useTranslations } from "next-intl";
import { Fragment, useId, useState } from "react";
import { MISSING } from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";
import { ScrollRegion } from "@/ui/scroll-region";
import type { HourChanges } from "./forecast-changes";
import { forecastGapId } from "./day-forecast";
import { HourToggle } from "./hour-toggle";
import { PastDayHours, type PastDayComparison } from "./past-day-comparison";
import { ForecastChart } from "./panel/forecast-chart";
import type { QuarterHourGroup } from "./panel/model";

export type ForecastInterval = {
    start: string;
    end: string;
    mean_power_mw?: number | null;
    energy_mwh?: number | null;
    quality_flags?: string[];
    other_mean_power_mw?: number | null;
    other_energy_mwh?: number | null;
};

function TimeSpan({
    start,
    end,
    formatTime,
}: {
    start: string;
    end: string;
    formatTime: (value: string) => string;
}) {
    return (
        <>
            <time dateTime={start}>{formatTime(start)}</time>
            <span className="interval-end">
                –<time dateTime={end}>{formatTime(end)}</time>
            </span>
        </>
    );
}

function IntervalValue({
    value,
    power,
    showPower,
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
            <span className="interval-value">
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

function IntervalCells({
    row,
    hasOther,
    changes,
    quarter = false,
    gap,
}: {
    row: ForecastInterval;
    hasOther: boolean;
    changes: HourChanges;
    quarter?: boolean;
    gap?: "trial" | "forecast" | undefined;
}) {
    const format = useFormat();
    const units = usePlantUnits();
    const item = changes.differences.get(Date.parse(row.start));
    const target = {
        id: forecastGapId(row.start),
        tabIndex: -1,
    };
    const showPower = "mean_power_mw" in row;
    return (
        <>
            {changes.column && (
                <td className="reference-value">
                    {!quarter && <IntervalValue value={item?.previous} />}
                </td>
            )}
            <td {...(gap === "forecast" ? target : {})}>
                <IntervalValue
                    showPower={showPower}
                    value={row.energy_mwh}
                    power={row.mean_power_mw}
                />
            </td>
            {changes.column && (
                <td>{!quarter && format.signedHourly(item?.delta, units)}</td>
            )}
            {hasOther && (
                <td {...(gap === "trial" ? target : {})}>
                    <IntervalValue
                        showPower={showPower}
                        value={row.other_energy_mwh}
                        power={row.other_mean_power_mw}
                    />
                </td>
            )}
        </>
    );
}

type TableProps = {
    tableRef: (table: HTMLTableElement | null) => void;
    rows: ForecastInterval[];
    missingHours: ReadonlySet<number>;
    trial: boolean;
    changes: HourChanges;
    hourGroups?: QuarterHourGroup[];
    resetKey: string;
    otherName: string | null;
    label: string;
    formatTime: (value: string) => string;
};

export function ForecastIntervals({
    pastDay,
    outlined,
    timezone,
    ...table
}: TableProps & {
    pastDay: PastDayComparison;
    outlined: boolean;
    timezone: string;
}) {
    return (
        <>
            <ForecastChart
                missing={table.missingHours}
                trial={table.trial}
                rows={table.rows}
                outlined={outlined}
                quarter={!!table.hourGroups}
                otherName={table.otherName}
                time={table.formatTime}
                timezone={timezone}
            />
            <PastDayHours state={pastDay}>
                <ForecastTable {...table} />
            </PastDayHours>
        </>
    );
}

function ForecastTable({
    tableRef,
    missingHours,
    trial,
    rows,
    changes,
    hourGroups,
    resetKey,
    otherName,
    label,
    formatTime,
}: TableProps) {
    const t = useTranslations("ForecastIntervals");
    const units = usePlantUnits();
    const tableId = useId();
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

    const missing =
        Array.from(changes.differences.values()).some(
            (item) => item.delta == null,
        ) ||
        rows.some(
            (row) =>
                row.energy_mwh == null ||
                (otherName && row.other_energy_mwh == null),
        ) ||
        Boolean(
            hourGroups?.some(
                (group) =>
                    group.energy_mwh == null ||
                    (otherName && group.other_energy_mwh == null),
            ),
        );
    return (
        <div className="interval-section">
            <h3>{label}</h3>
            <ScrollRegion label={label}>
                <table
                    ref={tableRef}
                    className={`forecast-interval-table${otherName ? " has-scenario" : ""}${changes.column ? " has-changes" : ""}`}
                >
                    <caption className="sr-only">{label}</caption>
                    <thead>
                        <tr>
                            <th scope="col">{t("time_interval")}</th>
                            {changes.column && (
                                <th scope="col" className="reference-value">
                                    {t(changes.column)}{" "}
                                    <span className="interval-unit">
                                        ({units.energy})
                                    </span>
                                </th>
                            )}
                            <th scope="col">
                                {t(changes.column ? "current" : "forecast")}{" "}
                                <span className="interval-unit">
                                    ({units.energy})
                                </span>
                            </th>
                            {changes.column && (
                                <th scope="col">
                                    {t("difference")}{" "}
                                    <span className="interval-unit">
                                        ({units.energy})
                                    </span>
                                </th>
                            )}
                            {otherName && (
                                <th scope="col">
                                    {otherName}{" "}
                                    <span className="interval-unit">
                                        ({units.energy})
                                    </span>
                                </th>
                            )}
                        </tr>
                    </thead>
                    <tbody>
                        {(hourGroups ?? rows).map((row, index) => {
                            const group = hourGroups?.[index];
                            const open = !!group && openHours.has(group.key);
                            const rowIds =
                                group?.rows.map(
                                    (_, i) => `${tableId}-h${index}-q${i}`,
                                ) ?? [];
                            const start = Date.parse(row.start);
                            const closed = start <= changes.closedThrough;
                            const changed =
                                changes.differences.get(start)?.changed;
                            const span = (
                                <TimeSpan
                                    start={row.start}
                                    end={row.end}
                                    formatTime={formatTime}
                                />
                            );
                            return (
                                <Fragment key={row.start}>
                                    <tr
                                        className={
                                            group
                                                ? "forecast-hour-row"
                                                : undefined
                                        }
                                        data-changed={changed || undefined}
                                        data-closed={closed || undefined}
                                    >
                                        {group ? (
                                            <th scope="row">
                                                <HourToggle
                                                    open={open}
                                                    rowIds={rowIds}
                                                    onToggle={() =>
                                                        toggleHour(group.key)
                                                    }
                                                >
                                                    {span}
                                                </HourToggle>
                                            </th>
                                        ) : (
                                            <td>{span}</td>
                                        )}
                                        <IntervalCells
                                            row={row}
                                            gap={
                                                missingHours?.has(start)
                                                    ? trial
                                                        ? "trial"
                                                        : "forecast"
                                                    : undefined
                                            }
                                            changes={changes}
                                            hasOther={Boolean(otherName)}
                                        />
                                    </tr>
                                    {open &&
                                        group.rows.map((part, i) => (
                                            <tr
                                                key={part.start}
                                                id={rowIds[i]}
                                                className="forecast-quarter-row"
                                                data-closed={
                                                    closed || undefined
                                                }
                                            >
                                                <th scope="row">
                                                    <TimeSpan
                                                        start={part.start}
                                                        end={part.end}
                                                        formatTime={formatTime}
                                                    />
                                                </th>
                                                <IntervalCells
                                                    row={part}
                                                    changes={changes}
                                                    hasOther={Boolean(
                                                        otherName,
                                                    )}
                                                    quarter
                                                />
                                            </tr>
                                        ))}
                                </Fragment>
                            );
                        })}
                    </tbody>
                </table>
            </ScrollRegion>
            {missing && (
                <p className="fine">{t("_data_unavailable_not_zero")}</p>
            )}
        </div>
    );
}
