import { expect, test } from "@playwright/test";
import {
    MISSING,
    formatComputed,
    formatEditableStored,
    formatEnergyUnitEquivalent,
    formatHourly,
    formatPercent,
    formatPlantSize,
    formatRecorded,
    formatRecordedQuantity,
    formatRecordedQuantityScaled,
    formatRecordedScaled,
    formatSigned,
    formatSummary,
} from "../src/lib/format/number";
import {
    daysZoneDiffers,
    daysZoneLabel,
    formatClock,
    formatDate,
    formatDay,
    formatPeriod,
    formatOnDay,
    formatPlantClock,
    formatRestoreDeadline,
    formatShortDate,
    formatShortDay,
    formatShortPlantTime,
    formatShortTime,
    formatShortZonedTime,
    formatTime,
    formatWeekdayDay,
    formatZonedClock,
    fromPlantInput,
    intervalClock,
    localHourBounds,
    plantDay,
    plantTimestamp,
    toPlantInput,
    zoneDiffersFrom,
    zoneLabel,
} from "../src/lib/format/time";

const UNIT_SPACE = " ";

test("a recorded value shows every decimal it has with the language's separators", () => {
    expect(formatRecorded("en", 0.0004)).toBe("0.0004");
    expect(formatRecorded("tr", 0.0004)).toBe("0,0004");
    expect(formatRecorded("en", 1.234567)).toBe("1.234567");
    expect(formatRecorded("tr", 1.234567)).toBe("1,234567");
    expect(formatRecorded("en", 1284)).toBe("1,284");
    expect(formatRecorded("tr", 1284)).toBe("1.284");
    expect(formatRecorded("en", 1284.25)).toBe("1,284.25");
    expect(formatRecorded("tr", -1234567.891)).toBe("-1.234.567,891");
    expect(formatRecorded("en", 0)).toBe("0");
    expect(MISSING).toBe("—");
    for (const value of [null, undefined, Number.NaN, "5"]) {
        expect(formatRecorded("en", value)).toBe(MISSING);
        expect(formatRecorded("tr", value)).toBe(MISSING);
    }
});

test("a computed figure keeps up to three decimals and drops the sign of a zero", () => {
    expect(formatComputed("en", 1234.56789)).toBe("1,234.568");
    expect(formatComputed("tr", 1234.56789)).toBe("1.234,568");
    expect(formatComputed("en", 0.5)).toBe("0.5");
    expect(formatComputed("tr", -0.0001)).toBe("0");
    expect(formatComputed("en", null)).toBe(MISSING);
});

test("numbers format where the browser refuses the negative sign display", () => {
    const NumberFormat = Intl.NumberFormat;
    class OlderNumberFormat extends NumberFormat {
        constructor(
            locales?: Intl.LocalesArgument,
            options?: Intl.NumberFormatOptions,
        ) {
            if (options?.signDisplay === "negative")
                throw new RangeError("signDisplay");
            super(locales, options);
        }
    }
    Object.defineProperty(Intl, "NumberFormat", { value: OlderNumberFormat });
    const mwh = { scale: 1 as const, summary_decimals: 2, hourly_decimals: 3 };
    try {
        expect(formatSummary("en", 12.5, mwh)).toBe("12.50");
        expect(formatSummary("tr", -0.001, mwh)).toBe("0,00");
        expect(formatRecorded("tr", -1.5)).toBe("-1,5");
        expect(formatComputed("en", -0.0001)).toBe("0");
        expect(formatPercent("tr", -0.004)).toBe("%0");
        expect(formatSigned("en", -0.424, 2)).toBe("−0.42");
    } finally {
        Object.defineProperty(Intl, "NumberFormat", { value: NumberFormat });
    }
});

