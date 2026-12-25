"use client";
import { useTranslations } from "next-intl";
import { useId, useState } from "react";
import { ApiError, DisplayError } from "@/lib/api/errors";
import {
    fromPlantDay,
    fromPlantInput,
    plantDay,
    toPlantInput,
} from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { serverTrim } from "@/lib/idempotency";
import { dayAfter, PLANNING_DAYS, plannedDays } from "@/lib/outage-days";
import { clockPeriods } from "@/lib/outages";
import type { components } from "@/lib/schema";
import {
    Field,
    Select,
    TextAreaField,
    formText,
    useFieldError,
} from "@/ui/form";
import { RadioGroup } from "@/ui/radio-group";
import type { DisplayUnits } from "@/ui/plant-units";
import { useLabel } from "@/ui/vocabulary";
import { capacityOn } from "../workspace/capacity-rows";
import type { Outage, OutageRow, Period } from "./model";
import { openStationStarts } from "./open-records";
import type { Ceilings } from "./outage-editor";
import styles from "./outage-editor.module.css";
import { StationChoice } from "./station-choice";

type Schemas = components["schemas"];
type Reason = Schemas["IncidentKindEnum"];
type Scope = "plant_stopped" | "stations_out";
// `length`, in milliseconds, is what a move of the start keeps; it is open while the first start is still being typed.
type Draft = { starts: string; ends: string; length: number | null };

const PLANNED_REASONS = [
    "maintenance",
    "grid",
    "price",
    "other",
] as const satisfies readonly Reason[];
const MOST_PERIODS = 12;
const HOUR_MS = 3_600_000;
const HOURS = Array.from(
    { length: 24 },
    (_, hour) => `${String(hour).padStart(2, "0")}:00`,
);
const MIDNIGHT_ONLY = ["00:00"] as const;

const hourInput = (value: string | number, timezone: string) =>
    `${toPlantInput(value, timezone).slice(0, 13)}:00`;

const joinHour = (day: string, hour: string) =>
    day || hour ? `${day}T${hour}` : "";

function hourLater(value: string, timezone: string): string {
    const at = fromPlantInput(value, timezone);
    return at ? hourInput(Date.parse(at) + HOUR_MS, timezone) : "";
}

function lengthOf(starts: string, ends: string, timezone: string) {
    const from = fromPlantInput(starts, timezone);
    const to = fromPlantInput(ends, timezone);
    const length = from && to ? Date.parse(to) - Date.parse(from) : 0;
    return length > 0 ? length : null;
}

const drafted = (starts: string, ends: string, timezone: string): Draft => ({
    starts,
    ends,
    length: lengthOf(starts, ends, timezone),
});

const settled = (period: Draft, timezone: string): Draft => ({
    ...period,
    length: period.length ?? lengthOf(period.starts, period.ends, timezone),
});

function withStart(
    period: Draft,
    starts: string,
    timezone: string,
    endMaxMs: number,
): Draft {
    const [oldDay = ""] = period.starts.split("T");
    const [newDay = ""] = starts.split("T");
    const base =
        period.length === null &&
        fromPlantInput(period.starts, timezone) &&
        newDay &&
        newDay !== oldDay
            ? settled(period, timezone)
            : period;
    const at = fromPlantInput(starts, timezone);
    // The end follows a complete start only, and never one it was itself entered before.
    if (!at || (base.length === null && lengthOf(starts, base.ends, timezone)))
        return { ...base, starts };
    const startMs = Date.parse(at);
    const length = base.length ?? HOUR_MS;
    const nextEndMs = Math.min(startMs + length, endMaxMs);
    if (!(nextEndMs > startMs)) return { ...base, starts };
    return {
        starts,
        ends: hourInput(nextEndMs, timezone),
        length,
    };
}

