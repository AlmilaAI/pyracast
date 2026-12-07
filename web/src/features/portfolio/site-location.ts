type Point = { latitude: number; longitude: number };

// A bare comma can be a decimal mark, so it splits only an unambiguous pair.
function pairParts(input: string): string[] {
    if (input.includes(";")) return input.split(";").map((part) => part.trim());
    if (/,\s/.test(input))
        return input.split(/,\s+/).map((part) => part.trim());
    if (/\s/.test(input)) return input.split(/\s+/);
    const parts = input.split(",");
    const [, second = ""] = parts;
    return parts.length === 2 &&
        (parts.every((part) => part.includes(".")) || second.startsWith("-"))
        ? parts
        : [input];
}

export type CoordinateAxis = "latitude" | "longitude";

const axisDegrees = {
    latitude: ["90", String.raw`[1-8]?\d`],
    longitude: ["180", String.raw`(?:1[0-7]\d|[1-9]?\d)`],
} as const;

export function coordinatePattern(axis: CoordinateAxis, fraction = "{1,6}") {
    const [limit, belowLimit] = axisDegrees[axis];
    return String.raw`\s*-?(?:${limit}(?:[.,]0${fraction})?|${belowLimit}(?:[.,]\d${fraction})?)\s*`;
}

function parseCoordinate(
    axis: CoordinateAxis,
    text: string,
    fraction?: string,
) {
    return new RegExp(`^${coordinatePattern(axis, fraction)}$`, "u").test(text)
        ? Number(text.trim().replace(",", "."))
        : Number.NaN;
}

export function coordinateValue(axis: CoordinateAxis, text: string): number {
    return parseCoordinate(axis, text);
}

export function pastedCoordinate(axis: CoordinateAxis, text: string) {
    const value = parseCoordinate(axis, text, "+");
    return Number.isNaN(value) ? null : String(canonicalCoordinate(value));
}

export function coordinatePair(text: string): [string, string] | null {
    const parts = pairParts(text.trim());
    if (parts.length !== 2) return null;
    const latitude = pastedCoordinate("latitude", parts[0]!);
    const longitude = pastedCoordinate("longitude", parts[1]!);
    return latitude !== null && longitude !== null
        ? [latitude, longitude]
        : null;
}

// The server's canonical_coordinate: the shortest decimal text of the number, rounded half away
// from zero at six decimals.
export function canonicalCoordinate(value: number): number {
    const [mantissa = "0", exponent = "0"] = Math.abs(value)
        .toString()
        .split("e");
    const [whole = "0", fraction = ""] = mantissa.split(".");
    let digits = whole + fraction;
    let point = whole.length + Number(exponent);
    if (point < 0) {
        digits = "0".repeat(-point) + digits;
        point = 0;
    }
    digits = digits.padEnd(point + 7, "0");
    const micro =
        Number(digits.slice(0, point + 6)) +
        (Number(digits[point + 6]) >= 5 ? 1 : 0);
    return (Math.sign(value) * micro) / 1e6;
}

export function sameLocation(stored: Point, typed: Point) {
    return (
        canonicalCoordinate(stored.latitude) ===
            canonicalCoordinate(typed.latitude) &&
        canonicalCoordinate(stored.longitude) ===
            canonicalCoordinate(typed.longitude)
    );
}

type Binned = Point & { deleted_at: string; restore_blocker: string | null };

// The plant to offer for restore at a place, and how many other binned plants share it.
export function binnedAt<Row extends Binned>(
    rows: readonly Row[],
    place: Point,
): { row: Row; others: number } | null {
    const here = rows.filter((row) => sameLocation(row, place));
    const restorable = here
        .filter((row) => row.restore_blocker === null)
        .sort((a, b) => Date.parse(b.deleted_at) - Date.parse(a.deleted_at));
    const [row] = restorable;
    return row ? { row, others: here.length - 1 } : null;
}
