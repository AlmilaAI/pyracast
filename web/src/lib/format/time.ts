import { MISSING } from "./number";

export type Instant = string | number | Date | null | undefined;
export type PlantDays = readonly [first: string, last: string];
export type IntervalBounds = readonly [start: string, end: string];

const DAY_MS = 86_400_000;
const LONG_MONTH_LANGUAGES = new Set(["tr"]);

export function instant(value: Instant): Date | null {
    if (value == null) return null;
    const date = value instanceof Date ? value : new Date(value);
    return Number.isFinite(date.getTime()) ? date : null;
}

const formatters = new Map<string, Intl.DateTimeFormat>();

function formatter(
    key: string,
    build: () => Intl.DateTimeFormat,
): Intl.DateTimeFormat {
    let built = formatters.get(key);
    if (!built) {
        built = build();
        formatters.set(key, built);
    }
    return built;
}

const wallClockFormat = (timeZone: string) =>
    formatter(
        `wall ${timeZone}`,
        () =>
            new Intl.DateTimeFormat("en-US", {
                timeZone,
                hourCycle: "h23",
                year: "numeric",
                month: "2-digit",
                day: "2-digit",
                hour: "2-digit",
                minute: "2-digit",
                second: "2-digit",
            }),
    );

const isLongMonth = (locale: string) =>
    LONG_MONTH_LANGUAGES.has(new Intl.Locale(locale).language);

// Built from parts: the en-GB short September is "Sept" in current ICU data.
const calendarFormat = (
    locale: string,
    timeZone: string,
    month: "short" | "long",
    weekday?: "long",
) =>
    formatter(
        `calendar ${locale} ${timeZone} ${month} ${weekday ?? ""}`,
        () =>
            new Intl.DateTimeFormat(locale, {
                timeZone,
                weekday,
                day: "numeric",
                month,
                year: "numeric",
            }),
    );

function wallClock(at: Date, timeZone: string) {
    const parts = wallClockFormat(timeZone).formatToParts(at);
    const part = (type: Intl.DateTimeFormatPartTypes) =>
        Number(parts.find((item) => item.type === type)?.value);
    return {
        year: part("year"),
        month: part("month"),
        day: part("day"),
        hour: part("hour"),
        minute: part("minute"),
        second: part("second"),
    };
}

const pad = (value: number, width = 2) => String(value).padStart(width, "0");

function calendarDate(
    locale: string,
    at: Date,
    timeZone: string,
    month: "short" | "long" = isLongMonth(locale) ? "long" : "short",
    year = true,
): string {
    const parts = calendarFormat(locale, timeZone, month).formatToParts(at);
    const part = (type: Intl.DateTimeFormatPartTypes) =>
        parts.find((item) => item.type === type)?.value;
    return `${part("day")} ${part("month")}${year ? ` ${part("year")}` : ""}`;
}

function clockOf(at: Date, timeZone: string): string {
    const { hour, minute } = wallClock(at, timeZone);
    return `${pad(hour)}:${pad(minute)}`;
}

function zoned(text: string, at: Date, timeZone: string): string {
    return `${text} (${zoneLabel(timeZone, at)})`;
}

export function formatWeekdayDay(
    locale: string,
    day: string,
    referenceDay?: string,
): string {
    const date = isoDay(day);
    if (!date) return MISSING;
    const withYear = Boolean(
        referenceDay &&
        isoDay(referenceDay) &&
        day.slice(0, 4) !== referenceDay.slice(0, 4),
    );
    const parts = calendarFormat(locale, "UTC", "long", "long").formatToParts(
        date,
    );
    const part = (type: Intl.DateTimeFormatPartTypes) =>
        parts.find((item) => item.type === type)?.value;
    const base = `${part("day")} ${part("month")}${withYear ? ` ${part("year")}` : ""}`;
    return isLongMonth(locale)
        ? `${base} ${part("weekday")}`
        : `${part("weekday")} ${base}`;
}

function isoDay(day: string): Date | null {
    return /^\d{4}-\d{2}-\d{2}$/.test(day) ? instant(`${day}T00:00:00Z`) : null;
}

export function formatDay(
    locale: string,
    day: string,
    month?: "short" | "long",
): string {
    const date = isoDay(day);
    return date ? calendarDate(locale, date, "UTC", month) : MISSING;
}