function PlanHourField({
    label,
    hourLabel,
    dateName,
    hourName,
    value,
    minDay,
    maxDay,
    minHour,
    midnightMax = false,
    onChange,
    onBlurGroup,
}: {
    label: string;
    hourLabel: string;
    dateName: string;
    hourName: string;
    value: string;
    minDay: string;
    maxDay: string;
    minHour?: string;
    midnightMax?: boolean;
    onChange: (next: string) => void;
    onBlurGroup?: () => void;
}) {
    const t = useTranslations("Outages");
    const dateId = useId();
    const hourId = useId();
    const error = useFieldError(dateName);
    const [day = "", rawHour = ""] = value.split("T");
    const hour = rawHour.length >= 5 ? `${rawHour.slice(0, 2)}:00` : "";
    const allHours = midnightMax && day === maxDay ? MIDNIGHT_ONLY : HOURS;
    const hours =
        minHour && day === minDay
            ? allHours.filter((option) => option >= minHour)
            : allHours;
    const invalid = error ? true : undefined;
    const describedBy = error ? `${dateId}-error` : undefined;
    return (
        <div
            className="field"
            onBlur={
                onBlurGroup &&
                ((event) => {
                    if (!event.currentTarget.contains(event.relatedTarget))
                        onBlurGroup();
                })
            }
        >
            <label htmlFor={dateId}>{label}</label>
            <div className={styles.dateHour}>
                <input
                    id={dateId}
                    name={dateName}
                    type="date"
                    min={minDay}
                    max={maxDay}
                    value={day}
                    aria-invalid={invalid}
                    aria-describedby={describedBy}
                    required
                    onChange={(event) => {
                        const nextDay = event.currentTarget.value;
                        const nextHour =
                            midnightMax && nextDay === maxDay
                                ? "00:00"
                                : minHour &&
                                    nextDay === minDay &&
                                    hour &&
                                    hour < minHour
                                  ? ""
                                  : hour;
                        onChange(joinHour(nextDay, nextHour));
                    }}
                />
                <label htmlFor={hourId} className="sr-only">
                    {hourLabel}
                </label>
                <select
                    id={hourId}
                    name={hourName}
                    value={hour}
                    aria-invalid={invalid}
                    aria-describedby={describedBy}
                    required
                    onChange={(event) =>
                        onChange(joinHour(day, event.currentTarget.value))
                    }
                >
                    {!hour && <option value="">{t("hour")}</option>}
                    {hours.map((option) => (
                        <option key={option} value={option}>
                            {option}
                        </option>
                    ))}
                </select>
            </div>
            {error && (
                <span className="field-error" id={`${dateId}-error`}>
                    {error}
                </span>
            )}
        </div>
    );
}

function PlanHours({
    outage,
    timezone,
    several,
    stopHours,
}: {
    outage?: Outage;
    timezone: string;
    several: boolean;
    stopHours: Period[];
}) {
    const t = useTranslations("Outages");
    const format = useFormat();
    const [periods, setPeriods] = useState<Draft[]>(() =>
        (stopHours.length
            ? stopHours.slice(0, several ? MOST_PERIODS : 1)
            : [outage]
        ).map((period) =>
            drafted(
                toPlantInput(period?.starts_at, timezone),
                toPlantInput(period?.ends_at, timezone),
                timezone,
            ),
        ),
    );
    const [bounds] = useState(() => {
        const nowHour = hourInput(Date.now(), timezone);
        const [today = "", currentHour = "00:00"] = nowHour.split("T");
        const [endToday = today, nextEndHour = "00:00"] = hourLater(
            nowHour,
            timezone,
        ).split("T");
        const startMaxDay = plantDay(timezone, PLANNING_DAYS);
        const endMaxDay = plantDay(timezone, PLANNING_DAYS + 1);
        const firstDay = periods[0]?.starts.slice(0, 10) ?? "";
        const minDay = firstDay && firstDay < today ? firstDay : today;
        const limit = fromPlantInput(`${endMaxDay}T00:00`, timezone);
        return {
            minDay,
            endMinDay: outage ? minDay : endToday,
            minStartHour: outage ? undefined : currentHour,
            minEndHour: outage ? undefined : nextEndHour,
            startMaxDay,
            endMaxDay,
            endMaxMs: limit ? Date.parse(limit) : Number.POSITIVE_INFINITY,
        };
    });
    const change = (changed: number, next: (period: Draft) => Draft) =>
        setPeriods((current) =>
            current.map((period, index) =>
                index === changed ? next(period) : period,
            ),
        );
    const settle = (index: number) =>
        change(index, (current) => settled(current, timezone));
    const last = periods[periods.length - 1];
    const next = last?.ends ? hourLater(last.ends, timezone) : "";
    const nextEnd = next ? hourLater(next, timezone) : "";
    const canAdd =
        Boolean(next && nextEnd) &&
        next <= `${bounds.startMaxDay}T23:00` &&
        nextEnd <= `${bounds.endMaxDay}T00:00` &&
        periods.length < MOST_PERIODS;
    return (
        <>
            {periods.map((period, index) => (
                <div className={`form-grid ${styles.period}`} key={index}>
                    <PlanHourField
                        label={t("startedAt")}
                        hourLabel={t("startHour")}
                        dateName={index ? `starts_at_${index}` : "starts_at"}
                        hourName={index ? `start_hour_${index}` : "start_hour"}
                        value={period.starts}
                        minDay={bounds.minDay}
                        maxDay={bounds.startMaxDay}
                        minHour={bounds.minStartHour}
                        onBlurGroup={() => settle(index)}
                        onChange={(starts) =>
                            change(index, (current) =>
                                withStart(
                                    current,
                                    starts,
                                    timezone,
                                    bounds.endMaxMs,
                                ),
                            )
                        }
                    />
                    <PlanHourField
                        label={t("resolvedAt")}
                        hourLabel={t("endHour")}
                        dateName={index ? `ends_at_${index}` : "ends_at"}
                        hourName={index ? `end_hour_${index}` : "end_hour"}
                        value={period.ends}
                        minDay={bounds.endMinDay}
                        maxDay={bounds.endMaxDay}
                        minHour={bounds.minEndHour}
                        midnightMax
                        onChange={(ends) =>
                            change(index, (current) => ({
                                ...current,
                                ends,
                                length:
                                    lengthOf(current.starts, ends, timezone) ??
                                    current.length,
                            }))
                        }
                    />
                </div>
            ))}
            {!several && stopHours.length > 1 && (
                <p className="field-hint">
                    {t("proposeSeparately", {
                        hours: clockPeriods(stopHours.slice(1), (at) =>
                            format.clock(at, timezone),
                        ),
                    })}
                </p>
            )}
            {several && (
                <div className={`button-group ${styles.periods}`}>
                    {canAdd && (
                        <button
                            className="button secondary"
                            type="button"
                            onClick={() =>
                                setPeriods([
                                    ...periods,
                                    drafted(next, nextEnd, timezone),
                                ])
                            }
                        >
                            {t("addPeriod")}
                        </button>
                    )}
                    {periods.length > 1 && (
                        <button
                            className="button secondary"
                            type="button"
                            onClick={() => setPeriods(periods.slice(0, -1))}
                        >
                            {t("removePeriod")}
                        </button>
                    )}
                </div>
            )}
        </>
    );
}

