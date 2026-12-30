"use client";
import { useLocale } from "next-intl";
import { formatDay } from "@/lib/format/time";

/** Valid YYYY-MM-DD calendar day from a date or datetime-local value, without device timezone conversion. */
export function validIsoCalendarDay(
    value: string | number | null | undefined,
): string | null {
    if (typeof value !== "string") return null;
    const match = /^(\d{4}-\d{2}-\d{2})(?:$|T)/.exec(value);
    if (!match) return null;
    const day = match[1]!;
    const utc = new Date(`${day}T00:00:00Z`);
    return Number.isFinite(utc.getTime()) &&
        utc.toISOString().slice(0, 10) === day
        ? day
        : null;
}

export function useDateEcho(
    value: string | number | null | undefined,
): string | null {
    const locale = useLocale();
    const day = validIsoCalendarDay(value);
    return day ? formatDay(locale, day, "long") : null;
}
