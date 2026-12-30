"use client";
import { useLocale } from "next-intl";
import { formatDay } from "@/lib/format/time";

/** Valid YYYY-MM-DD calendar day from a date or datetime-local value, without device timezone conversion. */
export function validIsoCalendarDay(
    value: string | number | null | undefined,
): string | null {
    if (typeof value !== "string") return null;
    const match = /^(\d{4})-(\d{2})-(\d{2})(?:$|T)/.exec(value);
    if (!match) return null;
    const year = Number(match[1]);
    const month = Number(match[2]);
    const day = Number(match[3]);
    if (month < 1 || month > 12 || day < 1 || day > 31) return null;
    const utc = new Date(Date.UTC(year, month - 1, day));
    if (
        utc.getUTCFullYear() !== year ||
        utc.getUTCMonth() !== month - 1 ||
        utc.getUTCDate() !== day
    ) {
        return null;
    }
    return `${match[1]}-${match[2]}-${match[3]}`;
}

export function useDateEcho(
    value: string | number | null | undefined,
): string | null {
    const locale = useLocale();
    const day = validIsoCalendarDay(value);
    return day ? formatDay(locale, day, "long") : null;
}
