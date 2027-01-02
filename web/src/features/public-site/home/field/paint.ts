import type { Sun } from "@/features/public-site/solar";
import { fieldPaint } from "@/styles/tokens";
import {
    endOf,
    endWidth,
    glassOf,
    ground,
    poseOf,
    project,
    shadowOf,
    stage,
    underOf,
    upright,
    type Farm,
    type Point,
    type Pose,
    type Quad,
} from "./farm";

type Context = CanvasRenderingContext2D;
type Colours = (typeof fieldPaint)["day" | "night"];

const limit = (value: number) => Math.min(1, Math.max(0, value));
/** Where the leader to the silver table meets its label. */
export const label = { bend: 810, end: 835, y: 201 };

export function between(a: Point, b: Point, share: number): Point {
    return [a[0] + (b[0] - a[0]) * share, a[1] + (b[1] - a[1]) * share];
}
/** Cuts a table's glass into cells: lines across it and along it. */
export function cells(
    [a, b, c, d]: Quad,
    across: number,
    along: number,
): (readonly [Point, Point])[] {
    const lines: (readonly [Point, Point])[] = [];
    for (let i = 1; i < across; i++)
        lines.push([between(a, d, i / across), between(b, c, i / across)]);
    for (let i = 1; i < along; i++)
        lines.push([between(a, b, i / along), between(d, c, i / along)]);
    return lines;
}

function outline(ctx: Context, [first, ...rest]: readonly Point[]) {
    ctx.moveTo(...first!);
    for (const point of rest) ctx.lineTo(...point);
    ctx.closePath();
}
function line(ctx: Context, a: Point, b: Point) {
    ctx.moveTo(...a);
    ctx.lineTo(...b);
}
function stroke(ctx: Context, colour: string, width: number) {
    ctx.strokeStyle = colour;
    ctx.lineWidth = width;
    ctx.stroke();
}
function fill(ctx: Context, colour: string | CanvasGradient) {
    ctx.fillStyle = colour;
    ctx.fill();
}

function shadows(ctx: Context, farm: Farm, pose: Pose, sun: Sun) {
    if (sun.alt <= 0) return;
    ctx.save();
    ctx.beginPath();
    outline(ctx, ground);
    ctx.clip();
    ctx.globalAlpha = limit(sun.alt / 6);
    ctx.beginPath();
    for (const table of farm.tables) outline(ctx, shadowOf(table, pose));
    fill(ctx, fieldPaint.shadow);
    ctx.beginPath();
    const { west, north } = pose.shadow;
    for (const row of farm.rows)
        for (let post = 0; post <= row.tables; post++) {
            const foot = row.south + post * farm.step;
            line(
                ctx,
                project(row.west, foot),
                project(
                    row.west + west * farm.height,
                    foot + north * farm.height,
                ),
            );
        }
    stroke(ctx, fieldPaint.postShadow, 1.8);
    ctx.restore();
}

function tubes(ctx: Context, { rows, step, height }: Farm, colours: Colours) {
    ctx.beginPath();
    for (const { west, south, north, tables } of rows) {
        line(ctx, project(west, south, height), project(west, north, height));
        for (let post = 0; post <= tables; post++) {
            const foot = south + post * step;
            line(ctx, project(west, foot), project(west, foot, height));
        }
    }
    stroke(ctx, colours.steel, 4.5);
    stroke(ctx, fieldPaint.steelLight, 1.3);
    ctx.fillStyle = colours.steel;
    for (const { west, south, tables } of rows) {
        for (let post = 1; post < tables; post++) {
            const [x, y] = project(west, south + post * step, height);
            ctx.fillRect(x - 3.5, y - 2, 7, 5);
        }
        // The motor that turns the row.
        const middle = south + Math.floor(tables / 2) * step;
        const [x, y] = project(west, middle, height);
        ctx.fillRect(x - 6, y - 3, 12, 9);
    }
}

/** The near and the raised side of a table, between its glass and its lower side. */
function sides(
    ctx: Context,
    [farLeft, farRight, nearRight, nearLeft]: Quad,
    [lowFarLeft, lowFarRight, lowRight, lowLeft]: Quad,
    faceEast: boolean,
) {
    outline(ctx, [nearLeft, nearRight, lowRight, lowLeft]);
    if (faceEast) outline(ctx, [farRight, lowFarRight, lowRight, nearRight]);
    else outline(ctx, [farLeft, nearLeft, lowLeft, lowFarLeft]);
}

/** Where the light runs over the glass: on the side from which it is thrown to the viewer. */
export function glareAt(sun: Sun) {
    const sin = Math.sin(sun.tilt);
    const cos = Math.cos(sun.tilt);
    const facing = limit(sin * sun.east + cos * sun.up);
    return {
        x: stage.width / 2 - 510 * (sun.east - 2 * sin * facing),
        strength:
            limit(sun.alt / 12) *
            (0.22 + 0.31 * limit(2 * cos * facing - sun.up)),
    };
}