function PlanDays({
    outage,
    outages,
    timezone,
    ceilings,
    inputUnits,
}: {
    outage?: Outage;
    outages: readonly OutageRow[];
    timezone: string;
    ceilings?: Ceilings;
    inputUnits: DisplayUnits;
}) {
    const t = useTranslations("Outages");
    const [{ first, last }, setDays] = useState(() =>
        plannedDays(outage, timezone),
    );
    const [bounds] = useState(() => {
        const today = plantDay(timezone);
        return {
            min: first < today ? first : today,
            max: plantDay(timezone, PLANNING_DAYS),
        };
    });
    const capacity =
        first && ceilings ? capacityOn(ceilings.rows, first) : undefined;
    return (
        <>
            <div className="form-grid">
                <Field
                    label={t("planFirstDay")}
                    name="starts_at"
                    type="date"
                    {...bounds}
                    value={first}
                    onChange={(event) => {
                        const day = event.currentTarget.value;
                        setDays({ first: day, last: day > last ? day : last });
                    }}
                    required
                />
                <Field
                    label={t("planLastDay")}
                    name="ends_at"
                    type="date"
                    min={first || bounds.min}
                    max={bounds.max}
                    value={last}
                    onChange={(event) =>
                        setDays({ first, last: event.currentTarget.value })
                    }
                    required
                />
            </div>
            {ceilings && capacity && (
                <StationChoice
                    capacity={capacity}
                    ceilings={ceilings}
                    units={inputUnits}
                    openSince={openStationStarts(outages, outage?.id)}
                    timezone={timezone}
                    chosen={outage?.stations_out ?? []}
                    hint={t("planStationsHelp")}
                />
            )}
        </>
    );
}

