import { formatRecorded } from "@/lib/format/number";

type CompassPoint =
    | "north"
    | "northeast"
    | "east"
    | "southeast"
    | "south"
    | "southwest"
    | "west"
    | "northwest";

type CardinalDirection = "north" | "east" | "south" | "west";

export type LayoutOrientation =
    { kind: "facing"; azimuth: number } | { kind: "axis"; azimuth: number };

type DirectionKey =
    | `direction.${CompassPoint}`
    | `toward.${CardinalDirection}`
    | "directionOffset"
    | "axisNorthSouth"
    | "axisFromNorth";

export type DirectionTranslator = (
    key: DirectionKey,
    values?: Record<string, string>,
) => string;

const COMPASS_POINTS: readonly CompassPoint[] = [
    "north",
    "northeast",
    "east",
    "southeast",
    "south",
    "southwest",
    "west",
    "northwest",
];

// Adjacent cardinal when deviating counterclockwise / clockwise from each compass point.
const DEVIATION_CARDINALS: Record<
    CompassPoint,
    readonly [ccw: CardinalDirection, cw: CardinalDirection]
> = {
    north: ["west", "east"],
    northeast: ["north", "east"],
    east: ["north", "south"],
    southeast: ["east", "south"],
    south: ["east", "west"],
    southwest: ["south", "west"],
    west: ["south", "north"],
    northwest: ["west", "north"],
};

function normalizeAngle(degrees: number): number {
    const wrapped = ((degrees % 360) + 360) % 360;
    const rounded = Number(wrapped.toFixed(6));
    return rounded >= 360 ? 0 : rounded;
}

export function formatLayoutDirection(
    orientation: LayoutOrientation,
    locale: string,
    t: DirectionTranslator,
): string {
    const angle = normalizeAngle(orientation.azimuth);
    if (orientation.kind === "axis") {
        if (angle === 0 || angle === 180) return t("axisNorthSouth");
        return t("axisFromNorth", { deg: formatRecorded(locale, angle) });
    }

    // On an exact 22.5° midpoint between a cardinal and an intercardinal, prefer the cardinal.
    const sector = angle / 45;
    const lower = Math.floor(sector);
    const frac = sector - lower;
    let index: number;
    if (frac < 0.5) {
        index = lower % 8;
    } else if (frac > 0.5) {
        index = (lower + 1) % 8;
    } else {
        index = lower % 2 === 0 ? lower % 8 : (lower + 1) % 8;
    }

    const point = COMPASS_POINTS[index]!;
    const center = index * 45;
    let delta = angle - center;
    if (delta > 180) delta -= 360;
    if (delta < -180) delta += 360;
    delta = Number(delta.toFixed(6));

    const facing = t(`direction.${point}`);
    if (delta === 0) return facing;

    const [ccw, cw] = DEVIATION_CARDINALS[point];
    const toward = delta < 0 ? ccw : cw;
    return t("directionOffset", {
        facing,
        deg: formatRecorded(locale, Math.abs(delta)),
        toward: t(`toward.${toward}`),
    });
}
