"use client";
import { useTranslations } from "next-intl";
import { useId, useState } from "react";
import type { Plant } from "@/lib/api";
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
import { hasFixedPrice, openStationStarts } from "./open-records";
import type { Ceilings } from "./outage-editor";
import styles from "./outage-editor.module.css";
import { StationChoice } from "./station-choice";

type Schemas = components["schemas"];
type Reason = Schemas["IncidentKindEnum"];
type Scope = "plant_stopped" | "stations_out";
// `length`, in milliseconds, is what a move of the start keeps; it is open while the first start is still being typed.
type Draft = {
    startDay: string;
    startHour: string;
    endDay: string;
    endHour: string;
    length: number | null;
};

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

const combine = (day: string, hour: string) =>
    day && hour ? `${day}T${hour}` : "";

function splitInput(value: string): { day: string; hour: string } {
    if (!value) return { day: "", hour: "" };
    return {
        day: value.slice(0, 10),
        hour: value.length >= 16 ? `${value.slice(11, 13)}:00` : "",
    };
}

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

function drafted(starts: string, ends: string, timezone: string): Draft {
    const start = splitInput(starts);
    const end = splitInput(ends);
    return {
        startDay: start.day,
        startHour: start.hour,
        endDay: end.day,
        endHour: end.hour,
        length: lengthOf(starts, ends, timezone),
    };
}

function settled(period: Draft, timezone: string): Draft {
    return {
        ...period,
        length:
            period.length ??
            lengthOf(
                combine(period.startDay, period.startHour),
                combine(period.endDay, period.endHour),
                timezone,
            ),
    };
}

function withStart(
    period: Draft,
    startDay: string,
    startHour: string,
    timezone: string,
    endMaxMs: number,
): Draft {
    // Moving an already-complete start to another day preserves its current length.
    const base =
        period.length === null &&
        period.startDay &&
        period.startHour &&
        startDay &&
        startDay !== period.startDay
            ? settled(period, timezone)
            : period;
    const starts = combine(startDay, startHour);
    const ends = combine(base.endDay, base.endHour);
    const at = fromPlantInput(starts, timezone);
    // The end follows a complete start only, and never one it was itself entered before.
    if (!at || (base.length === null && lengthOf(starts, ends, timezone)))
        return { ...base, startDay, startHour };
    const startMs = Date.parse(at);
    const length = base.length ?? HOUR_MS;
    const nextEndMs = Math.min(startMs + length, endMaxMs);
    if (!(nextEndMs > startMs)) return { ...base, startDay, startHour };
    const end = splitInput(hourInput(nextEndMs, timezone));
    return {
        startDay,
        startHour,
        endDay: end.day,
        endHour: end.hour,
        length,
    };
}

function withEnd(
    period: Draft,
    endDay: string,
    rawEndHour: string,
    timezone: string,
    endMaxDay: string,
): Draft {
    const endHour = endDay === endMaxDay ? "00:00" : rawEndHour;
    const starts = combine(period.startDay, period.startHour);
    const ends = combine(endDay, endHour);
    return {
        ...period,
        endDay,
        endHour,
        length: lengthOf(starts, ends, timezone) ?? period.length,
    };
}

