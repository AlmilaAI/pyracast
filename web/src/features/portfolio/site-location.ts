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

const GOOGLE_SUBDOMAINS: ReadonlySet<string> = new Set(["www", "maps", "m"]);
const GOOGLE_TLDS: ReadonlySet<string> = new Set(
    "com tr com.tr de fr es it nl be at ch pl pt gr ro bg cz sk hu hr si se no dk fi ie co.uk ca com.au co.nz co.jp co.kr co.in com.br com.mx com.ar co.za com.ua com.eg com.sa ae co.il com.sg co.id co.th com.my com.ph com.vn com.tw com.hk ru az kz ge rs ba mk al cy lu lt lv ee is".split(
        " ",
    ),
);
const OSM_HOSTS: ReadonlySet<string> = new Set([
    "openstreetmap.org",
    "www.openstreetmap.org",
    "osm.org",
    "www.osm.org",
]);
const OSM_OBJECT_PATH = /^\/(?:node|way|relation)\/\d+\/?$/;
const GOOGLE_VIEWPORT_THIRD = /^\d+(?:\.\d+)?[zmad]$/i;
const OSM_ZOOM = /^\d{1,2}(?:\.\d+)?$/;
const NUMERIC_LIKE = /^[+-]?(?:\d+(?:[.,]\d*)?|[.,]\d+|nan|infinity)$/i;

function hasControlChar(text: string): boolean {
    for (let i = 0; i < text.length; i += 1) {
        const code = text.charCodeAt(i);
        if (code <= 0x1f || code === 0x7f) return true;
    }
    return false;
}

function urlCoordinate(
    axis: CoordinateAxis,
    text: string,
    allowSpaces = false,
): string | null {
    const candidate = allowSpaces ? text.trim() : text;
    if (!candidate || candidate.includes(",") || /\s/.test(candidate))
        return null;
    return pastedCoordinate(axis, candidate);
}

function urlPair(
    latitudeText: string,
    longitudeText: string,
    allowSpaces = false,
): [string, string] | null {
    const latitude = urlCoordinate("latitude", latitudeText, allowSpaces);
    if (latitude === null) return null;
    const longitude = urlCoordinate("longitude", longitudeText, allowSpaces);
    return longitude !== null ? [latitude, longitude] : null;
}

function isGoogleMapsUrl(url: URL): boolean {
    const host = url.hostname.toLowerCase().replace(/\.$/, "");
    const labels = host.split(".");
    let googleIndex = 0;
    let isMapsHost = false;
    if (labels[0] !== "google") {
        if (!GOOGLE_SUBDOMAINS.has(labels[0] ?? "")) return false;
        isMapsHost = labels[0] === "maps";
        googleIndex = 1;
    }
    if (labels[googleIndex] !== "google") return false;
    const tld = labels.slice(googleIndex + 1).join(".");
    if (!GOOGLE_TLDS.has(tld)) return false;
    const path = url.pathname.toLowerCase();
    if (path === "/maps" || path.startsWith("/maps/")) return true;
    return isMapsHost && (path === "/" || path.startsWith("/@"));
}

function isOpenStreetMapUrl(url: URL): boolean {
    if (!OSM_HOSTS.has(url.hostname.toLowerCase().replace(/\.$/, "")))
        return false;
    const path = url.pathname.toLowerCase();
    return (
        path === "/" ||
        path === "/search" ||
        path === "/directions" ||
        path === "/query" ||
        OSM_OBJECT_PATH.test(path)
    );
}

function nextMarkerDelimiter(text: string, start: number): number {
    for (let i = start; i < text.length; i += 1) {
        const ch = text[i];
        if (ch === "!" || ch === "/" || ch === "?" || ch === "&" || ch === "#")
            return i;
    }
    return text.length;
}

function googlePinPair(text: string): [string, string] | null | undefined {
    let cursor = 0;
    while (cursor < text.length) {
        const latMarker = text.indexOf("!3d", cursor);
        if (latMarker === -1) return undefined;
        const latStart = latMarker + 3;
        const latEnd = nextMarkerDelimiter(text, latStart);
        if (text.startsWith("!4d", latEnd)) {
            const lonStart = latEnd + 3;
            const lonEnd = nextMarkerDelimiter(text, lonStart);
            return urlPair(
                text.slice(latStart, latEnd),
                text.slice(lonStart, lonEnd),
            );
        }
        cursor = latEnd > latStart ? latEnd : latStart;
    }
    return undefined;
}

function googlePathPinPair(
    pathname: string,
): [string, string] | null | undefined {
    let cursor = 0;
    while (cursor < pathname.length) {
        const idx = pathname.indexOf("/data=", cursor);
        if (idx === -1) return undefined;
        const start = idx + 6;
        const slash = pathname.indexOf("/", start);
        const end = slash === -1 ? pathname.length : slash;
        const raw = pathname.slice(start, end);
        let decoded = raw;
        try {
            decoded = decodeURIComponent(raw);
        } catch {
            // Keep raw segment when percent-encoding is malformed.
        }
        const pin = googlePinPair(decoded);
        if (pin !== undefined) return pin;
        cursor = end;
    }
    return undefined;
}