export function PlanFields({
    outage,
    timezone,
    several,
    stopHours = [],
    outages,
    ceilings,
    inputUnits,
}: {
    outage?: Outage;
    timezone: string;
    several: boolean;
    // The zero-price hours the form starts with; a price stop takes the whole plant.
    stopHours?: Period[];
    outages: readonly OutageRow[];
    ceilings?: Ceilings;
    inputUnits: DisplayUnits;
}) {
    const t = useTranslations("Outages");
    const label = useLabel();
    const [scope, setScope] = useState<Scope>(
        outage?.effect === "stations_out" ? "stations_out" : "plant_stopped",
    );
    const reasons: readonly Reason[] =
        outage && !PLANNED_REASONS.some((reason) => reason === outage.kind)
            ? [outage.kind, ...PLANNED_REASONS]
            : PLANNED_REASONS;
    // A job that has begun keeps its stations out on the days behind it.
    const choosable =
        !stopHours.length && (!outage || outage.status === "planned");
    return (
        <>
            {choosable ? (
                <RadioGroup
                    name="effect"
                    legend={t("planScope")}
                    value={scope}
                    options={[
                        ["plant_stopped", t("planWholePlant")],
                        ["stations_out", t("planSomeStations")],
                    ]}
                    required
                    onChange={setScope}
                />
            ) : (
                <input type="hidden" name="effect" value={scope} />
            )}
            {!choosable && scope === "plant_stopped" && (
                <p className="field-hint">{t("planStopsPlant")}</p>
            )}
            <Select
                label={t("plannedReason")}
                name="kind"
                defaultValue={
                    outage?.kind ?? (stopHours.length ? "price" : "maintenance")
                }
                required
            >
                {reasons.map((reason) => (
                    <option key={reason} value={reason}>
                        {label("IncidentKind", reason)}
                    </option>
                ))}
            </Select>
            {scope === "stations_out" ? (
                <PlanDays
                    outage={outage}
                    outages={outages}
                    timezone={timezone}
                    ceilings={ceilings}
                    inputUnits={inputUnits}
                />
            ) : (
                <PlanHours
                    outage={outage}
                    timezone={timezone}
                    several={several}
                    stopHours={stopHours}
                />
            )}
            <TextAreaField
                label={t("notesOptional")}
                name="notes"
                defaultValue={outage?.notes}
            />
        </>
    );
}

export function plannedValues(
    data: FormData,
    timezone: string,
    t: ReturnType<typeof useTranslations<"Outages">>,
    outage: Outage | undefined,
): { values: Schemas["IncidentInput"]; further: Period[] } {
    const stations =
        data.get("effect") === "stations_out"
            ? data.getAll("stations_out").map(Number)
            : null;
    if (stations && !stations.length)
        throw new ApiError(t("chooseStations"), {
            fields: { stations_out: t("chooseStations") },
        });
    const midnight = (day: string) => {
        const moment = fromPlantDay(day, timezone);
        if (!moment) throw new DisplayError(t("nonexistentTime"));
        return moment;
    };
    const at = (dateName: string, hourName: string, saved?: string | null) => {
        const value = joinHour(
            formText(data, dateName),
            formText(data, hourName),
        );
        // Only the saved instant tells which of two repeated hours is meant.
        if (saved && value === toPlantInput(saved, timezone)) return saved;
        const moment = fromPlantInput(value, timezone);
        if (!moment) throw new DisplayError(t("nonexistentTime"));
        return moment;
    };
    const suffixes = [...data.keys()]
        .filter((name) => /^starts_at(?:_\d+)?$/.test(name))
        .map((name) => name.slice("starts_at".length));
    const periods = stations
        ? [
              {
                  starts_at: midnight(formText(data, "starts_at")),
                  ends_at: midnight(dayAfter(formText(data, "ends_at"))),
              },
          ]
        : suffixes.map((suffix) => ({
              starts_at: at(
                  `starts_at${suffix}`,
                  `start_hour${suffix}`,
                  outage?.starts_at,
              ),
              ends_at: at(
                  `ends_at${suffix}`,
                  `end_hour${suffix}`,
                  outage?.ends_at,
              ),
          }));
    if (
        periods.some(
            ({ starts_at, ends_at }) =>
                Date.parse(ends_at) <= Date.parse(starts_at),
        )
    )
        throw new DisplayError(t("resolutionAfterStart"));
    if (
        !outage &&
        periods.some(({ ends_at }) => Date.parse(ends_at) <= Date.now())
    )
        throw new DisplayError(t("planEndPassed"));
    const [first, ...further] = periods;
    const kind = [...PLANNED_REASONS, outage?.kind].find(
        (reason) => reason === data.get("kind"),
    );
    if (!first || !kind) throw new DisplayError(t("chooseAValidOutageType"));
    return {
        values: {
            ...first,
            kind,
            title: outage?.title ?? "",
            notes: serverTrim(formText(data, "notes")),
            expected_return_on: null,
            effect: stations ? "stations_out" : "plant_stopped",
            stations_out: stations ?? [],
            available_dc_mw: null,
        },
        further,
    };
}