test("a summary is rounded by its display units and keeps zero apart from a missing value", () => {
    const mwh = { scale: 1 as const, summary_decimals: 2, hourly_decimals: 3 };
    const kwh = {
        scale: 1000 as const,
        summary_decimals: 0,
        hourly_decimals: 0,
    };
    const kwhSmall = {
        scale: 1000 as const,
        summary_decimals: 1,
        hourly_decimals: 1,
    };
    expect(formatSummary("en", 12.5, mwh)).toBe("12.50");
    expect(formatSummary("tr", 12.5, mwh)).toBe("12,50");
    expect(formatSummary("en", 1284.256, mwh)).toBe("1,284.26");
    expect(formatSummary("en", -3.456, mwh)).toBe("-3.46");
    expect(formatSummary("en", -0.001, mwh)).toBe("0.00");
    expect(formatSummary("tr", 0, mwh)).toBe("0,00");
    expect(formatSummary("en", null, mwh)).toBe(MISSING);
    expect(formatSummary("en", 3.4567, kwh)).toBe("3,457");
    expect(formatSummary("tr", 3.4567, kwh)).toBe("3.457");
    expect(formatSummary("en", 0.13684, kwhSmall)).toBe("136.8");
    expect(formatHourly("en", 0.6424, kwh)).toBe("642");
    expect(formatHourly("tr", 0.02436, kwhSmall)).toBe("24,4");
    expect(formatRecordedScaled("en", 0.8, 1000)).toBe("800");
    expect(formatRecordedQuantityScaled("en", 0.8, "kWp", 1000)).toBe(
        `800${UNIT_SPACE}kWp`,
    );
});

test("a percent is whole and stands where the language puts it", () => {
    expect(formatPercent("en", 0.123)).toBe("12%");
    expect(formatPercent("tr", 0.123)).toBe("%12");
    expect(formatPercent("en", 12.345)).toBe("1,235%");
    expect(formatPercent("tr", -0.25)).toBe("-%25");
    expect(formatPercent("en", -0.004)).toBe("0%");
    expect(formatPercent("tr", 0)).toBe("%0");
    expect(formatPercent("en", null)).toBe(MISSING);
});

test("a signed number shows its sign with a minus sign and no sign once it rounds to zero", () => {
    expect(formatSigned("en", 0.424, 2)).toBe("+0.42");
    expect(formatSigned("tr", -1.5, 2)).toBe("−1,50");
    expect(formatSigned("en", -1284.5, 2)).toBe("−1,284.50");
    expect(formatSigned("en", -0.001, 2)).toBe("0.00");
    expect(formatSigned("en", null, 2)).toBe(MISSING);
});

test("a plant list writes panel power in MWp from 1,000 kWp on and in kWp below it", () => {
    const sizes = [0.999, 0.999994, 0.999995, 1, 1.1, 14.61];
    expect(sizes.map((size) => formatPlantSize("en", size))).toEqual([
        "999\u00a0kWp",
        "999.99\u00a0kWp",
        "1\u00a0MWp",
        "1\u00a0MWp",
        "1.1\u00a0MWp",
        "14.61\u00a0MWp",
    ]);
    expect(sizes.map((size) => formatPlantSize("tr", size))).toEqual([
        "999\u00a0kWp",
        "999,99\u00a0kWp",
        "1\u00a0MWp",
        "1\u00a0MWp",
        "1,1\u00a0MWp",
        "14,61\u00a0MWp",
    ]);
});

test("a recorded quantity joins number and unit with a non-breaking space and a missing one has no unit", () => {
    expect(formatRecordedQuantity("en", 2.5, "MWh")).toBe(
        `2.5${UNIT_SPACE}MWh`,
    );
    expect(formatRecordedQuantity("tr", 1284.5, "MW")).toBe(
        `1.284,5${UNIT_SPACE}MW`,
    );
    expect(formatRecordedQuantity("en", 1.234567, "MWp")).toBe(
        `1.234567${UNIT_SPACE}MWp`,
    );
    expect(formatRecordedQuantity("tr", 0.0004, "MWh")).toBe(
        `0,0004${UNIT_SPACE}MWh`,
    );
    expect(formatRecordedQuantity("tr", 0, "MWp")).toBe(`0${UNIT_SPACE}MWp`);
    expect(formatRecordedQuantity("en", null, "MW")).toBe(MISSING);
});