function googleQueryPair(
    raw: string | null,
    allowLocPrefix: boolean,
): [string, string] | null | undefined {
    if (raw === null) return undefined;
    let value = raw.trim();
    const hasLoc = allowLocPrefix && value.toLowerCase().startsWith("loc:");
    if (hasLoc) value = value.slice(4).trim();
    const firstComma = value.indexOf(",");
    if (firstComma === -1) return hasLoc ? null : undefined;
    if (value.indexOf(",", firstComma + 1) !== -1)
        return hasLoc ? null : undefined;
    const lat = value.slice(0, firstComma).trim();
    const lon = value.slice(firstComma + 1).trim();
    const pair = urlPair(lat, lon);
    if (pair) return pair;
    return hasLoc || (NUMERIC_LIKE.test(lat) && NUMERIC_LIKE.test(lon))
        ? null
        : undefined;
}

function parseAtSegment(segment: string): [string, string] | null {
    const firstComma = segment.indexOf(",");
    if (firstComma === -1) return null;
    const secondComma = segment.indexOf(",", firstComma + 1);
    const latText = segment.slice(0, firstComma);
    const lonText =
        secondComma === -1
            ? segment.slice(firstComma + 1)
            : segment.slice(firstComma + 1, secondComma);
    if (secondComma !== -1) {
        const thirdComma = segment.indexOf(",", secondComma + 1);
        const third =
            thirdComma === -1
                ? segment.slice(secondComma + 1)
                : segment.slice(secondComma + 1, thirdComma);
        if (!GOOGLE_VIEWPORT_THIRD.test(third)) return null;
    }
    return urlPair(latText, lonText);
}

function googleViewportPair(pathname: string): [string, string] | null {
    let cursor = 0;
    while (cursor < pathname.length) {
        const at = pathname.indexOf("/@", cursor);
        if (at === -1) return null;
        const bodyStart = at + 2;
        const slash = pathname.indexOf("/", bodyStart);
        const bodyEnd = slash === -1 ? pathname.length : slash;
        const pair = parseAtSegment(pathname.slice(bodyStart, bodyEnd));
        if (pair) return pair;
        cursor = bodyEnd;
    }
    return null;
}

function googleMapsCoordinatePair(url: URL): [string, string] | null {
    const pathPin = googlePathPinPair(url.pathname);
    if (pathPin !== undefined) return pathPin;
    const dataParam = url.searchParams.get("data");
    if (dataParam !== null) {
        const searchPin = googlePinPair(dataParam);
        if (searchPin !== undefined) return searchPin;
    }
    const q = googleQueryPair(url.searchParams.get("q"), true);
    if (q !== undefined) return q;
    const query = googleQueryPair(url.searchParams.get("query"), false);
    if (query !== undefined) return query;
    const viewport = googleViewportPair(url.pathname);
    if (viewport) return viewport;
    return googleQueryPair(url.searchParams.get("ll"), false) ?? null;
}

function openStreetMapCoordinatePair(url: URL): [string, string] | null {
    if (url.searchParams.has("mlat") || url.searchParams.has("mlon")) {
        const mlat = url.searchParams.get("mlat");
        const mlon = url.searchParams.get("mlon");
        return mlat !== null && mlon !== null ? urlPair(mlat, mlon) : null;
    }
    if (!url.hash.startsWith("#")) return null;
    const mapParam = new URLSearchParams(url.hash.slice(1)).get("map");
    if (!mapParam) return null;
    const firstSlash = mapParam.indexOf("/");
    if (firstSlash === -1) return null;
    const secondSlash = mapParam.indexOf("/", firstSlash + 1);
    if (secondSlash === -1 || mapParam.indexOf("/", secondSlash + 1) !== -1)
        return null;
    if (!OSM_ZOOM.test(mapParam.slice(0, firstSlash))) return null;
    return urlPair(
        mapParam.slice(firstSlash + 1, secondSlash),
        mapParam.slice(secondSlash + 1),
    );
}

function mapUrlCoordinatePair(text: string): [string, string] | null {
    if (hasControlChar(text)) return null;
    let url: URL;
    try {
        url = new URL(text);
    } catch {
        return null;
    }
    if (
        (url.protocol !== "http:" && url.protocol !== "https:") ||
        url.username ||
        url.password ||
        url.port
    )
        return null;
    if (isGoogleMapsUrl(url)) return googleMapsCoordinatePair(url);
    if (isOpenStreetMapUrl(url)) return openStreetMapCoordinatePair(url);
    return null;
}

export function coordinatePair(text: string): [string, string] | null {
    const trimmed = text.trim();
    if (!trimmed) return null;
    if (/^https?:\/\//i.test(trimmed)) return mapUrlCoordinatePair(trimmed);
    const parts = pairParts(trimmed);
    if (parts.length !== 2) return null;
    const latitude = pastedCoordinate("latitude", parts[0]!);
    const longitude = pastedCoordinate("longitude", parts[1]!);
    return latitude !== null && longitude !== null
        ? [latitude, longitude]
        : null;
}

export function mapLinkUrl(latitude: number, longitude: number): string {
    const lat = canonicalCoordinate(latitude);
    const lon = canonicalCoordinate(longitude);
    return `https://www.openstreetmap.org/?mlat=${lat}&mlon=${lon}#map=16/${lat}/${lon}`;
}

export function coordinateMapUrl(
    latitude: string,
    longitude: string,
): string | null {
    const lat = coordinateValue("latitude", latitude);
    const lon = coordinateValue("longitude", longitude);
    return !Number.isNaN(lat) && !Number.isNaN(lon)
        ? mapLinkUrl(lat, lon)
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
