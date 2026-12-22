"use client";
import type { useTranslations } from "next-intl";
import { useState, type Ref } from "react";
import { DisplayError } from "@/lib/api/errors";
import { fromPlantInput, instant, toPlantInput } from "@/lib/format/time";
import { Field, formText } from "@/ui/form";

export type Translate = ReturnType<typeof useTranslations<"Outages">>;
// A day field carries the API's name too, so a refusal of `starts_at` or `ends_at` lands on the control shown.
export type OutageTimeName = "starts_at" | "ends_at";

export function startOfCurrentMinute(): number {
    const millisecondsPerMinute = 60_000;
    return (
        Math.floor(Date.now() / millisecondsPerMinute) * millisecondsPerMinute
    );
}

function originalInstantName(name: OutageTimeName) {
    return `${name}_original_instant`;
}

export function OutageTimeField({
    ref,
    label,
    name,
    timezone,
    filledFrom,
    required,
    onEdit,
}: {
    ref?: Ref<HTMLInputElement>;
    label: string;
    name: OutageTimeName;
    timezone: string;
    filledFrom: string | number | null | undefined;
    required?: boolean;
    onEdit?: (value: string) => void;
}) {
    const [original] = useState(() => instant(filledFrom)?.toISOString() ?? "");
    return (
        <>
            <Field
                ref={ref}
                label={label}
                name={name}
                type="datetime-local"
                defaultValue={toPlantInput(original, timezone)}
                required={required}
                onChange={
                    onEdit && ((event) => onEdit(event.currentTarget.value))
                }
            />
            <input
                type="hidden"
                name={originalInstantName(name)}
                defaultValue={original}
            />
        </>
    );
}

export function plantInstant(
    data: FormData,
    name: OutageTimeName,
    timezone: string,
    t: Translate,
    { ahead = false }: { ahead?: boolean } = {},
): string | null {
    const value = formText(data, name);
    if (!value) return null;
    const original = formText(data, originalInstantName(name));
    const instant =
        value === toPlantInput(original, timezone)
            ? original
            : fromPlantInput(value, timezone);
    if (!instant) throw new DisplayError(t("nonexistentTime"));
    if (!ahead && Date.parse(instant) > Date.now())
        throw new DisplayError(t("invalidTime"));
    return instant;
}
