"use client";
import { useTranslations } from "next-intl";
import { useState } from "react";
import { DisplayError } from "@/lib/api/errors";
import { fromPlantInput, plantDay, toPlantInput } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { serverTrim } from "@/lib/idempotency";
import { clockPeriods } from "@/lib/outages";
import type { components } from "@/lib/schema";
import { Field, Select, TextAreaField, formText } from "@/ui/form";
import { useLabel } from "@/ui/vocabulary";
import type { Outage, Period } from "./model";
import styles from "./outage-editor.module.css";

type Schemas = components["schemas"];
type Reason = Schemas["IncidentKindEnum"];
type Draft = { starts: string; ends: string };

const PLANNED_REASONS = [
    "maintenance",
    "grid",
    "price",
    "other",
] as const satisfies readonly Reason[];
const PLANNING_DAYS = 14;
const MOST_PERIODS = 12;
const WHOLE_HOUR = "3600";

const hourInput = (value: string | number, timezone: string) =>
    `${toPlantInput(value, timezone).slice(0, 13)}:00`;

function hourLater(value: string, timezone: string): string {
    const at = fromPlantInput(value, timezone);
    return at ? hourInput(Date.parse(at) + 3_600_000, timezone) : "";
}

export function PlanFields({
    outage,
    timezone,
    several,
    stopHours = [],
}: {
    outage?: Outage;
    timezone: string;
    several: boolean;
    // The zero-price hours the form starts with.
    stopHours?: Period[];
}) {
    const t = useTranslations("Outages");
    const label = useLabel();
    const format = useFormat();
    const [periods, setPeriods] = useState<Draft[]>(() =>
        (stopHours.length
            ? stopHours.slice(0, several ? MOST_PERIODS : 1)
            : [outage]
        ).map((period) => ({
            starts: toPlantInput(period?.starts_at, timezone),
            ends: toPlantInput(period?.ends_at, timezone),
        })),
    );
    const [bounds] = useState(() => ({
        min: hourInput(Date.now(), timezone),
        max: `${plantDay(timezone, PLANNING_DAYS + 1)}T00:00`,
    }));
    const change = (changed: number, next: Partial<Draft>) =>
        setPeriods((current) =>
            current.map((period, index) =>
                index === changed ? { ...period, ...next } : period,
            ),
        );
    const last = periods[periods.length - 1];
    const next = last?.ends ? hourLater(last.ends, timezone) : "";
    const reasons: readonly Reason[] =
        outage && !PLANNED_REASONS.some((reason) => reason === outage.kind)
            ? [outage.kind, ...PLANNED_REASONS]
            : PLANNED_REASONS;
    return (
        <>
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
            {periods.map((period, index) => (
                <div className={`form-grid ${styles.period}`} key={index}>
                    <Field
                        label={t("startedAt")}
                        name={index ? `starts_at_${index}` : "starts_at"}
                        type="datetime-local"
                        step={WHOLE_HOUR}
                        {...bounds}
                        value={period.starts}
                        onChange={(event) => {
                            const starts = event.currentTarget.value;
                            change(index, {
                                starts,
                                // The end follows the start, so the day is entered once.
                                ...(period.ends > starts
                                    ? {}
                                    : { ends: hourLater(starts, timezone) }),
                            });
                        }}
                        required
                    />
                    <Field
                        label={t("resolvedAt")}
                        name={index ? `ends_at_${index}` : "ends_at"}
                        type="datetime-local"
                        step={WHOLE_HOUR}
                        {...bounds}
                        value={period.ends}
                        onChange={(event) =>
                            change(index, {
                                ends: event.currentTarget.value,
                            })
                        }
                        required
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
                    {next && periods.length < MOST_PERIODS && (
                        <button
                            className="button secondary"
                            type="button"
                            onClick={() =>
                                setPeriods([
                                    ...periods,
                                    {
                                        starts: next,
                                        ends: hourLater(next, timezone),
                                    },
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
    const at = (name: string, saved?: string | null) => {
        const value = formText(data, name);
        // Only the saved instant tells which of two repeated hours is meant.
        if (saved && value === toPlantInput(saved, timezone)) return saved;
        const moment = fromPlantInput(value, timezone);
        if (!moment) throw new DisplayError(t("nonexistentTime"));
        return moment;
    };
    const suffixes = [...data.keys()]
        .filter((name) => name.startsWith("starts_at"))
        .map((name) => name.slice("starts_at".length));
    const periods = suffixes.map((suffix) => ({
        starts_at: at(`starts_at${suffix}`, outage?.starts_at),
        ends_at: at(`ends_at${suffix}`, outage?.ends_at),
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
            effect: "plant_stopped",
            stations_out: [],
            available_dc_mw: null,
        },
        further,
    };
}