export function formatShortDay(
    locale: string,
    day: string,
    referenceDay: string,
    month?: "short" | "long",
): string {
    const date = isoDay(day);
    const reference = isoDay(referenceDay);
    return date && reference
        ? calendarDate(
              locale,
              date,
              "UTC",
              month,
              day.slice(0, 4) !== referenceDay.slice(0, 4),
          )
        : MISSING;
}

const TR_IN_MONTH = "ta ta ta da ta da da ta de de da ta".split(" ");

// The day inside a sentence about it: "10 November", "10 Kasım'da".
export function formatOnDay(locale: string, day: string): string {
    const date = isoDay(day);
    if (!date) return MISSING;
    const text = calendarDate(locale, date, "UTC", "long", false);
    return locale === "tr"
        ? `${text}'${TR_IN_MONTH[date.getUTCMonth()]}`
        : text;
}

export function formatDate(
    locale: string,
    value: Instant,
    timeZone: string,
    month?: "short" | "long",
): string {
    const date = instant(value);
    return date ? calendarDate(locale, date, timeZone, month) : MISSING;
}

export function formatShortDate(
    locale: string,
    value: Instant,
    timeZone: string,
    today?: string,
): string {
    const date = instant(value);
    if (!date) return MISSING;
    const referenceDay = today ?? plantDay(timeZone);
    const { year } = wallClock(date, timeZone);
    return calendarDate(
        locale,
        date,
        timeZone,
        undefined,
        String(year) !== referenceDay.slice(0, 4),
    );
}

export function formatShortTime(
    locale: string,
    value: Instant,
    timeZone: string,
    today?: string,
): string {
    const date = instant(value);
    if (!date) return MISSING;
    return `${formatShortDate(locale, date, timeZone, today)}, ${clockOf(date, timeZone)}`;
}

export function formatShortZonedTime(
    locale: string,
    value: Instant,
    timeZone: string,
    today?: string,
): string {
    const date = instant(value);
    return date
        ? zoned(formatShortTime(locale, date, timeZone, today), date, timeZone)
        : MISSING;
}

export function turkishClockDative(clock: string): string {
    const [hourText, minuteText] = clock.split(":");
    const hour = Number(hourText);
    const minute = Number(minuteText);
    const spoken = minute === 0 ? hour : minute;
    if (spoken === 0) return "'a";
    const ones = spoken % 10;
    if (ones === 0) return spoken === 20 || spoken === 50 ? "'ye" : "'a";
    if (ones === 2 || ones === 7) return "'ye";
    if (ones === 6) return "'ya";
    if (ones === 9) return "'a";
    return "'e";
}

/** The ending of "at" or "in" after a number below 100: 15'te, 20'de, 26'da. */
function turkishLocative(spoken: number): string {
    if (spoken === 0) return "'da";
    const ones = spoken % 10;
    if (ones === 0) {
        if (spoken === 40) return "'ta";
        return spoken === 20 || spoken === 50 ? "'de" : "'da";
    }
    if (ones === 3 || ones === 4 || ones === 5) return "'te";
    if (ones === 6 || ones === 9) return "'da";
    return "'de";
}

export function turkishClockLocative(clock: string): string {
    const [hourText, minuteText] = clock.split(":");
    const minute = Number(minuteText);
    return turkishLocative(minute === 0 ? Number(hourText) : minute);
}

/** The ending of a date that closes with its year: 23 Kasım 2026'da. */
export function turkishYearLocative(day: string): string {
    return turkishLocative(Number(day.slice(2, 4)));
}

export function formatRestoreDeadline(
    locale: string,
    value: Instant,
    timeZone: string,
    today?: string,
): string {
    const date = instant(value);
    if (!date) return MISSING;
    const shortDate = formatShortDate(locale, date, timeZone, today);
    const clock = clockOf(date, timeZone);
    if (new Intl.Locale(locale).language === "tr")
        return `${shortDate} ${clock}${turkishClockDative(clock)}`;
    return `${shortDate}, ${clock}`;
}

export function formatClockMinutes(minutes: number): string {
    const minute = ((Math.floor(minutes) % 1440) + 1440) % 1440;
    return `${pad(Math.floor(minute / 60))}:${pad(minute % 60)}`;
}

export function formatClock(value: Instant, timeZone: string): string {
    const date = instant(value);
    return date ? clockOf(date, timeZone) : MISSING;
}

export function formatTime(
    locale: string,
    value: Instant,
    timeZone: string,
): string {
    const date = instant(value);
    return date
        ? `${calendarDate(locale, date, timeZone)}, ${clockOf(date, timeZone)}`
        : MISSING;
}