function glare(ctx: Context, sun: Sun) {
    const { x, strength } = glareAt(sun);
    const light = ctx.createLinearGradient(x - 250, 255, x + 250, 430);
    for (const [at, colour] of fieldPaint.glare) light.addColorStop(at, colour);
    ctx.globalAlpha = strength;
    fill(ctx, light);
    ctx.globalAlpha = 1;
}

function glass(
    ctx: Context,
    { tables }: Farm,
    faces: readonly Quad[],
    sun: Sun,
    colours: Colours,
) {
    ctx.beginPath();
    for (const [index, face] of faces.entries())
        if (!tables[index]!.silver) outline(ctx, face);
    const blue = ctx.createLinearGradient(0, 120, 0, 550);
    blue.addColorStop(0, colours.glassFar);
    blue.addColorStop(1, colours.glassNear);
    fill(ctx, blue);
    stroke(ctx, colours.edge, 2.6);
    if (sun.alt > 0) glare(ctx, sun);
    stroke(ctx, colours.frame, 1.3);
    ctx.beginPath();
    for (const [index, face] of faces.entries())
        if (tables[index]!.silver) outline(ctx, face);
    fill(ctx, fieldPaint.silver);
    stroke(ctx, fieldPaint.silverFrame, 2.6);
}

function grid(
    ctx: Context,
    faces: readonly Quad[],
    colours: Colours,
    fine: boolean,
) {
    ctx.beginPath();
    for (const face of faces)
        for (const [a, b] of cells(face, 6, 2)) line(ctx, a, b);
    stroke(ctx, colours.grid, 1.1);
    if (!fine) return;
    ctx.beginPath();
    for (const face of faces)
        for (const [a, b] of cells(face, 24, 8)) line(ctx, a, b);
    stroke(ctx, fieldPaint.cells, 0.46);
}

function nearEnds(ctx: Context, farm: Farm, pose: Pose, colours: Colours) {
    const width = endWidth(farm);
    const { height } = farm;
    const bar = (colour: string, y: number, thick: number) => {
        ctx.fillStyle = colour;
        ctx.fillRect(-width / 2, y, width, thick);
    };
    for (const row of farm.rows) {
        const { x, y, scale } = endOf(farm, row);
        ctx.save();
        ctx.translate(x, y);
        ctx.scale(scale, scale * upright);
        ctx.fillStyle = colours.base;
        ctx.fillRect(-6, height - 2, 12, 4);
        ctx.fillStyle = colours.post;
        ctx.fillRect(-4, 0, 8, height);
        ctx.fillStyle = colours.rim;
        ctx.fillRect(-2, 0, 2, height - 1);
        ctx.transform(pose.cos, -pose.sin, pose.sin, pose.cos, 0, 0);
        bar(fieldPaint.module, -5, 6.8);
        bar(fieldPaint.moduleLight, -4, 1.7);
        bar(colours.rim, -5, 2);
        ctx.beginPath();
        ctx.arc(0, 0, 5.2, 0, 2 * Math.PI);
        fill(ctx, fieldPaint.bearing);
        stroke(ctx, colours.rim, 1.6);
        ctx.fillStyle = colours.axle;
        ctx.fillRect(-2, -2, 4, 4);
        ctx.restore();
    }
}

function leader(ctx: Context, [a, , c]: Quad) {
    const [x, y] = between(a, c, 0.5);
    ctx.beginPath();
    ctx.moveTo(x, y);
    ctx.lineTo(label.bend, label.y);
    ctx.lineTo(label.end, label.y);
    stroke(ctx, fieldPaint.silverFrame, 6);
    stroke(ctx, fieldPaint.leader, 2);
    ctx.beginPath();
    ctx.arc(x, y, 6, 0, 2 * Math.PI);
    fill(ctx, fieldPaint.leader);
    stroke(ctx, fieldPaint.silverFrame, 3);
}

/**
 * Draws the rows for one sun. `density`: device pixels for each unit of the picture; `fine` adds
 * the single cells, which take as long as all the rest and are seen only on a large field at rest.
 */
export function paintFarm(
    ctx: Context,
    farm: Farm,
    sun: Sun,
    {
        night,
        fine,
        density,
    }: { night: boolean; fine: boolean; density: number },
) {
    const { canvas } = ctx;
    const width = Math.round(stage.width * density);
    if (canvas.width !== width) {
        canvas.width = width;
        canvas.height = Math.round(stage.height * density);
    }
    ctx.setTransform(density, 0, 0, density, 0, 0);
    ctx.clearRect(0, 0, stage.width, stage.height);
    ctx.lineJoin = "round";
    const colours = night ? fieldPaint.night : fieldPaint.day;
    const pose = poseOf(farm, sun);
    const faces = farm.tables.map((table) => glassOf(table, pose));
    shadows(ctx, farm, pose, sun);
    tubes(ctx, farm, colours);
    ctx.beginPath();
    for (const [index, face] of faces.entries())
        sides(ctx, face, underOf(farm.tables[index]!, pose), pose.sin > 0);
    fill(ctx, colours.side);
    glass(ctx, farm, faces, sun, colours);
    grid(ctx, faces, colours, fine);
    nearEnds(ctx, farm, pose, colours);
    if (farm.pinned) leader(ctx, faces[farm.tables.indexOf(farm.pinned)]!);
}