test("a day reads with the short English or the full Turkish month", () => {
    expect(formatDay("en", "2026-11-26")).toBe("26 Nov 2026");
    expect(formatDay("tr", "2026-11-26")).toBe("26 Kasım 2026");
    expect(formatDay("en", "2026-09-01")).toBe("1 Sep 2026");
    expect(formatDay("tr", "2026-12-31")).toBe("31 Aralık 2026");
    expect(formatDay("en", "2027-01-01")).toBe("1 Jan 2027");
    expect(formatDay("en", "26.11.2026")).toBe(MISSING);
});

test("a short day omits the year in the same year and keeps it across a year boundary", () => {
    expect(formatShortDay("en", "2026-12-21", "2026-12-14")).toBe("21 Dec");
    expect(formatShortDay("tr", "2026-12-21", "2026-12-14")).toBe("21 Aralık");
    expect(formatShortDay("tr", "2026-12-07", "2026-12-22", "short")).toBe(
        "7 Ara",
    );
    expect(formatShortDay("en", "2027-01-04", "2026-12-28")).toBe("4 Jan 2027");
    expect(formatShortDay("tr", "2027-01-04", "2026-12-28")).toBe(
        "4 Ocak 2027",
    );
    expect(formatShortDay("en", "26.11.2026", "2026-12-14")).toBe(MISSING);
    expect(formatShortDay("en", "2026-12-21", "bad")).toBe(MISSING);
});

test("a day inside a Turkish sentence carries the ending of its month", () => {
    const days = Array.from(
        { length: 12 },
        (_, month) => `2026-${String(month + 1).padStart(2, "0")}-05`,
    );
    expect(days.map((day) => formatOnDay("tr", day))).toEqual([
        "5 Ocak'ta",
        "5 Şubat'ta",
        "5 Mart'ta",
        "5 Nisan'da",
        "5 Mayıs'ta",
        "5 Haziran'da",
        "5 Temmuz'da",
        "5 Ağustos'ta",
        "5 Eylül'de",
        "5 Ekim'de",
        "5 Kasım'da",
        "5 Aralık'ta",
    ]);
    expect(formatOnDay("en", "2026-11-10")).toBe("10 November");
    expect(formatOnDay("tr", "10.11.2026")).toBe(MISSING);
});

test("a weekday day pairs the weekday, day and full month for each language", () => {
    expect(formatWeekdayDay("tr", "2026-12-22")).toBe("22 Aralık Salı");
    expect(formatWeekdayDay("en", "2026-12-22")).toBe("Tuesday 22 December");
    expect(formatWeekdayDay("tr", "2026-12-18", "2026-12-21")).toBe(
        "18 Aralık Cuma",
    );
    expect(formatWeekdayDay("en", "2026-12-18", "2026-12-21")).toBe(
        "Friday 18 December",
    );
    expect(formatWeekdayDay("tr", "2025-12-18", "2026-12-21")).toBe(
        "18 Aralık 2025 Perşembe",
    );
    expect(formatWeekdayDay("en", "2025-12-18", "2026-12-21")).toBe(
        "Thursday 18 December 2025",
    );
    expect(formatWeekdayDay("en", "bad")).toBe(MISSING);
});

test("the date of an instant is the calendar date in the given zone", () => {
    const newYear = "2026-12-31T21:30:00Z";
    expect(formatDate("en", newYear, "UTC")).toBe("31 Dec 2026");
    expect(formatDate("tr", newYear, "Europe/Istanbul")).toBe("1 Ocak 2027");
    expect(formatDate("en", null, "UTC")).toBe(MISSING);
});

test("a clock has 24 hours in the given zone", () => {
    expect(formatClock("2026-01-07T21:00:00Z", "Europe/Istanbul")).toBe(
        "00:00",
    );
    expect(formatClock("2026-01-07T16:02:00Z", "UTC")).toBe("16:02");
    expect(formatClock("not a time", "UTC")).toBe(MISSING);
});

test("a time joins the date and the clock as the forecast email does", () => {
    expect(formatTime("en", "2026-11-26T13:02:00Z", "Europe/Istanbul")).toBe(
        "26 Nov 2026, 16:02",
    );
    expect(formatTime("tr", "2026-12-31T21:00:00Z", "Europe/Istanbul")).toBe(
        "1 Ocak 2027, 00:00",
    );
    expect(formatTime("en", new Date("2026-01-07T09:00:00Z"), "UTC")).toBe(
        "7 Jan 2026, 09:00",
    );
    expect(formatTime("en", undefined, "UTC")).toBe(MISSING);
});

