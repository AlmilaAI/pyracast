import type { Forecast } from "@/lib/api";
import { roundedEnergy } from "@/lib/format/number";
import { plantDay } from "@/lib/format/time";
import type { DisplayUnits } from "@/ui/plant-units";
import {
    comparedQuarterHours,
    saysOutage,
    type ComparisonDayData,
    type ComparisonInterval,
} from "../comparison-figures";
import type { PlanColumn } from "../day-forecast";
import type { ForecastInterval } from "../forecast-intervals";
import {
    chartIntervals,
    dayFigure,
    daylightIntervals,
    forecastIntervals,
    forecastResult,
    OTHER_FIGURE,
    quarterHourGroups,
    shownDay,
    type RetrospectiveValue,
} from "./model";

export type Reference = NonNullable<Forecast["reference"]>;
type Deadlines = NonNullable<Forecast["plan_deadlines"]>;
type Energy = number | null;

export type FigureKind = "output" | "forecast" | Reference["kind"];

/** The day as the plant's clock finds it. Every KGÜP and market word on the screen depends on this alone. */
export type DayMoment = {
    now: number;
    today: string;
    phase: "past" | "today" | "coming";
    /** Whether the plant files a KGÜP for the day; one that files none reads no word of it. */
    filing: boolean;
    gates: Deadlines | null;
    /** The day's KGÜP was due: from here on the forecast is measured against it. */
    due: boolean;
};

type Measured = { value: Energy; delta: Energy };
export type HourMeasured = Measured & { large: boolean; act: boolean };

/** What the figures of the day are measured against. */
export type Against = Measured & {
    kind: Exclude<FigureKind, "output">;
    line: "solid" | "dashed" | null;
    /** The hours the difference counts, where the two figures do not share every hour. */
    shared: { compared: number; total: number } | null;
};

export type DayQuarter = {
    start: string;
    end: string;
    value: Energy;
    power?: Energy;
    other?: Energy;
    otherPower?: Energy;
    forecast?: Energy;
};

export type DayHour = {
    start: string;
    end: string;
    startMs: number;
    endMs: number;
    value: Energy;
    power?: Energy;
    bar: { kind: "output" | "forecast"; value: Energy; provisional: boolean };
    other?: Energy;
    otherPower?: Energy;
    /** Beside `DayView.against`, in its order. */
    against: HourMeasured[];
    /** Its KGÜP can no longer be changed while the day still runs. */
    closed: boolean;
    gap?: "forecast" | "trial";
    quarters?: DayQuarter[];
    outage?: boolean;
    curtailed?: boolean;
    zeroPrice?: boolean;
};

export type DayView = {
    primary: "output" | "forecast";
    phase: DayMoment["phase"];
    calculatedAfterwards: boolean;
    total: Energy;
    noDaylight: boolean;
    against: Against[];
    /** The figure the forecast equals in every hour; it then needs no columns of its own. */
    same: Against["kind"] | null;
    other: { name: OtherName; total: Energy } | null;
    hours: DayHour[];
    firstOpen: number | null;
    largest: { start: string; delta: number } | null;
    /** Each hour lies in one band at most. One at a price of zero says so, unless something else stopped the plant too. */
    stops: { from: number; to: number; zeroPrice: boolean }[];
};

type OtherName = "trial" | (typeof OTHER_FIGURE)[keyof typeof OTHER_FIGURE];

const HOUR_MS = 3_600_000;

export function dayMoment(
    forecast: Forecast,
    now: number,
    regime: DisplayUnits["regime"],
): DayMoment {
    const today = plantDay(forecast.timezone, 0, new Date(now));
    const phase =
        forecast.date < today
            ? "past"
            : forecast.date === today
              ? "today"
              : "coming";
    const filing = forecast.kgup_eligible ?? regime !== "unlicensed";
    const gates =
        filing && phase !== "past" ? (forecast.plan_deadlines ?? null) : null;
    return {
        now,
        today,
        phase,
        filing,
        gates,
        due: gates !== null && now >= Date.parse(gates.plan),
    };
}

/** Sums and differences are taken in whole display steps, so what is read adds up. */
function displaySteps({ scale, hourly_decimals: decimals }: DisplayUnits) {
    const factor = 10 ** decimals;
    return {
        of: (mwh: number) =>
            Math.round(roundedEnergy(mwh, scale, decimals) * factor),
        toMwh: (steps: number) => steps / (factor * scale),
    };
}

type Steps = ReturnType<typeof displaySteps>;

