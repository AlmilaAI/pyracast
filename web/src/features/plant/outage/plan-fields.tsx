"use client";
import { useTranslations } from "next-intl";
import { useState } from "react";
import { DisplayError } from "@/lib/api/errors";
import { fromPlantInput, plantDay, toPlantInput } from "@/lib/format/time";
import { serverTrim } from "@/lib/idempotency";
import type { components } from "@/lib/schema";
import { Field, Select, TextAreaField, formText } from "@/ui/form";
import { useLabel } from "@/ui/vocabulary";
import type { Outage } from "./model";
import styles from "./outage-editor.module.css";

type Schemas = components["schemas"];
type Reason = Schemas["IncidentKindEnum"];
type Period = { starts_at: string; ends_at: string };
type Draft = { id: number; starts: string; ends: string };

const PLANNED_REASONS = [
    "maintenance",
    "grid",
    "price",
    "other",
] as const satisfies readonly Reason[];
const PLANNING_DAYS = 14;
const MOST_PERIODS = 6;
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
}: {
    outage?: Outage;
    timezone: string;
    several: boolean;
}) {
    const t = useTranslations("Outages");
    const label = useLabel();
    const [periods, setPeriods] = useState<Draft[]>(() => [
        {
            id: 0,
            starts: toPlantInput(outage?.starts_at, timezone),
            ends: toPlantInput(outage?.ends_at, timezone),
        },
    ]);
    const [bounds] = useState(() => ({
        min: hourInput(Date.now(), timezone),
        max: `${plantDay(timezone, PLANNING_DAYS + 1)}T00:00`,
    }));
    const change = (id: number, next: Partial<Draft>) =>
        setPeriods((current) =>
            current.map((period) =>
                period.id === id ? { ...period, ...next } : period,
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
                defaultValue={outage?.kind ?? "maintenance"}
                required
            >
                {reasons.map((reason) => (
                    <option key={reason} value={reason}>
                        {label("IncidentKind", reason)}
                    </option>
                ))}
            </Select>
            {periods.map((period, index) => (
                <div className={`form-grid ${styles.period}`} key={period.id}>
                    <Field
                        label={t("startedAt")}
                        name={index ? `starts_at_${index}` : "starts_at"}
                        type="datetime-local"
                        step={WHOLE_HOUR}
                        {...bounds}
                        value={period.starts}
                        onChange={(event) => {
                            const starts = event.currentTarget.value;
                            change(period.id, {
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
                            change(period.id, {
                                ends: event.currentTarget.value,
                            })
                        }
                        required
                    />
                    {index > 0 && (
                        <button
                            className="button secondary"
                            type="button"
                            onClick={() =>
                                setPeriods((current) =>
                                    current.filter(
                                        ({ id }) => id !== period.id,
                                    ),
                                )
                            }
                        >
                            {t("removePeriod")}
                        </button>
                    )}
                </div>
            ))}
            {several && next && periods.length < MOST_PERIODS && (
                <div>
                    <button
                        className="button secondary"
                        type="button"
                        onClick={() =>
                            setPeriods((current) => [
                                ...current,
                                {
                                    id: (last?.id ?? 0) + 1,
                                    starts: next,
                                    ends: hourLater(next, timezone),
                                },
                            ])
                        }
                    >
                        {t("addPeriod")}
                    </button>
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
    const at = (name: string) => {
        const moment = fromPlantInput(formText(data, name), timezone);
        if (!moment) throw new DisplayError(t("nonexistentTime"));
        return moment;
    };
    const suffixes = [...data.keys()]
        .filter((name) => name.startsWith("starts_at"))
        .map((name) => name.slice("starts_at".length));
    const periods = suffixes.map((suffix) => ({
        starts_at: at(`starts_at${suffix}`),
        ends_at: at(`ends_at${suffix}`),
    }));
    if (
        periods.some(
            ({ starts_at, ends_at }) =>
                Date.parse(ends_at) <= Date.parse(starts_at),
        )
    )
        throw new DisplayError(t("resolutionAfterStart"));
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
