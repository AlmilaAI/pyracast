"use client";
import { useTranslations } from "next-intl";
import { useId, useState } from "react";
import { DisplayError } from "@/lib/api/errors";
import {
    formatClock,
    instant,
    plantInstants,
    toPlantInput,
    zoneLabel,
} from "@/lib/format/time";
import { isAhead } from "@/lib/outage-days";
import { Field, formText } from "@/ui/form";

export type Translate = ReturnType<typeof useTranslations<"Outages">>;
// A day field carries the API's name too, so a refusal of `starts_at` or `ends_at` lands on the control shown.
type OutageTimeName = "starts_at" | "ends_at";
// A plan may hold several periods; the names of the further ones carry their place.
export type PeriodFieldName = OutageTimeName | `${OutageTimeName}_${number}`;

export function startOfCurrentMinute(): number {
    const millisecondsPerMinute = 60_000;
    return (
        Math.floor(Date.now() / millisecondsPerMinute) * millisecondsPerMinute
    );
}

function originalInstantName(name: PeriodFieldName) {
    return `${name}_original_instant`;
}

function occurrenceName(name: PeriodFieldName) {
    return `${name}_occurrence`;
}

export function OutageTimeField({
    label,
    name,
    timezone,
    value,
    original,
    hint,
    required,
    after,
    pastOnly,
    onEdit,
}: {
    label: string;
    name: PeriodFieldName;
    timezone: string;
    value: string;
    // The instant shown until it is edited: the clock alone does not tell its seconds, nor which repeated hour is meant.
    original: string;
    hint?: string;
    required?: boolean;
    after?: string;
    pastOnly?: boolean;
    onEdit: (value: string) => void;
}) {
    const t = useTranslations("Outages");
    const occurrenceId = useId();
    const choices = plantInstants(value, timezone);
    const repeated = choices.length > 1;
    const [picked, setPicked] = useState<{
        forValue: string;
        instant: string;
    } | null>(null);
    const originalMinute = original
        ? Math.floor(Date.parse(original) / 60_000)
        : Number.NaN;
    const defaultChoice = repeated
        ? (choices.find(
              (item) =>
                  Math.floor(Date.parse(item) / 60_000) === originalMinute,
          ) ??
          choices.find(
              (item) =>
                  (!after || Date.parse(item) > Date.parse(after)) &&
                  (!pastOnly || !isAhead(item)),
          ) ??
          choices[0]!)
        : "";
    const chosen =
        repeated &&
        picked?.forValue === value &&
        choices.includes(picked.instant)
            ? picked.instant
            : defaultChoice;
    return (
        <>
            <Field
                label={label}
                name={name}
                type="datetime-local"
                value={value}
                hint={hint}
                required={required}
                onChange={(event) => onEdit(event.currentTarget.value)}
            />
            {repeated && (
                <div className="field">
                    <label htmlFor={occurrenceId}>{t("repeatedHour")}</label>
                    <select
                        id={occurrenceId}
                        name={occurrenceName(name)}
                        value={chosen}
                        onChange={(event) =>
                            setPicked({
                                forValue: value,
                                instant: event.currentTarget.value,
                            })
                        }
                    >
                        {choices.map((item) => (
                            <option key={item} value={item}>
                                {`${formatClock(item, timezone)} (${zoneLabel(timezone, new Date(item))})`}
                            </option>
                        ))}
                    </select>
                </div>
            )}
            <input
                type="hidden"
                name={originalInstantName(name)}
                value={
                    value === toPlantInput(original, timezone) ? original : ""
                }
            />
        </>
    );
}

export function PastTimeField({
    label,
    timezone,
    filledFrom,
    after,
}: {
    label: string;
    timezone: string;
    filledFrom: string | number;
    after?: string;
}) {
    const [original] = useState(() => instant(filledFrom)?.toISOString() ?? "");
    const [value, setValue] = useState(() => toPlantInput(original, timezone));
    return (
        <OutageTimeField
            label={label}
            name="ends_at"
            timezone={timezone}
            value={value}
            original={original}
            after={after}
            pastOnly
            onEdit={setValue}
            required
        />
    );
}

export function plantInstant(
    data: FormData,
    name: PeriodFieldName,
    timezone: string,
    t: Translate,
): string | null {
    const value = formText(data, name);
    if (!value) return null;
    const candidates = plantInstants(value, timezone);
    const chosen = formText(data, occurrenceName(name));
    const kept = formText(data, originalInstantName(name));
    if (
        kept &&
        value === toPlantInput(kept, timezone) &&
        (!chosen ||
            Math.floor(Date.parse(kept) / 60_000) ===
                Math.floor(Date.parse(chosen) / 60_000))
    )
        return kept;
    if (chosen && candidates.includes(chosen)) return chosen;
    const resolved = candidates[0] ?? null;
    if (!resolved) throw new DisplayError(t("nonexistentTime"));
    return resolved;
}

export function pastInstant(
    data: FormData,
    timezone: string,
    t: Translate,
): string | null {
    const resolved = plantInstant(data, "ends_at", timezone, t);
    if (resolved && isAhead(resolved)) throw new DisplayError(t("invalidTime"));
    return resolved;
}