/** A missing hour that counts leaves the day without a total. */
function dayTotal(
    hours: readonly DayHour[],
    valueOf: (hour: DayHour) => Energy | undefined,
    steps: Steps,
    counts: (hour: DayHour) => boolean = () => true,
): Energy {
    let total: Energy = null;
    for (const hour of hours) {
        const value = valueOf(hour);
        if (value != null) total = (total ?? 0) + steps.of(value);
        else if (counts(hour)) return null;
    }
    return total === null ? null : steps.toMwh(total);
}

/** The difference of the day over the hours both figures have. */
function dayDifference(
    hours: readonly DayHour[],
    index: number,
    steps: Steps,
): Pick<Against, "delta" | "shared"> {
    let total = 0;
    let compared = 0;
    for (const hour of hours) {
        const delta = hour.against[index]!.delta;
        if (delta == null) continue;
        total += steps.of(delta);
        compared += 1;
    }
    return {
        delta: compared ? steps.toMwh(total) : null,
        shared:
            compared && compared < hours.length
                ? { compared, total: hours.length }
                : null,
    };
}

/** From one market lot, and from a twentieth of what the inverters give in an hour. */
function largeFrom(inverterCapacityMw: number | null | undefined) {
    const micro = (mwh: number) => Math.round(mwh * 1_000_000);
    const least = inverterCapacityMw
        ? Math.max(micro(0.1), micro(inverterCapacityMw * 0.05))
        : Infinity;
    return (delta: number) => micro(Math.abs(delta)) >= least;
}

function measure(
    value: Energy,
    against: Energy,
    steps: Steps,
    large: ReturnType<typeof largeFrom>,
    open: boolean,
): HourMeasured {
    const delta =
        value != null && against != null
            ? steps.toMwh(steps.of(value) - steps.of(against))
            : null;
    const isLarge = delta != null && large(delta);
    return {
        value: against,
        delta,
        large: isLarge,
        act: isLarge && open,
    };
}

function stopsOver(
    hours: readonly DayHour[],
    outages: Forecast["day_outages"],
): DayView["stops"] {
    const full = (outages ?? [])
        .filter((outage) => outage.effect === "plant_stopped")
        .map((outage) => ({
            start: Date.parse(outage.starts_at),
            end: outage.ends_at ? Date.parse(outage.ends_at) : Infinity,
            lowPrice: outage.low_price,
        }));
    const stops: DayView["stops"] = [];
    hours.forEach((hour, index) => {
        const over = full.filter(
            ({ start, end }) => start < hour.endMs && end > hour.startMs,
        );
        if (!over.length) return;
        const zeroPrice =
            !!hour.zeroPrice && over.every(({ lowPrice }) => lowPrice);
        const last = stops.at(-1);
        if (last?.to === index && last.zeroPrice === zeroPrice)
            last.to = index + 1;
        else stops.push({ from: index, to: index + 1, zeroPrice });
    });
    return stops;
}

/** A day whose output is known: the output is the bar, the KGÜP the line. */
function producedDay(
    forecast: Forecast,
    moment: DayMoment,
    day: ComparisonDayData,
    intervalMinutes: number,
    units: DisplayUnits,
): DayView {
    const steps = displaySteps(units);
    const large = largeFrom(forecast.inverter_capacity_mw);
    const quarterly = intervalMinutes === 15;
    const grouped: { hour: ComparisonInterval; quarters?: DayQuarter[] }[] =
        quarterly
            ? comparedQuarterHours(day, forecast.timezone).map(
                  ({ hour, quarters }) => ({
                      hour,
                      quarters: quarters.map((quarter) => ({
                          start: quarter.start,
                          end: quarter.end,
                          value: quarter.actual_energy_mwh,
                          forecast: quarter.forecast_energy_mwh,
                      })),
                  }),
              )
            : day.hours.map((hour) => ({ hour }));
    const confirmed =
        forecast.reference?.kind === "confirmed"
            ? new Map(
                  forecast.reference.hours.map((row) => [
                      Date.parse(row.start),
                      row.energy_mwh ?? null,
                  ]),
              )
            : null;
    const planOf = (hour: ComparisonInterval) =>
        confirmed
            ? (confirmed.get(Date.parse(hour.start)) ?? null)
            : hour.planned_energy_mwh;
    const hasPlan =
        moment.filing && grouped.some(({ hour }) => planOf(hour) != null);
    const hasForecast = grouped.some(
        ({ hour }) => hour.forecast_energy_mwh != null,
    );
    const kinds: Pick<Against, "kind" | "line">[] = [
        ...(hasPlan
            ? [
                  {
                      kind: confirmed
                          ? ("confirmed" as const)
                          : ("published" as const),
                      line: "solid" as const,
                  },
              ]
            : []),
        ...(hasForecast
            ? [
                  {
                      kind: "forecast" as const,
                      line: hasPlan ? null : ("dashed" as const),
                  },
              ]
            : []),
    ];
    const hours = grouped.map(({ hour, quarters }): DayHour => {
        const value = hour.actual_energy_mwh;
        return {
            start: hour.start,
            end: hour.end,
            startMs: Date.parse(hour.start),
            endMs: Date.parse(hour.end),
            value,
            bar: {
                kind: "output",
                value,
                provisional: hour.provisional_production,
            },
            against: kinds.map(({ kind }) =>
                measure(
                    value,
                    kind === "forecast"
                        ? hour.forecast_energy_mwh
                        : planOf(hour),
                    steps,
                    large,
                    false,
                ),
            ),
            closed: false,
            quarters,
            outage: saysOutage(hour),
            curtailed: hour.curtailed,
            zeroPrice: hour.zero_price,
        };
    });
    return {
        primary: "output",
        phase: "past",
        calculatedAfterwards: day.forecast_calculated_afterwards,
        total: dayTotal(hours, (hour) => hour.value, steps),
        noDaylight: false,
        against: kinds.map((series, index) => ({
            ...series,
            value: dayTotal(hours, (hour) => hour.against[index]!.value, steps),
            ...dayDifference(hours, index, steps),
        })),
        same: null,
        other: null,
        hours,
        firstOpen: null,
        largest: null,
        stops: stopsOver(hours, forecast.day_outages),
    };
}