test("a period names its day once unless it crosses midnight or a clock change", () => {
    const istanbul = "Europe/Istanbul";
    const morning = "2026-12-17T07:00:00Z";
    const period = (locale: string, start: string, end: string, zone: string) =>
        formatPeriod(locale, start, end, zone);
    expect(period("en", morning, "2026-12-17T11:00:00Z", istanbul)).toBe(
        "17 Dec 2026, 10:00–14:00",
    );
    expect(period("tr", morning, "2026-12-17T11:00:00Z", istanbul)).toBe(
        "17 Aralık 2026, 10:00–14:00",
    );
    expect(period("en", morning, "2026-12-17T21:00:00Z", istanbul)).toBe(
        "17 Dec 2026, 10:00 – 18 Dec 2026, 00:00",
    );
    expect(
        period(
            "tr",
            "2026-10-25T00:30:00Z",
            "2026-10-25T01:15:00Z",
            "Europe/Berlin",
        ),
    ).toBe("25 Ekim 2026, 02:30 (UTC+2) – 25 Ekim 2026, 02:15 (UTC+1)");
    expect(formatPeriod("en", morning, null, istanbul)).toBe(MISSING);
});

test("a zoned clock names the offset of its own instant", () => {
    expect(formatZonedClock("2026-10-25T00:30:00Z", "Europe/Berlin")).toBe(
        "02:30 (UTC+2)",
    );
    expect(formatZonedClock("2026-10-25T01:30:00Z", "Europe/Berlin")).toBe(
        "02:30 (UTC+1)",
    );
    expect(formatZonedClock(null, "UTC")).toBe(MISSING);
});

test("a zone label names the plant's offset from UTC at the given instant", () => {
    expect(zoneLabel("Europe/Istanbul", new Date("2026-01-07T09:00:00Z"))).toBe(
        "UTC+3",
    );
    expect(zoneLabel("Europe/Berlin", new Date("2026-07-07T09:00:00Z"))).toBe(
        "UTC+2",
    );
    expect(zoneLabel("Europe/Berlin", new Date("2026-01-07T09:00:00Z"))).toBe(
        "UTC+1",
    );
    expect(zoneLabel("Asia/Kolkata", new Date("2026-01-07T09:00:00Z"))).toBe(
        "UTC+5:30",
    );
    expect(
        zoneLabel("America/St_Johns", new Date("2026-01-07T09:00:00Z")),
    ).toBe("UTC-3:30");
    expect(zoneLabel("UTC", new Date("2026-01-07T09:00:00Z"))).toBe("UTC");
});

test("a plant day is the calendar date in the plant zone, shifted by whole days", () => {
    const now = new Date("2026-01-07T22:30:00Z");
    expect(plantDay("Europe/Istanbul", 0, now)).toBe("2026-01-08");
    expect(plantDay("UTC", 0, now)).toBe("2026-01-07");
    expect(plantDay("Europe/Istanbul", 1, now)).toBe("2026-01-09");
    expect(plantDay("Europe/Istanbul", -8, now)).toBe("2025-12-31");
});

test("interval times name the offset only when it changes inside the range", () => {
    const steady = intervalClock("Europe/Istanbul", [
        ["2026-01-07T09:00:00Z", "2026-01-07T10:00:00Z"],
    ]);
    expect(steady("2026-01-07T09:00:00Z")).toBe("12:00");
    expect(steady("2026-01-07T10:00:00Z")).toBe("13:00");
    const shift = intervalClock("Europe/Berlin", [
        ["2026-03-29T00:00:00Z", "2026-03-29T00:30:00Z"],
        ["2026-03-29T01:30:00Z", "2026-03-29T02:00:00Z"],
    ]);
    expect(shift("2026-03-29T00:00:00Z")).toBe("01:00 (UTC+1)");
    expect(shift("2026-03-29T01:30:00Z")).toBe("03:30 (UTC+2)");
});

