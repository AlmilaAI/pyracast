import { groundCover, type Sun } from "@/features/public-site/solar";

/** The picture's own units; every layer shares them. */
export const stage = { width: 1000, height: 648 };
export type Point = readonly [number, number];
export type Quad = readonly [Point, Point, Point, Point];

const distance = 14_500;
/** What a height measures in the picture against a width. */
export const upright = 0.6;

// A shadow at sunrise reaches past the viewer; there it only has to stay on his side.
const scaleAt = (north: number) => 1 / Math.max(0.04, 1 - north / distance);

/**
 * A place of the plant in the picture. The viewer looks south over it: west lies to the right,
 * north towards him. Zero is the middle of the near end.
 */
export function project(west: number, north: number, up = 0): Point {
    const scale = scaleAt(north);
    return [
        504 + scale * (west + 0.058 * north),
        542 + scale * (0.303 * north - upright * up),
    ];
}

/** The roads at both ends run aslant; so do the ends of the rows. */
const aslant = (west: number) => -0.49 * west;
/** A place counted from the near road. */
export const onPlot = (west: number, north: number) =>
    project(west, north + aslant(west));

export function plot(west: number, far: number, near: number): Quad {
    return [
        onPlot(-west, far),
        onPlot(west, far),
        onPlot(west, near),
        onPlot(-west, near),
    ];
}
/** The ground inside the fence; shadows end there. */
export const ground = plot(426, -1215, 54);

type Row = { west: number; south: number; north: number; tables: number };
export type Table = {
    west: number;
    south: number;
    north: number;
    silver: boolean;
};
export type Farm = {
    rows: readonly Row[];
    tables: readonly Table[];
    /** The silver table the label points to. */
    pinned: Table | null;
    /** Across a row; the height is that of its tube. */
    width: number;
    height: number;
    /** From post to post along a row. */
    step: number;
};

const rowLength = 1090;

/** One table for each plant, as many silver ones as plants where the model was not closer. */
export function farmOf(plants: number, closer: number): Farm {
    const count = Math.round(Math.sqrt(plants));
    const pitch = 840 / count;
    const step = rowLength / Math.ceil(plants / count);
    const before = (row: number) => Math.round((plants * row) / count);
    // The second table from the far end of the last row stands beside the label.
    const pin = Math.min(plants - 1, before(count - 1) + 1);
    const rows: Row[] = [];
    const tables: Table[] = [];
    for (let row = 0; row < count; row++) {
        const west = pitch * (row - (count - 1) / 2);
        const size = before(row + 1) - before(row);
        const south = aslant(west) - (rowLength + size * step) / 2;
        rows.push({ west, south, north: south + size * step, tables: size });
        for (let place = 0; place < size; place++) {
            const index = tables.length;
            // The pinned table turns silver first, then those from the end.
            const rank =
                index === pin ? plants - 1 : index === plants - 1 ? pin : index;
            tables.push({
                west,
                south: south + place * step + 17,
                north: south + (place + 1) * step - 8,
                silver: rank >= closer,
            });
        }
    }
    const width = pitch * groundCover;
    return {
        rows,
        tables,
        pinned: closer < plants ? tables[pin]! : null,
        width,
        height: 0.75 * width,
        step,
    };
}

/** How the rows stand to one sun. */
export type Pose = {
    sin: number;
    cos: number;
    /** The glass's east and west edges, seen from the foot of a row. */
    edges: readonly [Edge, Edge];
    /** The same edges at the height of the tube the glass lies on. */
    under: readonly [Edge, Edge];
    /** Where the shadow of a point falls for each unit of its height. */
    shadow: { west: number; north: number };
};
type Edge = { west: number; up: number };

export function poseOf({ width, height }: Farm, sun: Sun): Pose {
    const sin = Math.sin(sun.tilt);
    const cos = Math.cos(sun.tilt);
    // The table turns around its tube; facing east, its west edge rises.
    const edge = (side: number, lift: number): Edge => ({
        west: (side * width * cos) / 2 - lift * sin,
        up: height + (side * width * sin) / 2 + lift * cos,
    });
    const lift = 0.12 * width;
    const low = Math.max(0.001, sun.up);
    return {
        sin,
        cos,
        edges: [edge(-1, lift), edge(1, lift)],
        under: [edge(-1, 0), edge(1, 0)],
        shadow: { west: sun.east / low, north: -sun.north / low },
    };
}

const cornersOf = (
    { west, south, north }: Table,
    [left, right]: Pose["edges"],
): Quad => [
    project(west + left.west, south, left.up),
    project(west + right.west, south, right.up),
    project(west + right.west, north, right.up),
    project(west + left.west, north, left.up),
];
/** The corners of a table's glass: far left, far right, near right, near left. */
export const glassOf = (table: Table, { edges }: Pose) =>
    cornersOf(table, edges);
/** The same corners at the height of the tube: the lower side of the table. */
export const underOf = (table: Table, { under }: Pose) =>
    cornersOf(table, under);

/** The same corners on the ground, away from the sun. */
export function shadowOf(
    { west, south, north }: Table,
    { edges, shadow }: Pose,
): Quad {
    const cast = ({ west: aside, up }: Edge, from: number) =>
        project(west + aside + up * shadow.west, from + up * shadow.north);
    const [left, right] = edges;
    return [
        cast(left, south),
        cast(right, south),
        cast(right, north),
        cast(left, north),
    ];
}

/** The near end of a row, where its tilt shows. */
export function endOf({ height }: Farm, { west, north }: Row) {
    const near = north - 5;
    const [x, y] = project(west, near, height);
    return { x, y, scale: scaleAt(near) };
}
/** The bar across the near end, a little wider than the glass. */
export const endWidth = ({ width }: Farm) => 1.04 * width;