type ForecastHour = Pick<
    DayHour,
    "start" | "end" | "value" | "power" | "other" | "otherPower" | "quarters"
>;

const quarterOf = (row: ForecastInterval): DayQuarter => ({
    start: row.start,
    end: row.end,
    value: row.energy_mwh ?? null,
    power: row.mean_power_mw,
    other: row.other_energy_mwh,
    otherPower: row.other_mean_power_mw,
});

function forecastHoursOf(
    forecast: Forecast,
    figure: Pick<
        RetrospectiveValue,
        "start" | "end" | "intervals" | "resolution_minutes"
    >,
    issued: boolean,
    kept: ReadonlySet<number>,
): ForecastHour[] {
    const sunny: ForecastInterval[] = figure.intervals ?? [];
    const rows = issued ? forecastIntervals(forecast) : sunny;
    if (figure.resolution_minutes !== 15)
        return chartIntervals(rows, sunny, kept).map(quarterOf);
    const day = { date: forecast.date, timezone: forecast.timezone };
    return quarterHourGroups(
        rows,
        issued ? day : { ...day, start: figure.start, end: figure.end },
        sunny,
        kept,
    ).map((group) => ({
        start: group.start,
        end: group.end,
        value: group.energy_mwh,
        other: group.other_energy_mwh,
        quarters: group.rows.map(quarterOf),
    }));
}

/** The reference and output of the hours, by their start. */
function besideForecast(
    forecast: Forecast,
    moment: DayMoment,
    issued: boolean,
) {
    const reference =
        issued && moment.due && forecast.provisional_record_days == null
            ? (forecast.reference ?? null)
            : null;
    return {
        reference,
        measuredBy: new Map(
            reference?.hours.map((row) => [
                Date.parse(row.start),
                row.energy_mwh ?? null,
            ]),
        ),
        produced: new Map(
            moment.phase === "today"
                ? forecast.actual_hours?.map((row) => [
                      Date.parse(row.start),
                      row,
                  ])
                : [],
        ),
    };
}

/** The open hour that moved most against the reference. */
function largestMove(hours: readonly DayHour[]): DayView["largest"] {
    let largest: DayView["largest"] = null;
    for (const { start, closed, against } of hours) {
        const delta = against[0]?.delta;
        if (closed || !delta) continue;
        if (!largest || Math.abs(delta) > Math.abs(largest.delta))
            largest = { start, delta };
    }
    return largest;
}

