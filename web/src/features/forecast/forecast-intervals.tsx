"use client";
import { useTranslations } from "next-intl";
import { Fragment, useId, useState } from "react";
import { MISSING } from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";
import { ScrollRegion } from "@/ui/scroll-region";
import type { QuarterHourGroup, ScenarioNames } from "./panel/model";

export type ForecastInterval = {
    start: string;
    end: string;
    mean_power_mw?: number | null;
    energy_mwh?: number | null;
    quality_flags?: string[];
    affected_mean_power_mw?: number | null;
    affected_energy_mwh?: number | null;
    affected_quality_flags?: string[];
};

function IntervalValue({
    value,
    power,
}: {
    value: number | null | undefined;
    power?: number | null;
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
            <span className="sr-only">
                {power == null
                    ? t("_average_power_unavailable")
                    : t("average_power", {
                          power: format.summary(power, units),
                          unit: units.power,
                      })}
            </span>
        </>
    );
}

function HourTotalValue({ value }: { value: number | null | undefined }) {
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
        </>
    );
}

export function ForecastIntervals({
    rows,
    hourGroups,
    resetKey,
    names,
    label,
    formatTime,
}: {
    rows: ForecastInterval[];
    hourGroups?: QuarterHourGroup[];
    resetKey?: string;
    names?: ScenarioNames | null;
    label: string;
    formatTime: (value: string) => string;
}) {
    const t = useTranslations("ForecastIntervals");
    const units = usePlantUnits();
    const tableId = useId();
    const [toggledState, setToggledState] = useState<{
        resetKey: string | undefined;
        keys: Set<string>;
    }>(() => ({ resetKey, keys: new Set() }));
    const toggledHours =
        toggledState.resetKey === resetKey
            ? toggledState.keys
            : new Set<string>();
    const toggleHour = (key: string) =>
        setToggledState((current) => {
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
                (names && row.affected_energy_mwh == null),
        ) ||
        Boolean(
            hourGroups?.some(
                (group) =>
                    group.energy_mwh == null ||
                    (names && group.affected_energy_mwh == null),
            ),
        );
    return (
        <div className="interval-section">
            <h3>{label}</h3>
            <ScrollRegion label={label}>
                <table
                    className={
                        names
                            ? "forecast-interval-table has-scenario"
                            : "forecast-interval-table"
                    }
                >
                    <caption className="sr-only">{label}</caption>
                    <thead>
                        <tr>
                            <th scope="col">{t("time_interval")}</th>
                            <th scope="col">
                                {names?.with ?? t("forecast")}{" "}
                                <span className="interval-unit">
                                    ({units.energy})
                                </span>
                            </th>
                            {names && (
                                <th scope="col">
                                    {names.without}{" "}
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
                                  const open = toggledHours.has(group.key)
                                      ? !group.defaultOpen
                                      : group.defaultOpen;
                                  const rowIds = group.rows.map(
                                      (_, rowIndex) =>
                                          `${tableId}-h${groupIndex}-q${rowIndex}`,
                                  );
                                  return (
                                      <Fragment key={group.key}>
                                          <tr className="forecast-hour-row">
                                              <th scope="row">
                                                  <button
                                                      type="button"
                                                      className="forecast-hour-toggle"
                                                      aria-expanded={open}
                                                      aria-controls={
                                                          open
                                                              ? rowIds.join(" ")
                                                              : undefined
                                                      }
                                                      onClick={() =>
                                                          toggleHour(group.key)
                                                      }
                                                  >
                                                      <span
                                                          className="forecast-hour-chevron"
                                                          aria-hidden="true"
                                                      >
                                                          {open ? "▾" : "▸"}
                                                      </span>
                                                      <span>
                                                          <time
                                                              dateTime={
                                                                  group.start
                                                              }
                                                          >
                                                              {formatTime(
                                                                  group.start,
                                                              )}
                                                          </time>
                                                          {"–"}
                                                          <time
                                                              dateTime={
                                                                  group.end
                                                              }
                                                          >
                                                              {formatTime(
                                                                  group.end,
                                                              )}
                                                          </time>
                                                      </span>
                                                  </button>
                                              </th>
                                              <td>
                                                  <HourTotalValue
                                                      value={
                                                          names
                                                              ? group.affected_energy_mwh
                                                              : group.energy_mwh
                                                      }
                                                  />
                                              </td>
                                              {names && (
                                                  <td>
                                                      <HourTotalValue
                                                          value={
                                                              group.energy_mwh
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
                                                              <time
                                                                  dateTime={
                                                                      row.start
                                                                  }
                                                              >
                                                                  {formatTime(
                                                                      row.start,
                                                                  )}
                                                              </time>
                                                              {"–"}
                                                              <time
                                                                  dateTime={
                                                                      row.end
                                                                  }
                                                              >
                                                                  {formatTime(
                                                                      row.end,
                                                                  )}
                                                              </time>
                                                          </th>
                                                          <td>
                                                              <IntervalValue
                                                                  value={
                                                                      names
                                                                          ? row.affected_energy_mwh
                                                                          : row.energy_mwh
                                                                  }
                                                                  power={
                                                                      names
                                                                          ? row.affected_mean_power_mw
                                                                          : row.mean_power_mw
                                                                  }
                                                              />
                                                          </td>
                                                          {names && (
                                                              <td>
                                                                  <IntervalValue
                                                                      value={
                                                                          row.energy_mwh
                                                                      }
                                                                      power={
                                                                          row.mean_power_mw
                                                                      }
                                                                  />
                                                              </td>
                                                          )}
                                                      </tr>
                                                  ),
                                              )}
                                      </Fragment>
                                  );
                              })
                            : rows.map((row) => (
                                  <tr key={row.start}>
                                      <td>
                                          <time dateTime={row.start}>
                                              {formatTime(row.start)}
                                          </time>
                                          {"–"}
                                          <time dateTime={row.end}>
                                              {formatTime(row.end)}
                                          </time>
                                      </td>
                                      <td>
                                          <IntervalValue
                                              value={
                                                  names
                                                      ? row.affected_energy_mwh
                                                      : row.energy_mwh
                                              }
                                              power={
                                                  names
                                                      ? row.affected_mean_power_mw
                                                      : row.mean_power_mw
                                              }
                                          />
                                      </td>
                                      {names && (
                                          <td>
                                              <IntervalValue
                                                  value={row.energy_mwh}
                                                  power={row.mean_power_mw}
                                              />
                                          </td>
                                      )}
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