/** From one instant to another, with the day once when both lie in the same plant day. */
export function formatPeriod(
    locale: string,
    start: Instant,
    end: Instant,
    timeZone: string,
): string {
    const first = instant(start);
    const last = instant(end);
    if (!first || !last) return MISSING;
    const from = formatTime(locale, first, timeZone);
    const until = formatTime(locale, last, timeZone);
    if (zoneLabel(timeZone, first) !== zoneLabel(timeZone, last))
        return `${zoned(from, first, timeZone)} – ${zoned(until, last, timeZone)}`;
    return plantDay(timeZone, 0, first) === plantDay(timeZone, 0, last)
        ? `${from}–${clockOf(last, timeZone)}`
        : `${from} – ${until}`;
}

export function formatUpdateTime(
    locale: string,
    value: Instant,
    timeZone: string,
    today?: string,
): string {
    const date = instant(value);
    if (!date) return MISSING;
    const referenceDay = today ?? plantDay(timeZone);
    const { year, month, day } = wallClock(date, timeZone);
    const stampDay = `${pad(year, 4)}-${pad(month)}-${pad(day)}`;
    if (stampDay === referenceDay) return clockOf(date, timeZone);
    const sameYear = stampDay.slice(0, 4) === referenceDay.slice(0, 4);
    return `${calendarDate(locale, date, timeZone, "short", !sameYear)}, ${clockOf(date, timeZone)}`;
}

export function formatZonedClock(value: Instant, timeZone: string): string {
    const date = instant(value);
    return date ? zoned(clockOf(date, timeZone), date, timeZone) : MISSING;
}

export function zoneDiffersFrom(
    timeZone: string,
    otherZone: string,
    at: Date = new Date(),
): boolean {
    return zoneLabel(timeZone, at) !== zoneLabel(otherZone, at);
}

export function daysZoneDiffers(
    timeZone: string,
    otherZone: string,
    days?: PlantDays,
): boolean {
    return days
        ? daysZoneLabel(timeZone, days) !== daysZoneLabel(otherZone, days)
        : zoneDiffersFrom(timeZone, otherZone);
}

export function formatShortPlantTime(
    locale: string,
    value: Instant,
    timeZone: string,
    viewerZone: string = deviceZone(),
    today?: string,
): string {
    const date = instant(value);
    if (!date) return MISSING;
    const text = formatShortTime(locale, date, timeZone, today);
    return zoneDiffersFrom(timeZone, viewerZone, date)
        ? zoned(text, date, timeZone)
        : text;
}

export function formatPlantClock(
    value: Instant,
    timeZone: string,
    viewerZone: string = deviceZone(),
): string {
    const date = instant(value);
    if (!date) return MISSING;
    const text = clockOf(date, timeZone);
    return zoneDiffersFrom(timeZone, viewerZone, date)
        ? zoned(text, date, timeZone)
        : text;
}

// ISO 8601 on the plant's wall clock with its UTC offset: the form exports write and the import reads.
export function plantTimestamp(
    value: Instant,
    timeZone: string,
): string | null {
    const date = instant(value);
    if (!date) return null;
    const { year, month, day, hour, minute, second } = wallClock(
        date,
        timeZone,
    );
    const wall = Date.UTC(year, month - 1, day, hour, minute, second);
    const offset = Math.round(
        (wall - Math.floor(date.getTime() / 1000) * 1000) / 60_000,
    );
    const size = Math.abs(offset);
    const sign = offset < 0 ? "-" : "+";
    return (
        `${pad(year, 4)}-${pad(month)}-${pad(day)}` +
        `T${pad(hour)}:${pad(minute)}:${pad(second)}` +
        `${sign}${pad(Math.floor(size / 60))}:${pad(size % 60)}`
    );
}

export function toPlantInput(value: Instant, timeZone: string): string {
    return plantTimestamp(value, timeZone)?.slice(0, 16) ?? "";
}

function offsetAt(at: number, timeZone: string): number {
    const stamp = plantTimestamp(at, timeZone);
    return stamp ? Date.parse(`${stamp.slice(0, 19)}Z`) - at : Number.NaN;
}

// Every instant at which the plant's clock shows this time: none in a skipped hour, two in a repeated one.
function instantsAt(shown: string, timeZone: string): number[] {
    const wall = Date.parse(`${shown}:00Z`);
    if (!Number.isFinite(wall)) return [];
    const candidates = [wall - DAY_MS, wall, wall + DAY_MS]
        .map((probe) => wall - offsetAt(probe, timeZone))
        .filter((candidate) => toPlantInput(candidate, timeZone) === shown);
    return [...new Set(candidates)].sort((a, b) => a - b);
}

