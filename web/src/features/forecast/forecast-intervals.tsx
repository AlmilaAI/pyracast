"use client";
import { useTranslations } from "next-intl";
import { Fragment, useId, useState } from "react";
import { MISSING } from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";
import { ScrollRegion } from "@/ui/scroll-region";
import { HourToggle } from "./hour-toggle";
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
            {"–"}
            <time dateTime={end}>{formatTime(end)}</time>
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
}: {
    row: ForecastInterval;
    hasOther: boolean;
}) {
    return (
        <>
            <td>
                <IntervalValue
                    showPower
                    value={row.energy_mwh}
                    power={row.mean_power_mw}
                />
            </td>
            {hasOther && (
                <td>
                    <IntervalValue
                        showPower
                        value={row.other_energy_mwh}
                        power={row.other_mean_power_mw}
                    />
                </td>
            )}
        </>
    );
}

export function ForecastIntervals({
    rows,
    hourGroups,
    resetKey,
    otherName,
    label,
    formatTime,
}: {
    rows: ForecastInterval[];
    hourGroups?: QuarterHourGroup[];
    resetKey?: string;
    otherName?: string | null;
    label: string;
    formatTime: (value: string) => string;
}) {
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
                    className={
                        otherName
                            ? "forecast-interval-table has-scenario"
                            : "forecast-interval-table"
                    }
                >
                    <caption className="sr-only">{label}</caption>
                    <thead>
                        <tr>
                            <th scope="col">{t("time_interval")}</th>
                            <th scope="col">
                                {t("forecast")}{" "}
                                <span className="interval-unit">
                                    ({units.energy})
                                </span>
                            </th>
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
                        {hourGroups
                            ? hourGroups.map((group, groupIndex) => {
                                  const open = openHours.has(group.key);
                                  const rowIds = group.rows.map(
                                      (_, rowIndex) =>
                                          `${tableId}-h${groupIndex}-q${rowIndex}`,
                                  );
                                  return (
                                      <Fragment key={group.key}>
                                          <tr className="forecast-hour-row">
                                              <th scope="row">
                                                  <HourToggle
                                                      open={open}
                                                      rowIds={rowIds}
                                                      onToggle={() =>
                                                          toggleHour(group.key)
                                                      }
                                                  >
                                                      <TimeSpan
                                                          start={group.start}
                                                          end={group.end}
                                                          formatTime={
                                                              formatTime
                                                          }
                                                      />
                                                  </HourToggle>
                                              </th>
                                              <td>
                                                  <IntervalValue
                                                      value={group.energy_mwh}
                                                  />
                                              </td>
                                              {otherName && (
                                                  <td>
                                                      <IntervalValue
                                                          value={
                                                              group.other_energy_mwh
                                                          }
                                                      />
                                                  </td>
                                              )}
                                          </tr>
                                          {open &&
                                              group.rows.map(
                                                  (row, rowIndex) => (
                                                      <tr
                                                          key={row.start}
                                                          id={rowIds[rowIndex]}
                                                          className="forecast-quarter-row"
                                                      >
                                                          <th scope="row">
                                                              <TimeSpan
                                                                  start={
                                                                      row.start
                                                                  }
                                                                  end={row.end}
                                                                  formatTime={
                                                                      formatTime
                                                                  }
                                                              />
                                                          </th>
                                                          <IntervalCells
                                                              row={row}
                                                              hasOther={Boolean(
                                                                  otherName,
                                                              )}
                                                          />
                                                      </tr>
                                                  ),
                                              )}
                                      </Fragment>
                                  );
                              })
                            : rows.map((row) => (
                                  <tr key={row.start}>
                                      <td>
                                          <TimeSpan
                                              start={row.start}
                                              end={row.end}
                                              formatTime={formatTime}
                                          />
                                      </td>
                                      <IntervalCells
                                          row={row}
                                          hasOther={Boolean(otherName)}
                                      />
                                  </tr>
                              ))}
                    </tbody>
                </table>
            </ScrollRegion>
            {missing && (
                <p className="fine">{t("_data_unavailable_not_zero")}</p>
            )}
        </div>
    );
}