/** A day ahead, or one whose output is not known yet: the forecast is the bar. */
function forecastDay(
    forecast: Forecast,
    moment: DayMoment,
    plan: PlanColumn,
    trial: boolean,
    units: DisplayUnits,
): DayView | null {
    const shown = shownDay(forecast);
    if (shown.kind === "none") return null;
    const issued = shown.kind === "issued";
    const figure = issued ? shown.result : shown.value;
    const acted = issued ? forecastResult(forecast)! : figure;
    const { partial, noDaylight } = dayFigure(acted);
    const steps = displaySteps(units);
    const large = largeFrom(forecast.inverter_capacity_mw);
    const { reference, measuredBy, produced } = besideForecast(
        forecast,
        moment,
        issued,
    );
    const missing = new Set(
        plan.kind === "missing"
            ? plan.slots.map((slot) => Date.parse(slot.start))
            : [],
    );
    const isLit = (row: { start: string; end: string }) =>
        daylightIntervals([row], figure.daylight).length > 0;
    // Keep each daylight hour one of the figures lacks, and a filing outside daylight: it may be an hour shift.
    const kept = new Set(missing);
    for (const [start, energy] of measuredBy) {
        const row = {
            start: new Date(start).toISOString(),
            end: new Date(start + HOUR_MS).toISOString(),
        };
        if (energy == null ? isLit(row) : energy > 0) kept.add(start);
    }
    const zeroPrices = new Set(forecast.zero_price_hours?.map(Date.parse));
    const { gates, now } = moment;
    const closedThrough = gates
        ? now + gates.revision_minutes * 60_000
        : -Infinity;
    const lit = new Set<number>();
    const hours = forecastHoursOf(forecast, figure, issued, kept).map(
        ({ value, other, quarters, ...row }): DayHour => {
            const startMs = Date.parse(row.start);
            const endMs = Date.parse(row.end);
            const gap =
                missing.has(startMs) && (trial || value == null)
                    ? trial
                        ? "trial"
                        : "forecast"
                    : undefined;
            const closed = startMs <= closedThrough;
            const output = endMs <= now ? produced.get(startMs) : undefined;
            if (isLit(row)) lit.add(startMs);
            return {
                ...row,
                startMs,
                endMs,
                value,
                bar: output
                    ? {
                          kind: "output",
                          value: output.energy_mwh,
                          provisional: output.provisional,
                      }
                    : { kind: "forecast", value, provisional: false },
                other: gap === "trial" ? null : other,
                against: reference
                    ? [
                          measure(
                              value,
                              measuredBy.get(startMs) ?? null,
                              steps,
                              large,
                              !closed,
                          ),
                      ]
                    : [],
                closed,
                gap,
                quarters,
                zeroPrice: zeroPrices.has(startMs),
            };
        },
    );
    // As in the email and Excel, a forecast's total is that of its daylight hours; the server says
    // whether it is complete.
    const forecastTotal = (
        figure: Parameters<typeof dayFigure>[0],
        valueOf: (hour: DayHour) => Energy | undefined,
    ) => {
        const { partial, noDaylight, energy } = dayFigure(figure);
        return partial || noDaylight
            ? null
            : (dayTotal(
                  hours.filter((hour) => lit.has(hour.startMs)),
                  valueOf,
                  steps,
                  () => false,
              ) ??
                  energy ??
                  null);
    };
    const same =
        reference !== null &&
        !partial &&
        hours.every(({ against: [cell] }) => cell!.delta === 0) &&
        hours.some(
            (hour) =>
                lit.has(hour.startMs) || hour.value || hour.against[0]!.value,
        );
    const firstOpen = hours.findIndex((hour) => !hour.closed);
    const other = issued ? forecast.other_figure : null;
    return {
        primary: "forecast",
        phase: moment.phase,
        calculatedAfterwards: !issued,
        total: forecastTotal(acted, (hour) => hour.value),
        noDaylight,
        against:
            reference && !same
                ? [
                      {
                          kind: reference.kind,
                          line:
                              reference.kind === "kgup_forecast"
                                  ? "dashed"
                                  : "solid",
                          value: dayTotal(
                              hours,
                              (hour) => hour.against[0]!.value,
                              steps,
                              (hour) => lit.has(hour.startMs),
                          ),
                          ...dayDifference(hours, 0, steps),
                      },
                  ]
                : [],
        same: same ? reference.kind : null,
        other: other
            ? {
                  name: trial ? "trial" : OTHER_FIGURE[other.assumption],
                  total: forecastTotal(other.result, (hour) => hour.other),
              }
            : null,
        hours: same ? hours.map((hour) => ({ ...hour, against: [] })) : hours,
        firstOpen: firstOpen > 0 ? firstOpen : null,
        largest: same ? null : largestMove(hours),
        stops: stopsOver(hours, forecast.day_outages),
    };
}

/** The one view of a day: total, chart, table, jump link, copy button and notes all read it. */
export function dayView(
    forecast: Forecast,
    moment: DayMoment,
    {
        plan,
        trial,
        units,
        produced,
    }: {
        plan: PlanColumn;
        trial: boolean;
        units: DisplayUnits;
        produced: { day: ComparisonDayData; intervalMinutes: number } | null;
    },
): DayView | null {
    return moment.phase === "past" &&
        produced?.day.hours.some((hour) => hour.actual_energy_mwh != null)
        ? producedDay(
              forecast,
              moment,
              produced.day,
              produced.intervalMinutes,
              units,
          )
        : forecastDay(forecast, moment, plan, trial, units);
}