test("interval times name the offset when only the end of the last interval lies after the change", () => {
    const clock = intervalClock("Europe/Berlin", [
        ["2026-10-24T23:30:00Z", "2026-10-25T00:30:00Z"],
        ["2026-10-25T00:30:00Z", "2026-10-25T01:30:00Z"],
    ]);
    expect(clock("2026-10-25T00:30:00Z")).toBe("02:30 (UTC+2)");
    expect(clock("2026-10-25T01:30:00Z")).toBe("02:30 (UTC+1)");
});

test("the times of a zone's intervals reuse the formatters built for its first time", () => {
    const DateTimeFormat = Intl.DateTimeFormat;
    let built = 0;
    const counted = new Proxy(DateTimeFormat, {
        construct(target, args: ConstructorParameters<typeof DateTimeFormat>) {
            built += 1;
            return new target(...args);
        },
    });
    const hour = (index: number) =>
        new Date(Date.UTC(2026, 6, 7, index)).toISOString();
    Object.defineProperty(Intl, "DateTimeFormat", { value: counted });
    try {
        const bounds = Array.from(
            { length: 24 },
            (_, index) => [hour(index), hour(index + 1)] as const,
        );
        const clock = intervalClock("Asia/Tokyo", bounds);
        formatTime("tr", hour(0), "Asia/Tokyo");
        const first = built;
        for (const [start, end] of bounds) {
            clock(start);
            clock(end);
            formatTime("tr", start, "Asia/Tokyo");
        }
        expect(built).toBe(first);
    } finally {
        Object.defineProperty(Intl, "DateTimeFormat", {
            value: DateTimeFormat,
        });
    }
});

test("a plant timestamp is the ISO wall time in the plant zone with its offset", () => {
    expect(plantTimestamp("2026-11-11T08:00:00Z", "Europe/Istanbul")).toBe(
        "2026-11-11T11:00:00+03:00",
    );
    expect(plantTimestamp("2026-03-29T01:30:00Z", "Europe/Berlin")).toBe(
        "2026-03-29T03:30:00+02:00",
    );
    expect(plantTimestamp("2026-01-07T09:00:00Z", "UTC")).toBe(
        "2026-01-07T09:00:00+00:00",
    );
    expect(plantTimestamp(null, "UTC")).toBeNull();
});

test("a plant time input shows the wall clock of the plant zone", () => {
    expect(toPlantInput("2026-11-11T08:00:00Z", "Europe/Istanbul")).toBe(
        "2026-11-11T11:00",
    );
    expect(toPlantInput("2026-11-11T08:00:00Z", "America/New_York")).toBe(
        "2026-11-11T03:00",
    );
});

test("an entered plant time is read in the plant zone and a missing hour is refused", () => {
    expect(fromPlantInput("2026-11-11T11:00", "Europe/Istanbul")).toBe(
        "2026-11-11T08:00:00.000Z",
    );
    expect(fromPlantInput("2026-03-29T02:30", "Europe/Berlin")).toBeNull();
    expect(fromPlantInput("2026-10-25T02:30", "Europe/Berlin")).toBe(
        "2026-10-25T00:30:00.000Z",
    );
    expect(fromPlantInput("", "Europe/Berlin")).toBeNull();
    expect(fromPlantInput("2026-02-30T10:00", "Europe/Berlin")).toBeNull();
});

test("the offset of plant days names each offset of a day with a clock change", () => {
    expect(daysZoneLabel("Europe/Berlin", ["2026-07-15", "2026-07-15"])).toBe(
        "UTC+2",
    );
    expect(daysZoneLabel("Europe/Berlin", ["2026-03-29", "2026-03-29"])).toBe(
        "UTC+1 / UTC+2",
    );
    expect(daysZoneLabel("Europe/Berlin", ["2026-10-25", "2026-10-25"])).toBe(
        "UTC+2 / UTC+1",
    );
    expect(daysZoneLabel("Europe/Berlin", ["2026-10-11", "2026-11-09"])).toBe(
        "UTC+2 / UTC+1",
    );
    expect(daysZoneLabel("Europe/Istanbul", ["2026-03-29", "2026-10-25"])).toBe(
        "UTC+3",
    );
});