function PlanHourField({
    label,
    hourLabel,
    hourPlaceholder,
    dateName,
    hourName,
    day,
    hour,
    minDay,
    maxDay,
    hours,
    onChange,
    onBlurGroup,
}: {
    label: string;
    hourLabel: string;
    hourPlaceholder: string;
    dateName: string;
    hourName: string;
    day: string;
    hour: string;
    minDay: string;
    maxDay: string;
    hours: readonly string[];
    onChange: (nextDay: string, nextHour: string) => void;
    onBlurGroup?: () => void;
}) {
    const dateId = useId();
    const hourId = useId();
    const error = useFieldError(dateName);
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
                    onChange={(event) =>
                        onChange(event.currentTarget.value, hour)
                    }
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
                        onChange(day, event.currentTarget.value)
                    }
                >
                    {!hour && <option value="">{hourPlaceholder}</option>}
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
    onFirstDayChange,
}: {
    outage?: Outage;
    timezone: string;
    several: boolean;
    stopHours: Period[];
    onFirstDayChange?: (day: string) => void;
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
        const today = plantDay(timezone);
        const startMaxDay = plantDay(timezone, PLANNING_DAYS);
        const endMaxDay = plantDay(timezone, PLANNING_DAYS + 1);
        const initialStartDay = periods[0]?.startDay ?? "";
        const minDay =
            initialStartDay && initialStartDay < today
                ? initialStartDay
                : today;
        const limit = fromPlantInput(`${endMaxDay}T00:00`, timezone);
        return {
            minDay,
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
    const lastEnds = last ? combine(last.endDay, last.endHour) : "";
    const nextStart = lastEnds ? hourLater(lastEnds, timezone) : "";
    const nextEnd = nextStart ? hourLater(nextStart, timezone) : "";
    const canAdd =
        Boolean(nextStart && nextEnd) &&
        nextStart <= `${bounds.startMaxDay}T23:00` &&
        nextEnd <= `${bounds.endMaxDay}T00:00` &&
        periods.length < MOST_PERIODS;
    return (
        <>
            {periods.map((period, index) => (
                <div className={`form-grid ${styles.period}`} key={index}>
                    <PlanHourField
                        label={t("startedAt")}
                        hourLabel={t("startHour")}
                        hourPlaceholder={t("hour")}
                        dateName={index ? `starts_at_${index}` : "starts_at"}
                        hourName={index ? `start_hour_${index}` : "start_hour"}
                        day={period.startDay}
                        hour={period.startHour}
                        minDay={bounds.minDay}
                        maxDay={bounds.startMaxDay}
                        hours={HOURS}
                        onBlurGroup={() => settle(index)}
                        onChange={(startDay, startHour) => {
                            change(index, (current) =>
                                withStart(
                                    current,
                                    startDay,
                                    startHour,
                                    timezone,
                                    bounds.endMaxMs,
                                ),
                            );
                            if (index === 0) onFirstDayChange?.(startDay);
                        }}
                    />
                    <PlanHourField
                        label={t("resolvedAt")}
                        hourLabel={t("endHour")}
                        hourPlaceholder={t("hour")}
                        dateName={index ? `ends_at_${index}` : "ends_at"}
                        hourName={index ? `end_hour_${index}` : "end_hour"}
                        day={period.endDay}
                        hour={period.endHour}
                        minDay={bounds.minDay}
                        maxDay={bounds.endMaxDay}
                        hours={
                            period.endDay === bounds.endMaxDay
                                ? MIDNIGHT_ONLY
                                : HOURS
                        }
                        onChange={(endDay, endHour) =>
                            change(index, (current) =>
                                withEnd(
                                    current,
                                    endDay,
                                    endHour,
                                    timezone,
                                    bounds.endMaxDay,
                                ),
                            )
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
                                    drafted(nextStart, nextEnd, timezone),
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
    onFirstDayChange,
}: {
    outage?: Outage;
    outages: readonly OutageRow[];
    timezone: string;
    ceilings?: Ceilings;
    inputUnits: DisplayUnits;
    onFirstDayChange?: (day: string) => void;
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
                        onFirstDayChange?.(day);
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
    regime,
    inputUnits,
}: {
    outage?: Outage;
    timezone: string;
    several: boolean;
    // The zero-price hours the form starts with; a price stop takes the whole plant.
    stopHours?: Period[];
    outages: readonly OutageRow[];
    ceilings?: Ceilings;
    regime?: Plant["regime"];
    inputUnits: DisplayUnits;
}) {
    const t = useTranslations("Outages");
    const label = useLabel();
    const [scope, setScope] = useState<Scope>(
        outage?.effect === "stations_out" ? "stations_out" : "plant_stopped",
    );
    const [firstDay, setFirstDay] = useState(() =>
        toPlantInput(
            stopHours[0]?.starts_at ?? outage?.starts_at,
            timezone,
        ).slice(0, 10),
    );
    const fixedPrice =
        !stopHours.length &&
        hasFixedPrice(regime, firstDay || plantDay(timezone, 1));
    const allowed: readonly Reason[] = fixedPrice
        ? PLANNED_REASONS.filter((reason) => reason !== "price")
        : PLANNED_REASONS;
    const reasons: readonly Reason[] =
        outage && !allowed.some((reason) => reason === outage.kind)
            ? [outage.kind, ...allowed]
            : allowed;
    const [chosenKind, setChosenKind] = useState<Reason>(
        outage?.kind ?? (stopHours.length ? "price" : "maintenance"),
    );
    const kind = reasons.some((reason) => reason === chosenKind)
        ? chosenKind
        : "maintenance";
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
                value={kind}
                onChange={(event) => {
                    const next = reasons.find(
                        (reason) => reason === event.target.value,
                    );
                    if (next) setChosenKind(next);
                }}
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
                    onFirstDayChange={setFirstDay}
                />
            ) : (
                <PlanHours
                    outage={outage}
                    timezone={timezone}
                    several={several}
                    stopHours={stopHours}
                    onFirstDayChange={setFirstDay}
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
        const value = combine(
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
