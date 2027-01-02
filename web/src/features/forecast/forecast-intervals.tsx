"use client";
import { useTranslations } from "next-intl";
import { Fragment, useId, useState, type ReactNode } from "react";
import { MISSING } from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import { useMediaQuery } from "@/ui/media-query";
import { usePlantUnits } from "@/ui/plant-units";
import { ScrollRegion } from "@/ui/scroll-region";
import { forecastGapId, forecastHourId } from "./day-forecast";
import { HourToggle } from "./hour-toggle";
import type {
    DayHour,
    DayQuarter,
    DayView,
    HourMeasured,
} from "./panel/day-view";
import { SeriesMark, type FigureNames } from "./panel/figure-names";
import { ForecastChart } from "./panel/forecast-chart";
import styles from "./panel/forecast-hours.module.css";
import { ZeroPrice } from "./zero-price";

export type ForecastInterval = {
    start: string;
    end: string;
    mean_power_mw?: number | null;
    energy_mwh?: number | null;
    quality_flags?: string[];
    other_mean_power_mw?: number | null;
    other_energy_mwh?: number | null;
};

type Energy = number | null | undefined;

function EnergyValue({ value, power }: { value: Energy; power?: Energy }) {
    const t = useTranslations("ForecastIntervals");
    const format = useFormat();
    const units = usePlantUnits();
    return (
        <>
            <span
                className="interval-value"
                aria-hidden={value == null || undefined}
            >
                {value == null ? MISSING : format.hourly(value, units)}
            </span>
            {value == null && (
                <span className="sr-only">{t("data_unavailable")}</span>
            )}
            {power !== undefined && (
                <span className="sr-only">
                    {power === null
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

function TotalValue({ value }: { value: Energy }) {
    const t = useTranslations("ForecastIntervals");
    const format = useFormat();
    const units = usePlantUnits();
    if (value != null) return format.hourly(value, units);
    return (
        <>
            <span aria-hidden="true">{MISSING}</span>
            <span className="sr-only">{t("data_unavailable")}</span>
        </>
    );
}

function DifferenceValue({ delta, large, act }: Omit<HourMeasured, "value">) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    const units = usePlantUnits();
    return (
        <span
            className={act ? styles.act : large ? styles.large : styles.small}
        >
            {delta == null ? MISSING : format.signedHourly(delta, units)}
            {act && <span className="sr-only"> {t("kgupEditable")}</span>}
        </span>
    );
}

/** One figure across the hours: a row beside the chart's columns, or a column on a phone. */
type Series = {
    key: string;
    label: ReactNode;
    isDifference?: boolean;
    hour: (hour: DayHour) => ReactNode;
    quarter?: (quarter: DayQuarter) => ReactNode;
    total: ReactNode;
    isMissing: (hour: DayHour) => boolean;
    gap?: DayHour["gap"];
};

function useSeries(view: DayView, names: FigureNames): Series[] {
    const t = useTranslations("ForecastIntervals");
    const format = useFormat();
    const units = usePlantUnits();
    const { against, other } = view;
    return [
        {
            key: view.primary,
            label: (
                <>
                    {against.length > 0 && <SeriesMark mark={view.primary} />}
                    {names.primary}
                </>
            ),
            hour: ({ value, power }) => (
                <EnergyValue value={value} power={power} />
            ),
            quarter: ({ value, power }) => (
                <EnergyValue value={value} power={power} />
            ),
            total: <TotalValue value={view.total} />,
            isMissing: ({ value }) => value == null,
            gap: "forecast",
        },
        ...against.flatMap(({ kind, line, value, delta }, index): Series[] => [
            {
                key: kind,
                label: (
                    <>
                        <SeriesMark mark={line} />
                        {names.column(kind)}
                    </>
                ),
                hour: (hour) => (
                    <EnergyValue value={hour.against[index]!.value} />
                ),
                quarter:
                    kind === "forecast"
                        ? ({ forecast }) => <EnergyValue value={forecast} />
                        : undefined,
                total: <TotalValue value={value} />,
                isMissing: (hour) => hour.against[index]!.value == null,
            },
            {
                key: `${kind}-difference`,
                label: t("difference"),
                isDifference: true,
                hour: (hour) => <DifferenceValue {...hour.against[index]!} />,
                total:
                    delta == null ? MISSING : format.signedHourly(delta, units),
                isMissing: (hour) => hour.against[index]!.delta == null,
            },
        ]),
        ...(other
            ? [
                  {
                      key: "other",
                      label: (
                          <>
                              <SeriesMark mark="other" />
                              {names.other}
                          </>
                      ),
                      hour: ({ other: value, otherPower }: DayHour) => (
                          <EnergyValue value={value} power={otherPower} />
                      ),
                      quarter: ({ other: value, otherPower }: DayQuarter) => (
                          <EnergyValue value={value} power={otherPower} />
                      ),
                      total: <TotalValue value={other.total} />,
                      isMissing: ({ other: value }: DayHour) => value == null,
                      gap: "trial" as const,
                  },
              ]
            : []),
    ];
}

const gapTarget = (series: Series, hour: DayHour) =>
    hour.gap && hour.gap === series.gap
        ? { id: forecastGapId(hour.start), tabIndex: -1 }
        : null;

function HourMarks({ outage, curtailed, zeroPrice }: DayHour) {
    const t = useTranslations("ForecastPerformance");
    if (!outage && !curtailed && !zeroPrice) return null;
    return (
        <span className={styles.marks}>
            {outage && <span>{t("outage")}</span>}
            {curtailed && <span>{t("curtailed")}</span>}
            {zeroPrice && <ZeroPrice />}
        </span>
    );
}

type TableProps = {
    tableRef: (table: HTMLTableElement | null) => void;
    hours: DayHour[];
    series: Series[];
    label: string;
    time: (value: string) => string;
};

/** The hours under the columns of the chart. */
function AlignedTable({ tableRef, hours, series, label, time }: TableProps) {
    const t = useTranslations("ForecastIntervals");
    const units = usePlantUnits();
    const jumpTo = series.findIndex((row) => row.isDifference);
    return (
        <table
            ref={tableRef}
            className={`forecast-interval-table ${styles.table} ${styles.aligned}`}
        >
            <caption className="sr-only">{label}</caption>
            <thead>
                <tr>
                    <th scope="col">{units.energy}</th>
                    {hours.map((hour) => (
                        <th
                            key={hour.start}
                            scope="col"
                            data-closed={hour.closed || undefined}
                        >
                            <time dateTime={hour.start}>
                                {time(hour.start)}
                            </time>
                            <HourMarks {...hour} />
                        </th>
                    ))}
                    <th scope="col">{t("total")}</th>
                </tr>
            </thead>
            <tbody>
                {series.map((row, index) => (
                    <tr
                        key={row.key}
                        className={
                            row.isDifference ? styles.difference : undefined
                        }
                    >
                        <th scope="row">
                            <span className={styles.label}>{row.label}</span>
                        </th>
                        {hours.map((hour) => (
                            <td
                                key={hour.start}
                                data-closed={hour.closed || undefined}
                                data-actionable={
                                    (row.isDifference &&
                                        hour.against.some(({ act }) => act)) ||
                                    undefined
                                }
                                {...(index === jumpTo && {
                                    id: forecastHourId(hour.start),
                                    tabIndex: -1,
                                })}
                                {...gapTarget(row, hour)}
                            >
                                {row.hour(hour)}
                            </td>
                        ))}
                        <td>{row.total}</td>
                    </tr>
                ))}
            </tbody>
        </table>
    );
}

const COLUMN_WIDTHS: Record<number, string[]> = {
    2: ["28%", "72%"],
    3: ["22%", "39%", "39%"],
    4: ["18%", "29%", "27%", "26%"],
    5: ["16%", "21%", "21%", "21%", "21%"],
    6: ["14%", "16%", "16%", "18%", "18%", "18%"],
};

/** The hours one below the other, with their quarters inside. */
function HourTable({ tableRef, hours, series, label, time }: TableProps) {
    const t = useTranslations("ForecastIntervals");
    const units = usePlantUnits();
    const tableId = useId();
    const [open, setOpen] = useState<ReadonlySet<string>>(new Set());
    const toggle = (start: string) =>
        setOpen((current) => {
            const next = new Set(current);
            if (!next.delete(start)) next.add(start);
            return next;
        });
    return (
        <table
            ref={tableRef}
            className={`forecast-interval-table ${styles.table} ${styles.stacked} ${series.length > 3 ? styles.dense : ""}`}
        >
            <caption className="sr-only">{label}</caption>
            <colgroup>
                {COLUMN_WIDTHS[series.length + 1]?.map((width, index) => (
                    <col key={index} style={{ width }} />
                ))}
            </colgroup>
            <thead>
                <tr>
                    <th scope="col">{units.energy}</th>
                    {series.map((column) => (
                        <th scope="col" key={column.key}>
                            {column.label}
                        </th>
                    ))}
                </tr>
            </thead>
            <tbody>
                {hours.map((hour, index) => {
                    const { start, end, closed, quarters } = hour;
                    const isOpen = open.has(start);
                    const rowId = (quarter: number) =>
                        `${tableId}-h${index}-q${quarter}`;
                    const clock = (
                        <>
                            <time dateTime={start}>
                                {quarters
                                    ? `${time(start)}–${time(end)}`
                                    : time(start)}
                            </time>
                            <HourMarks {...hour} />
                        </>
                    );
                    return (
                        <Fragment key={start}>
                            <tr
                                id={forecastHourId(start)}
                                tabIndex={-1}
                                className={
                                    quarters ? "forecast-hour-row" : undefined
                                }
                                data-closed={closed || undefined}
                                data-actionable={
                                    hour.against.some(({ act }) => act) ||
                                    undefined
                                }
                                data-first-open={
                                    (!closed && hours[index - 1]?.closed) ||
                                    undefined
                                }
                            >
                                <th scope="row">
                                    {quarters ? (
                                        <HourToggle
                                            open={isOpen}
                                            rowIds={quarters.map((_, i) =>
                                                rowId(i),
                                            )}
                                            onToggle={() => toggle(start)}
                                        >
                                            {clock}
                                        </HourToggle>
                                    ) : (
                                        clock
                                    )}
                                </th>
                                {series.map((column) => (
                                    <td
                                        key={column.key}
                                        {...gapTarget(column, hour)}
                                    >
                                        {column.hour(hour)}
                                    </td>
                                ))}
                            </tr>
                            {isOpen &&
                                quarters?.map((quarter, i) => (
                                    <tr
                                        key={quarter.start}
                                        id={rowId(i)}
                                        className="forecast-quarter-row"
                                        data-closed={closed || undefined}
                                    >
                                        <th scope="row">
                                            <time dateTime={quarter.start}>
                                                {`${time(quarter.start)}–${time(quarter.end)}`}
                                            </time>
                                        </th>
                                        {series.map((column) => (
                                            <td key={column.key}>
                                                {column.quarter?.(quarter)}
                                            </td>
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
                    {series.map((column) => (
                        <td key={column.key}>{column.total}</td>
                    ))}
                </tr>
            </tfoot>
        </table>
    );
}

export function ForecastIntervals({
    view,
    sale,
    names,
    time,
    timezone,
    tableRef,
}: {
    view: DayView;
    sale?: { start: number; lots: number[] };
    names: FigureNames;
    time: (value: string) => string;
    timezone: string;
    tableRef: (table: HTMLTableElement | null) => void;
}) {
    const t = useTranslations("Forecast");
    const intervals = useTranslations("ForecastIntervals");
    const { hours } = view;
    const wide = useMediaQuery("(min-width: 1140px)");
    // The quarters open inside their hour, which only the stacked table has room for.
    const aligned = wide && !hours.some((hour) => hour.quarters);
    const series = useSeries(view, names);
    if (sale)
        series.push({
            key: "sale",
            label: t("offerLots"),
            hour: ({ startMs }) =>
                sale.lots[(startMs - sale.start) / 3_600_000],
            total: sale.lots.reduce((sum, value) => sum + value, 0),
            isMissing: () => false,
        });
    const Table = aligned ? AlignedTable : HourTable;
    return (
        <>
            <ForecastChart
                view={view}
                names={names}
                time={time}
                timezone={timezone}
                aligned={aligned}
            />
            <div className={`interval-section ${styles.section}`}>
                <ScrollRegion label={t("hourly_values")}>
                    <Table
                        tableRef={tableRef}
                        hours={hours}
                        series={series}
                        label={t("hourly_values")}
                        time={time}
                    />
                </ScrollRegion>
                {hours.some((hour) =>
                    series.some((row) => row.isMissing(hour)),
                ) && (
                    <p className="fine">
                        {intervals("_data_unavailable_not_zero")}
                    </p>
                )}
            </div>
        </>
    );
}