test("energy formatters show fixed decimals with half-away-from-zero exact decimal scaling", () => {
    const mwh = { scale: 1 as const, summary_decimals: 2, hourly_decimals: 3 };
    const kwh0 = {
        scale: 1000 as const,
        summary_decimals: 0,
        hourly_decimals: 0,
    };
    const kwh1 = {
        scale: 1000 as const,
        summary_decimals: 1,
        hourly_decimals: 1,
    };
    const kwh2 = {
        scale: 1000 as const,
        summary_decimals: 2,
        hourly_decimals: 2,
    };

    expect(formatHourly("en", 1.5, mwh)).toBe("1.500");
    expect(formatHourly("tr", 1.5, mwh)).toBe("1,500");
    expect(formatHourly("en", 1.234, mwh)).toBe("1.234");
    expect(formatHourly("tr", 1.234, mwh)).toBe("1,234");
    expect(formatHourly("en", 0, mwh)).toBe("0.000");
    expect(formatHourly("en", -0.0001, mwh)).toBe("0.000");

    expect(formatHourly("en", 0.0317925, kwh0)).toBe("32");
    expect(formatHourly("en", 0.6316575, kwh0)).toBe("632");
    expect(formatHourly("en", 2.75734, kwh0)).toBe("2,757");
    expect(formatHourly("tr", 2.75734, kwh0)).toBe("2.757");
    expect(formatHourly("en", 3.6470474999999998, kwh0)).toBe("3,647");
    expect(formatHourly("tr", 3.6470474999999998, kwh0)).toBe("3.647");
    expect(formatHourly("en", 2.4063225, kwh0)).toBe("2,406");
    expect(formatHourly("tr", 2.4063225, kwh0)).toBe("2.406");
    expect(formatHourly("en", 1.67008, kwh0)).toBe("1,670");
    expect(formatHourly("tr", 1.67008, kwh0)).toBe("1.670");
    expect(formatHourly("en", 0.0005, kwh0)).toBe("1");
    expect(formatHourly("en", 0.0015, kwh0)).toBe("2");
    expect(formatHourly("en", 0.0025, kwh0)).toBe("3");

    expect(formatHourly("en", 0.024, kwh1)).toBe("24.0");
    expect(formatHourly("tr", 0.024, kwh1)).toBe("24,0");

    expect(formatHourly("en", 0.0010049999999999998, kwh2)).toBe("1.00");
    expect(formatHourly("tr", 0.0010049999999999998, kwh2)).toBe("1,00");
    expect(formatHourly("en", 0.001005, kwh2)).toBe("1.01");
    expect(formatHourly("tr", 0.001005, kwh2)).toBe("1,01");

    expect(formatSummary("en", 24.125, mwh)).toBe("24.13");
    expect(formatSummary("en", 24.124999999999996, mwh)).toBe("24.12");
    expect(formatSummary("en", 0.0010049999999999998, kwh2)).toBe("1.00");
    expect(formatSummary("tr", 0.0010049999999999998, kwh2)).toBe("1,00");
    expect(formatSummary("en", -0.0001, mwh)).toBe("0.00");

    expect(formatEditableStored("en", 1, 1, 3)).toBe("1.000");
    expect(formatEditableStored("tr", 1, 1, 3)).toBe("1,000");
    expect(formatEditableStored("en", 0.031793, 1, 3)).toBe("0.031793");
    expect(formatEditableStored("en", 0.031793, 1000, 0)).toBe("31.793");
    expect(formatEditableStored("tr", 0.031793, 1000, 0)).toBe("31,793");
    expect(formatEditableStored("en", 0.024, 1000, 1)).toBe("24.0");
    expect(formatEditableStored("tr", 0.024, 1000, 1)).toBe("24,0");
    expect(formatEditableStored("en", 0.024, 1000, 0)).toBe("24");
    expect(formatEditableStored("en", 24, 1, 1, 3)).toBe("24.0");
});

