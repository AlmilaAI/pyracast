"use client";
import type { useTranslations } from "next-intl";
import { useState } from "react";
import { DisplayError } from "@/lib/api/errors";
import { fromPlantInput, instant, toPlantInput } from "@/lib/format/time";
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

export function OutageTimeField({
    label,
    name,
    timezone,
    value,
    original,
    hint,
    required,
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
    onEdit: (value: string) => void;
}) {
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
}: {
    label: string;
    timezone: string;
    filledFrom: string | number;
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
    const instant =
        formText(data, originalInstantName(name)) ||
        fromPlantInput(value, timezone);
    if (!instant) throw new DisplayError(t("nonexistentTime"));
    return instant;
}

export function pastInstant(
    data: FormData,
    timezone: string,
    t: Translate,
): string | null {
    const instant = plantInstant(data, "ends_at", timezone, t);
    if (instant && isAhead(instant)) throw new DisplayError(t("invalidTime"));
    return instant;
}
