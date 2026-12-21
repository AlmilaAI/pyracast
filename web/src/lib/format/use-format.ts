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
    formatPanelPower,
    formatPercent,
    formatRecorded,
    formatRecordedQuantity,
    formatRecordedQuantityScaled,
    formatRecordedScaled,
    formatSigned,
    formatSignedHourly,
    formatSignedSummary,
    formatSummary,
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
    formatPlantClock,
    formatPlantTime,
    formatShortDate,
    formatShortDay,
    formatShortTime,
    formatTime,
    formatUpdateTime,
    formatZonedClock,
    formatZonedTime,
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
            arrayPower: (
                value: unknown,
                units: HourlyPolicy & { dc_power: string },
            ) => formatArrayPower(locale, value, units),
            summary: (value: unknown, units: SummaryPolicy) =>
                formatSummary(locale, value, units),
            hourly: (value: unknown, units: HourlyPolicy) =>
                formatHourly(locale, value, units),
            hourlyQuantity: (
                value: unknown,
                units: HourlyPolicy & { energy: string },
            ) => formatHourlyQuantity(locale, value, units),
            signed: (value: unknown, digits: number) =>
                formatSigned(locale, value, digits),
            signedSummary: (value: unknown, units: SummaryPolicy) =>
                formatSignedSummary(locale, value, units),
            signedHourly: (value: unknown, units: HourlyPolicy) =>
                formatSignedHourly(locale, value, units),
            percent: (fraction: unknown, digits?: number) =>
                formatPercent(locale, fraction, digits),
            day: (day: string) => formatDay(locale, day),
            longDay: (day: string) => formatDay(locale, day, "long"),
            shortDay: (day: string, referenceDay: string) =>
                formatShortDay(locale, day, referenceDay),
            date: (value: Instant, timeZone: string) =>
                formatDate(locale, value, timeZone),
            clock: (value: Instant, timeZone: string) =>
                formatClock(value, timeZone),
            time: (value: Instant, timeZone: string) =>
                formatTime(locale, value, timeZone),
            updateTime: (value: Instant, timeZone: string, today?: string) =>
                formatUpdateTime(locale, value, timeZone, today),
            zonedTime: (value: Instant, timeZone: string) =>
                formatZonedTime(locale, value, timeZone),
            zonedClock: (value: Instant, timeZone: string) =>
                formatZonedClock(value, timeZone),
            plantTime: (value: Instant, timeZone: string) =>
                formatPlantTime(locale, value, timeZone),
            plantClock: (value: Instant, timeZone: string) =>
                formatPlantClock(value, timeZone),
            // Workspace and account events are read in the device's own clock without repeating its offset.
            deviceTime: (value: Instant) =>
                formatTime(locale, value, deviceZone()),
            deviceDate: (value: Instant) =>
                formatDate(locale, value, deviceZone(), "long"),
            deviceShortDate: (value: Instant) =>
                formatShortDate(locale, value, deviceZone()),
            deviceShortTime: (value: Instant) =>
                formatShortTime(locale, value, deviceZone()),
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