test("unit equivalent converts stored and typed values exactly up to storage decimals", () => {
    expect(formatEnergyUnitEquivalent("en", 2.34567, "MWh", "MWh", 3)).toBe(
        `2,345.67${UNIT_SPACE}kWh`,
    );
    expect(formatEnergyUnitEquivalent("tr", 2.34567, "MWh", "MWh", 3)).toBe(
        `2.345,67${UNIT_SPACE}kWh`,
    );
    expect(formatEnergyUnitEquivalent("en", 2.345678, "MWh", "MWh", 3)).toBe(
        `2,345.678${UNIT_SPACE}kWh`,
    );
    expect(formatEnergyUnitEquivalent("en", 1, "MWh", "MWh", 3)).toBe(
        `1,000${UNIT_SPACE}kWh`,
    );
    expect(formatEnergyUnitEquivalent("en", 0.123456, "MWh", "kWh", 0)).toBe(
        `0.123456${UNIT_SPACE}MWh`,
    );
    expect(formatEnergyUnitEquivalent("tr", 0.123456, "MWh", "kWh", 0)).toBe(
        `0,123456${UNIT_SPACE}MWh`,
    );
    expect(
        formatEnergyUnitEquivalent(
            "en",
            0.0010049999999999998,
            "MWh",
            "kWh",
            2,
        ),
    ).toBe(`0.001005${UNIT_SPACE}MWh`);
    expect(formatEnergyUnitEquivalent("en", 0.045, "MWh", "kWh", 0)).toBe(
        `0.045${UNIT_SPACE}MWh`,
    );
    expect(formatEnergyUnitEquivalent("en", 31.793, "kWh", "kWh", 0)).toBe(
        `0.031793${UNIT_SPACE}MWh`,
    );
});

test("localHourBounds floors an instant to its plant-local hour across non-integer and DST zones", () => {
    expect(
        localHourBounds("2026-11-09T08:15:00+03:00", "Europe/Istanbul"),
    ).toEqual({
        starts_at: "2026-11-09T05:00:00.000Z",
        ends_at: "2026-11-09T06:00:00.000Z",
        startMs: Date.parse("2026-11-09T05:00:00.000Z"),
        endMs: Date.parse("2026-11-09T06:00:00.000Z"),
    });
    expect(
        localHourBounds("2026-11-09T08:45:00+05:30", "Asia/Kolkata"),
    ).toEqual({
        starts_at: "2026-11-09T02:30:00.000Z",
        ends_at: "2026-11-09T03:30:00.000Z",
        startMs: Date.parse("2026-11-09T02:30:00.000Z"),
        endMs: Date.parse("2026-11-09T03:30:00.000Z"),
    });
    const first = localHourBounds("2026-10-25T00:15:00Z", "Europe/Berlin");
    const second = localHourBounds("2026-10-25T01:15:00Z", "Europe/Berlin");
    expect(first?.starts_at).toBe("2026-10-25T00:00:00.000Z");
    expect(second?.starts_at).toBe("2026-10-25T01:00:00.000Z");
    expect(localHourBounds(null, "UTC")).toBeNull();
});

test("plant clock includes the offset only when the plant zone differs from the viewer zone", () => {
    expect(
        formatPlantClock(
            "2026-12-15T09:30:00Z",
            "Europe/Istanbul",
            "Europe/Istanbul",
        ),
    ).toBe("12:30");
    expect(
        formatPlantClock("2026-12-15T09:30:00Z", "Europe/Istanbul", "UTC"),
    ).toBe("12:30 (UTC+3)");
    expect(formatPlantClock(null, "Europe/Istanbul", "UTC")).toBe(MISSING);
    expect(
        zoneDiffersFrom(
            "Europe/Istanbul",
            "Europe/Istanbul",
            new Date("2026-12-15T09:30:00Z"),
        ),
    ).toBe(false);
    expect(
        zoneDiffersFrom(
            "Europe/Istanbul",
            "UTC",
            new Date("2026-12-15T09:30:00Z"),
        ),
    ).toBe(true);
    expect(
        daysZoneDiffers("Europe/Istanbul", "Europe/Istanbul", [
            "2026-12-15",
            "2026-12-15",
        ]),
    ).toBe(false);
    expect(
        daysZoneDiffers("Europe/Istanbul", "UTC", ["2026-12-15", "2026-12-15"]),
    ).toBe(true);
});