// Every instant at which the plant's clock shows this wall-clock input: none in a skipped hour, two in a repeated one.
export function plantInstants(value: string, timeZone: string): string[] {
    if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(value)) return [];
    return instantsAt(value, timeZone).map((ms) => new Date(ms).toISOString());
}

// The instant of a plant wall-clock input: null for a time the zone skips; a repeated hour gives its first occurrence.
export function fromPlantInput(value: string, timeZone: string): string | null {
    return plantInstants(value, timeZone)[0] ?? null;
}

export function plantMoment(value: Instant, timeZone: string) {
    const stamp = plantTimestamp(value, timeZone);
    if (!stamp) return null;
    return {
        wall: stamp.slice(0, 19),
        offset: stamp.slice(19),
        repeated: instantsAt(stamp.slice(0, 16), timeZone).length > 1,
    };
}

// The instant a plant day starts: its first wall-clock minute, which a zone that skips midnight moves forward.
export function fromPlantDay(day: string, timeZone: string): string | null {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(day)) return null;
    for (let minute = 0; minute < 24 * 60; minute += 15) {
        const clock = `${pad(Math.floor(minute / 60))}:${pad(minute % 60)}`;
        const start = fromPlantInput(`${day}T${clock}`, timeZone);
        if (start) return start;
    }
    return null;
}

export function deviceZone(): string {
    return Intl.DateTimeFormat().resolvedOptions().timeZone;
}

export function zoneLabel(timeZone: string, at: Date = new Date()): string {
    const offset = Math.round(offsetAt(at.getTime(), timeZone) / 60_000);
    if (!offset) return "UTC";
    const size = Math.abs(offset);
    const minutes = size % 60;
    return `UTC${offset < 0 ? "-" : "+"}${Math.floor(size / 60)}${minutes ? `:${pad(minutes)}` : ""}`;
}

export function daysZoneLabel(
    timeZone: string,
    [first, last]: PlantDays,
): string {
    const start = Date.parse(`${first}T00:00:00Z`);
    const end = Date.parse(`${last}T00:00:00Z`);
    if (!Number.isFinite(start) || !Number.isFinite(end) || end < start)
        return zoneLabel(timeZone);
    const labels = new Set<string>();
    for (let day = start; day <= end; day += DAY_MS)
        for (const wall of [day, day + DAY_MS - 60_000])
            labels.add(
                zoneLabel(timeZone, new Date(wall - offsetAt(wall, timeZone))),
            );
    return [...labels].join(" / ");
}

export function plantDay(
    timeZone: string,
    offset = 0,
    now: Date = new Date(),
): string {
    const { year, month, day } = wallClock(now, timeZone);
    return new Date(Date.UTC(year, month - 1, day + offset))
        .toISOString()
        .slice(0, 10);
}

export function shiftDay(day: string, offset: number): string {
    const date = new Date(`${day}T00:00:00Z`);
    date.setUTCDate(date.getUTCDate() + offset);
    return date.toISOString().slice(0, 10);
}

export function shiftYear(day: string, offset: number): string {
    const date = new Date(`${day}T00:00:00Z`);
    date.setUTCFullYear(date.getUTCFullYear() + offset);
    return date.toISOString().slice(0, 10);
}

export function intervalClock(
    timeZone: string,
    intervals: Iterable<IntervalBounds>,
): (value: Instant) => string {
    const offsets = new Set(
        Array.from(intervals).flatMap((bounds) =>
            bounds.map((value) => zoneLabel(timeZone, new Date(value))),
        ),
    );
    return offsets.size > 1
        ? (value) => formatZonedClock(value, timeZone)
        : (value) => formatClock(value, timeZone);
}

// Local hour containing an instant in plant time, preserving its UTC offset across repeated DST hours.
export function localHourBounds(
    value: Instant,
    timeZone: string,
): {
    starts_at: string;
    ends_at: string;
    startMs: number;
    endMs: number;
} | null {
    const stamp = plantTimestamp(value, timeZone);
    if (!stamp) return null;
    const startMs = Date.parse(`${stamp.slice(0, 14)}00:00${stamp.slice(19)}`);
    if (!Number.isFinite(startMs)) return null;
    const endMs = startMs + 3_600_000;
    return {
        starts_at: new Date(startMs).toISOString(),
        ends_at: new Date(endMs).toISOString(),
        startMs,
        endMs,
    };
}
