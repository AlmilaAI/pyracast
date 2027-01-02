"use client";
import { useLocale } from "next-intl";
import { useMemo } from "react";
import {
    formatArrayPower,
    formatComputed,
    formatEditableDecimal,
    formatEditableHourly,
    formatHourly,
    formatHourlyQuantity,
    formatMeasuredPower,
    formatPanelPower,
    formatPercent,
    formatPlantSize,
    formatRecorded,
    formatRecordedQuantity,
    formatRecordedQuantityScaled,
    formatRecordedScaled,
    formatSigned,
    formatSignedHourly,
    formatSummary,
    formatSummaryQuantity,
    type HourlyPolicy,
    type SummaryPolicy,
    type UnitScale,
} from "./number";
import {
    daysZoneDiffers,
    daysZoneLabel,
    deviceZone,
    formatClock,
    formatDate,
    formatDay,
    formatPeriod,
    formatPlantClock,
    formatOnDay,
    formatShortDay,
    formatTime,
    formatUpdateTime,
    formatWeekdayDay,
    formatZonedClock,
    intervalClock,
    zoneLabel,
    type Instant,
    type IntervalBounds,
    type PlantDays,
} from "./time";

export function useFormat() {
    const locale = useLocale();
    return useMemo(
        () => ({
            recorded: (value: unknown) => formatRecorded(locale, value),
            recordedQuantity: (value: unknown, unit: string) =>
                formatRecordedQuantity(locale, value, unit),
            recordedScaled: (value: unknown, scale: UnitScale) =>
                formatRecordedScaled(locale, value, scale),
            recordedQuantityScaled: (
                value: unknown,
                unit: string,
                scale: UnitScale,
            ) => formatRecordedQuantityScaled(locale, value, unit, scale),
            editableDecimal: (value: number | null | undefined) =>
                formatEditableDecimal(locale, value),
            editableHourly: (value: number, units: HourlyPolicy) =>
                formatEditableHourly(locale, value, units),
            computed: (value: unknown) => formatComputed(locale, value),
            panelPower: (
                value: number,
                units: SummaryPolicy & { dc_power: string },
            ) => formatPanelPower(locale, value, units),
            measuredPower: (
                valueMw: number,
                units: { scale: UnitScale; power: string },
            ) => formatMeasuredPower(locale, valueMw, units),
            plantSize: (megawatts: number) =>
                formatPlantSize(locale, megawatts),
            arrayPower: (
                value: unknown,
                units: HourlyPolicy & { dc_power: string },
            ) => formatArrayPower(locale, value, units),
            summary: (value: unknown, units: SummaryPolicy) =>
                formatSummary(locale, value, units),
            summaryQuantity: (
                value: unknown,
                units: SummaryPolicy & { energy: string },
            ) => formatSummaryQuantity(locale, value, units),
            hourly: (value: unknown, units: HourlyPolicy) =>
                formatHourly(locale, value, units),
            hourlyQuantity: (
                value: unknown,
                units: HourlyPolicy & { energy: string },
            ) => formatHourlyQuantity(locale, value, units),
            signed: (value: unknown, digits: number) =>
                formatSigned(locale, value, digits),
            signedHourly: (value: unknown, units: HourlyPolicy) =>
                formatSignedHourly(locale, value, units),
            percent: (
                fraction: unknown,
                maximumDigits?: number,
                minimumDigits?: number,
            ) => formatPercent(locale, fraction, maximumDigits, minimumDigits),
            day: (day: string) => formatDay(locale, day),
            longDay: (day: string) => formatDay(locale, day, "long"),
            weekdayDay: (day: string, referenceDay?: string) =>
                formatWeekdayDay(locale, day, referenceDay),
            shortDay: (
                day: string,
                referenceDay: string,
                month?: "short" | "long",
            ) => formatShortDay(locale, day, referenceDay, month),
            onDay: (day: string) => formatOnDay(locale, day),
            date: (value: Instant, timeZone: string) =>
                formatDate(locale, value, timeZone),
            clock: (value: Instant, timeZone: string) =>
                formatClock(value, timeZone),
            time: (value: Instant, timeZone: string) =>
                formatTime(locale, value, timeZone),
            period: (start: Instant, end: Instant, timeZone: string) =>
                formatPeriod(locale, start, end, timeZone),
            updateTime: (value: Instant, timeZone: string, today?: string) =>
                formatUpdateTime(locale, value, timeZone, today),
            zonedClock: (value: Instant, timeZone: string) =>
                formatZonedClock(value, timeZone),
            plantClock: (value: Instant, timeZone: string) =>
                formatPlantClock(value, timeZone),
            // Workspace and account events are read in the device's own clock without repeating its offset.
            deviceTime: (value: Instant) =>
                formatTime(locale, value, deviceZone()),
            zone: (timeZone: string, days?: PlantDays) =>
                days ? daysZoneLabel(timeZone, days) : zoneLabel(timeZone),
            zoneDiffers: (timeZone: string, days?: PlantDays) =>
                daysZoneDiffers(timeZone, deviceZone(), days),
            intervals: (
                timeZone: string,
                intervals: Iterable<IntervalBounds>,
            ) => intervalClock(timeZone, intervals),
        }),
        [locale],
    );
}