test("short dates and times omit the year in the current year and keep it in another year", () => {
    expect(
        formatShortDate(
            "tr",
            "2026-12-22T09:30:00Z",
            "Europe/Istanbul",
            "2026-12-15",
        ),
    ).toBe("22 Aralık");
    expect(
        formatShortDate(
            "en",
            "2026-12-22T09:30:00Z",
            "Europe/Istanbul",
            "2026-12-15",
        ),
    ).toBe("22 Dec");
    expect(
        formatShortDate(
            "en",
            "2027-01-05T09:30:00Z",
            "Europe/Istanbul",
            "2026-12-15",
        ),
    ).toBe("5 Jan 2027");
    expect(
        formatShortTime(
            "tr",
            "2026-12-15T09:30:00Z",
            "Europe/Istanbul",
            "2026-12-21",
        ),
    ).toBe("15 Aralık, 12:30");
    expect(
        formatShortTime(
            "en",
            "2026-12-15T09:30:00Z",
            "Europe/Istanbul",
            "2026-12-21",
        ),
    ).toBe("15 Dec, 12:30");
    expect(
        formatShortZonedTime(
            "en",
            "2026-12-15T09:30:00Z",
            "Europe/Istanbul",
            "2026-12-21",
        ),
    ).toBe("15 Dec, 12:30 (UTC+3)");
    expect(
        formatShortPlantTime(
            "en",
            "2026-12-15T09:30:00Z",
            "Europe/Istanbul",
            "Europe/Istanbul",
            "2026-12-21",
        ),
    ).toBe("15 Dec, 12:30");
    expect(
        formatShortPlantTime(
            "en",
            "2026-12-15T09:30:00Z",
            "Europe/Istanbul",
            "UTC",
            "2026-12-21",
        ),
    ).toBe("15 Dec, 12:30 (UTC+3)");
    expect(formatShortDate("en", null, "UTC", "2026-12-15")).toBe(MISSING);
    expect(formatShortTime("en", null, "UTC", "2026-12-15")).toBe(MISSING);
    expect(formatShortZonedTime("en", null, "UTC", "2026-12-15")).toBe(MISSING);
    expect(
        formatShortPlantTime(
            "en",
            null,
            "Europe/Istanbul",
            "UTC",
            "2026-12-15",
        ),
    ).toBe(MISSING);
});

test("restoration deadlines include date and minute in reader zone with Turkish dative suffixes", () => {
    expect(
        formatRestoreDeadline(
            "tr",
            "2026-12-10T11:30:00Z",
            "Europe/Istanbul",
            "2026-12-01",
        ),
    ).toBe("10 Aralık 14:30'a");
    expect(
        formatRestoreDeadline(
            "en",
            "2026-12-10T11:30:00Z",
            "Europe/Istanbul",
            "2026-12-01",
        ),
    ).toBe("10 Dec, 14:30");
    expect(
        formatRestoreDeadline(
            "tr",
            "2027-01-05T12:00:00Z",
            "Europe/Istanbul",
            "2026-12-01",
        ),
    ).toBe("5 Ocak 2027 15:00'e");
    expect(
        formatRestoreDeadline(
            "tr",
            "2026-12-10T21:00:00Z",
            "Europe/Istanbul",
            "2026-12-01",
        ),
    ).toBe("11 Aralık 00:00'a");
    expect(
        formatRestoreDeadline(
            "tr",
            "2026-12-10T11:20:00Z",
            "Europe/Istanbul",
            "2026-12-01",
        ),
    ).toBe("10 Aralık 14:20'ye");
    expect(
        formatRestoreDeadline(
            "tr",
            "2026-12-10T11:06:00Z",
            "Europe/Istanbul",
            "2026-12-01",
        ),
    ).toBe("10 Aralık 14:06'ya");
    expect(
        formatRestoreDeadline(
            "tr",
            "2026-12-10T11:09:00Z",
            "Europe/Istanbul",
            "2026-12-01",
        ),
    ).toBe("10 Aralık 14:09'a");
    expect(
        formatRestoreDeadline(
            "tr",
            "2026-12-10T11:02:00Z",
            "Europe/Istanbul",
            "2026-12-01",
        ),
    ).toBe("10 Aralık 14:02'ye");
    expect(formatRestoreDeadline("tr", null, "UTC", "2026-12-01")).toBe(
        MISSING,
    );
});
