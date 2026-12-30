import { landscapePaint as paint } from "@/styles/tokens";
import {
    clamp01,
    mixRgb,
    skyState,
    solarRgba,
    type RGB,
    type SolarPalette,
} from "./solar-palette";
import type { SolarDay, Sun } from "./solar";

type Point = readonly [number, number];
type Vec3 = readonly [east: number, up: number, north: number];
type Quad = readonly [Point, Point, Point, Point];
type Paint = string | CanvasGradient;
type Triangle = readonly [Point, Point, Point];
type Stroke = readonly [Point, Point, number];
type Star = readonly [
    x: number,
    y: number,
    r: number,
    bright: boolean,
    cross: boolean,
];
type HillGeometry = readonly [
    polygon: readonly Point[],
    facets: readonly Triangle[],
];
type Tree = readonly [
    x: number,
    y: number,
    r: number,
    alt: boolean,
    lamp: boolean,
    dots: readonly (readonly [number, number, number])[],
];
type StaticGeometry = readonly [
    stars: readonly Star[],
    clouds: readonly Triangle[],
    duskBack: HillGeometry,
    duskMid: HillGeometry,
    peak: HillGeometry,
    slope: HillGeometry,
    ridge: HillGeometry,
    hill: HillGeometry,
    field: HillGeometry,
    grass: readonly Stroke[],
    trees: readonly Tree[],
    eveningStars: readonly (readonly [number, number, number])[],
    eveningClouds: readonly Triangle[],
];

export type LandscapeSize = Readonly<{ width: number; height: number }>;
export type LandscapeScene =
    | "dusk"
    | readonly [
          path: SolarDay,
          position: Sun,
          time: number,
          rotation: number,
          mountBlend: number,
          south: boolean,
          palette: SolarPalette,
      ];

type Camera3D = readonly [
    pos: Vec3,
    forward: Vec3,
    right: Vec3,
    up: Vec3,
    cx: number,
    cy: number,
    focal: number,
];

type RowTuple = readonly [
    east: number,
    northStart: number,
    northEnd: number,
    step: number,
    chord: number,
    post: number,
];

type BayDraw = readonly [
    gU: readonly (readonly [Point, Point, boolean])[],
    gV: readonly (readonly [Point, Point])[],
    posts: readonly (readonly [Point, Point, Point])[],
    tube: readonly [Point, Point] | null,
    z: number,
    face: number,
    cos: number,
    spec: number,
];

type ProjectedSolarBay = Readonly<{
    pileBase: Point;
    pileTop: Point;
    corners: Quad;
    shadow: Quad;
    worldChordMeters: number;
    worldLengthMeters: number;
    _: BayDraw;
}>;

type ProjectedSolarRow = Readonly<{
    bays: readonly ProjectedSolarBay[];
}>;

const PAL = [
    255, 250, 232, 255, 239, 203, 255, 253, 244, 146, 83, 35, 251, 209, 135,
    153, 83, 35, 255, 215, 144, 46, 36, 22, 255, 242, 214, 193, 202, 185, 229,
    172, 129, 85, 84, 105, 154, 181, 169, 194, 147, 116, 57, 69, 96, 103, 148,
    142, 137, 129, 108, 32, 60, 80, 83, 124, 114, 20, 47, 66, 194, 175, 115,
    202, 150, 81, 35, 59, 67, 39, 78, 78, 13, 36, 52, 148, 169, 171, 48, 71, 86,
    58, 100, 86, 23, 45, 57, 255, 187, 84, 255, 185, 88, 87, 59, 29, 7, 27, 37,
    101, 152, 164, 189, 152, 144, 71, 103, 130, 182, 224, 225, 255, 202, 114,
    135, 160, 180, 44, 96, 114, 44, 73, 104, 255, 225, 161, 109, 137, 148,
];
const pal = (i: number): RGB => [PAL[i * 3]!, PAL[i * 3 + 1]!, PAL[i * 3 + 2]!];

const stagingCanvases = new WeakMap<HTMLCanvasElement, HTMLCanvasElement>();
const duskPalette = skyState(-12);
const RAD = Math.PI / 180;

function makeCamera(
    pos: Vec3,
    yawDeg: number,
    pitchDeg: number,
    cx: number,
    cy: number,
    focal: number,
): Camera3D {
    const yaw = yawDeg * RAD;
    const pitch = pitchDeg * RAD;
    const cp = Math.cos(pitch);
    const sp = Math.sin(pitch);
    const sy = Math.sin(yaw);
    const cyaw = Math.cos(yaw);
    return [
        pos,
        [cp * sy, sp, cp * cyaw],
        [cyaw, 0, -sy],
        [-sp * sy, cp, -sp * cyaw],
        cx,
        cy,
        focal,
    ];
}

const HERO_CAMERA = makeCamera([2, 4.6, 11.5], 154, -5.6, 860, 588, 1280);
const DUSK_CAMERA = makeCamera([2, 4.7, 11.8], 154, -5.7, 855, 596, 1270);

const HERO_ROWS: readonly RowTuple[] = [
    [-2.0, -6, -50, 3.4, 2.15, 1.48],
    [4.3, -5, -56, 3.4, 2.15, 1.48],
    [10.6, -6, -60, 3.5, 2.1, 1.45],
    [16.9, -8, -62, 3.6, 2.05, 1.42],
    [23.2, -10, -58, 3.8, 2.0, 1.4],
    [29.5, -12, -48, 4.0, 1.95, 1.38],
];

const DUSK_ROWS: readonly RowTuple[] = [
    [-2.0, -6, -48, 3.5, 2.15, 1.48],
    [4.3, -5, -52, 3.5, 2.15, 1.48],
    [10.6, -6, -50, 3.6, 2.1, 1.44],
    [23.2, -10, -42, 3.8, 2.0, 1.4],
];

const groundUp = (east: number, north: number) => -0.075 * east - 0.006 * north;
const dot3 = (a: Vec3, b: Vec3) => a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
const sub3 = (a: Vec3, b: Vec3): Vec3 => [
    a[0] - b[0],
    a[1] - b[1],
    a[2] - b[2],
];
const addScaled3 = (
    base: Vec3,
    u: Vec3,
    su: number,
    v?: Vec3,
    sv = 0,
): Vec3 => [
    base[0] + u[0] * su + (v ? v[0] * sv : 0),
    base[1] + u[1] * su + (v ? v[1] * sv : 0),
    base[2] + u[2] * su + (v ? v[2] * sv : 0),
];
const dist3 = (a: Vec3, b: Vec3) =>
    Math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2]);
const normalize3 = (v: Vec3): Vec3 => {
    const len = Math.hypot(v[0], v[1], v[2]) || 1;
    return [v[0] / len, v[1] / len, v[2] / len];
};

function project3D(
    point: Vec3,
    cam: Camera3D,
): readonly [number, number, number] {
    const rel = sub3(point, cam[0]);
    const depth = Math.max(0.45, dot3(rel, cam[1]));
    return [
        cam[4] + (cam[6] * dot3(rel, cam[2])) / depth,
        cam[5] - (cam[6] * dot3(rel, cam[3])) / depth,
        depth,
    ];
}

function projectRowInternal(
    rowIndex: number,
    rotation: number,
    mountBlend: number,
    altitude: number,
    azimuth: number,
    south: boolean,
    dusk: boolean,
    wideFixed: boolean,
): ProjectedSolarBay[] {
    const rows = dusk ? DUSK_ROWS : HERO_ROWS;
    const [eastMeters, northStart, northEnd, bayStep, chordMeters, postMeters] =
        rows[Math.max(0, Math.min(rows.length - 1, rowIndex))]!;
    const cam = dusk ? DUSK_CAMERA : HERO_CAMERA;
    const blend = clamp01(mountBlend);
    const rot = Math.max(-1, Math.min(1, rotation));

    const pitch = (1 - blend) * (south ? -30 : 30) * RAD;
    const roll = blend * rot * 60 * RAD;
    const cp = Math.cos(pitch);
    const sp = Math.sin(pitch);
    const cr = Math.cos(roll);
    const sr = Math.sin(roll);

    const alongU: Vec3 = [0, sp, cp];
    const acrossV: Vec3 = [cr, -sr * cp, sr * sp];
    const normalN: Vec3 = [sr, cr * cp, -cr * sp];

    const altRad = altitude * RAD;
    const azRad = azimuth * RAD;
    const ca = Math.cos(altRad);
    const sunVec: Vec3 = [
        ca * Math.sin(azRad),
        Math.sin(altRad),
        ca * Math.cos(azRad),
    ];
    const sunUp = altitude > 0.3 ? Math.max(0.16, sunVec[1]) : 0;
    const halfChord = wideFixed ? 3.05 : chordMeters * 0.5;
    const halfLen = bayStep * 0.44;
    const tubeHalf = bayStep * 0.5;
    const tubeAxis: Vec3 = [0, -0.006, 1];
    const postOffsets = wideFixed ? [-1.8, 1.8] : [0];
    const rearSign = (south ? -1 : 1) * halfLen * 0.72;

    const bays: ProjectedSolarBay[] = [];
    for (
        let north = northStart, idx = 0;
        north >= northEnd;
        north -= bayStep, idx++
    ) {
        if (wideFixed && idx % 2 === 1) continue;
        const gY = groundUp(eastMeters, north);
        const base3: Vec3 = [eastMeters, gY, north];
        const hinge3: Vec3 = [eastMeters, gY + postMeters, north];
        const [bx, by, depth] = project3D(base3, cam);
        if (depth < 2.2) continue;
        const [hx, hy] = project3D(hinge3, cam);
        const detailed = depth < 38;

        const cNE = addScaled3(hinge3, alongU, halfLen, acrossV, halfChord);
        const cNW = addScaled3(hinge3, alongU, halfLen, acrossV, -halfChord);
        const cSW = addScaled3(hinge3, alongU, -halfLen, acrossV, -halfChord);
        const cSE = addScaled3(hinge3, alongU, -halfLen, acrossV, halfChord);
        const corners3 = [cNE, cNW, cSW, cSE] as const;
        const corners = corners3.map((pt) => {
            const [px, py] = project3D(pt, cam);
            return [px, py] as const;
        }) as unknown as Quad;

        const shadow = corners3.map((pt) => {
            const localGround = groundUp(pt[0], pt[2]);
            const reach =
                sunUp > 0
                    ? Math.min(4.2, Math.max(0, pt[1] - localGround) / sunUp)
                    : 0;
            const ge = pt[0] - sunVec[0] * reach;
            const gn = pt[2] - sunVec[2] * reach;
            const [sx, sy] = project3D(
                [ge, sunUp > 0 ? groundUp(ge, gn) : localGround, gn],
                cam,
            );
            return [sx, sy] as const;
        }) as unknown as Quad;

        const cols = wideFixed ? (detailed ? 6 : 3) : detailed ? 4 : 2;
        const gU: [Point, Point, boolean][] = [];
        const gV: [Point, Point][] = [];
        for (let k = 1; k < cols; k++) {
            const vOff = -halfChord + (2 * halfChord * k) / cols;
            const [ax, ay] = project3D(
                addScaled3(hinge3, alongU, halfLen, acrossV, vOff),
                cam,
            );
            const [zx, zy] = project3D(
                addScaled3(hinge3, alongU, -halfLen, acrossV, vOff),
                cam,
            );
            gU.push([
                [ax, ay],
                [zx, zy],
                k * 2 === cols || (cols === 6 && k % 2 === 0),
            ]);
        }
        if (detailed) {
            for (let j = 1; j < 3; j++) {
                const uOff = -halfLen + (2 * halfLen * j) / 3;
                const [ex, ey] = project3D(
                    addScaled3(hinge3, alongU, uOff, acrossV, halfChord),
                    cam,
                );
                const [wx, wy] = project3D(
                    addScaled3(hinge3, alongU, uOff, acrossV, -halfChord),
                    cam,
                );
                gV.push([
                    [ex, ey],
                    [wx, wy],
                ]);
            }
        }

        const posts = postOffsets.map((eOff) => {
            const e = eastMeters + eOff;
            const gy = groundUp(e, north);
            const top3: Vec3 = [e, gy + postMeters, north];
            const [pbx, pby] = project3D([e, gy, north], cam);
            const [ptx, pty] = project3D(top3, cam);
            const [prx, pry] = project3D(
                addScaled3(top3, alongU, rearSign),
                cam,
            );
            return [
                [pbx, pby],
                [ptx, pty],
                [prx, pry],
            ] as const;
        });

        let tube: readonly [Point, Point] | null = null;
        if (!wideFixed) {
            const [tnx, tny] = project3D(
                addScaled3(hinge3, tubeAxis, tubeHalf),
                cam,
            );
            const [tsx, tsy] = project3D(
                addScaled3(hinge3, tubeAxis, -tubeHalf),
                cam,
            );
            tube = [
                [tnx, tny],
                [tsx, tsy],
            ];
        }

        const viewVec = normalize3(sub3(cam[0], hinge3));
        const face = dot3(normalN, viewVec);
        const cos = altitude > 0 ? Math.max(0, dot3(normalN, sunVec)) : 0;
        const halfVec = normalize3([
            sunVec[0] + viewVec[0],
            sunVec[1] + viewVec[1],
            sunVec[2] + viewVec[2],
        ]);
        const spec =
            altitude > 0 && face > 0
                ? Math.max(0, dot3(normalN, halfVec)) ** 18
                : 0;

        bays.push({
            pileBase: [bx, by],
            pileTop: [hx, hy],
            corners,
            shadow,
            worldChordMeters: dist3(cNE, cNW),
            worldLengthMeters: dist3(cNE, cSE),
            _: [gU, gV, posts, tube, depth, face, cos, spec],
        });
    }

    bays.sort((a, b) => b._[4] - a._[4]);
    return bays;
}

export function projectSolarRow(
    rowIndex: number,
    options: Readonly<{
        rotation: number;
        mountBlend: number;
        altitude: number;
        azimuth: number;
        south?: boolean;
        dusk?: boolean;
    }>,
): ProjectedSolarRow {
    return {
        bays: projectRowInternal(
            rowIndex,
            options.rotation,
            options.mountBlend,
            options.altitude,
            options.azimuth,
            Boolean(options.south),
            Boolean(options.dusk),
            false,
        ),
    };
}

function prng(initial: number) {
    let seed = initial;
    return () =>
        (seed = (Math.imul(1664525, seed) + 1013904223) >>> 0) / 4294967296;
}

function buildHill(
    coords: readonly number[],
    amount: number,
    rand: () => number,
    withFacets: boolean,
): HillGeometry {
    const pts: Point[] = [];
    function section(x: number, y: number, u: number, v: number, a: number) {
        if (u - x < 2.8) {
            pts.push([x, y]);
            return;
        }
        const mx = (x + u) / 2;
        const my = (y + v) / 2 + (rand() - 0.5) * a;
        section(x, y, mx, my, a * 0.63);
        section(mx, my, u, v, a * 0.63);
    }
    for (let i = 2; i < coords.length; i += 2) {
        section(
            coords[i - 2]!,
            coords[i - 1]!,
            coords[i]!,
            coords[i + 1]!,
            amount,
        );
    }
    pts.push([coords.at(-2)!, coords.at(-1)!]);
    const facets: Triangle[] = [];
    if (withFacets) {
        for (let i = 1; i < pts.length; i++) {
            const [x, y] = pts[i]!;
            const [u, v] = pts[i - 1]!;
            if (y < v)
                facets.push([
                    [u, v],
                    [x, y],
                    [x + rand() * 18 + 7, y + rand() * 28 + 9],
                ]);
        }
    }
    return [[...pts, [1440, 740], [0, 740]], facets];
}

let cachedGeometry: StaticGeometry | null = null;

function staticGeometry(): StaticGeometry {
    if (cachedGeometry) return cachedGeometry;

    const starRand = prng(257);
    const stars: Star[] = Array.from({ length: 210 }, () => {
        const x = 620 + starRand() * 820;
        const y = 196 + starRand() * 295;
        const r = starRand();
        return [x, y, 0.25 + r * 1.25, r > 0.8, r > 0.975];
    });

    const cloudRand = prng(521);
    const clouds: Triangle[] = [];
    for (let i = 0; i < 12; i++) {
        const x = 700 + cloudRand() * 740;
        const y = 260 + cloudRand() * 185;
        for (let j = 0; j < 20; j++) {
            const a = cloudRand() * 120;
            const b = cloudRand() * 7;
            clouds.push([
                [x - a, y + b],
                [x + cloudRand() * 145, y + b - 4],
                [x + 14, y + b + cloudRand() * 2],
            ]);
        }
    }

    const duskRand = prng(115);
    const duskBack = buildHill(
        [
            0, 535, 150, 498, 260, 531, 310, 513, 410, 556, 721, 505, 956, 453,
            1440, 388,
        ],
        26,
        duskRand,
        true,
    );
    const duskMid = buildHill(
        [
            0, 589, 91, 555, 218, 545, 309, 543, 399, 561, 590, 535, 710, 521,
            820, 495, 1300, 480, 1440, 438,
        ],
        14,
        duskRand,
        false,
    );

    const terrainRand = prng(317);
    const peak = buildHill(
        [
            0, 660, 560, 604, 709, 518, 822, 477, 886, 492, 1040, 420, 1083,
            424, 1160, 388, 1220, 424, 1292, 407, 1390, 351, 1440, 370,
        ],
        22,
        terrainRand,
        true,
    );
    const slope = buildHill(
        [
            0, 643, 345, 633, 546, 608, 682, 546, 825, 512, 920, 490, 1012, 457,
            1048, 473, 1174, 435, 1220, 469, 1360, 412, 1440, 454,
        ],
        18,
        terrainRand,
        true,
    );
    const ridge = buildHill(
        [
            0, 650, 350, 638, 467, 609, 704, 559, 889, 520, 945, 509, 1097, 519,
            1202, 480, 1345, 455, 1440, 425,
        ],
        12,
        terrainRand,
        false,
    );
    const hill = buildHill(
        [
            0, 637, 157, 643, 438, 621, 537, 594, 650, 559, 803, 540, 995, 529,
            1140, 514, 1270, 507, 1440, 479,
        ],
        8,
        terrainRand,
        false,
    );

    const fieldRand = prng(733);
    const field = buildHill(
        [0, 653, 318, 626, 645, 582, 958, 549, 1440, 496],
        6,
        fieldRand,
        false,
    );
    const grass: Stroke[] = Array.from({ length: 1700 }, () => {
        const x = fieldRand() * 1440;
        const y = 660 - x * 0.11 + fieldRand() * 130;
        return [[x, y], [x + fieldRand() * 33, y - 2], fieldRand() * 1.6];
    });

    const treeRand = prng(911);
    const trees: Tree[] = Array.from({ length: 420 }, (_, i) => {
        const x = treeRand() * 1450;
        const y = 655 - x * 0.107 + treeRand() * 9 - 4;
        const r = treeRand() ** 4 * 9 + 2;
        const dots = Array.from(
            { length: 8 },
            () =>
                [
                    x + (treeRand() - 0.5) * r * 0.85,
                    y - r * (0.25 + treeRand() * 1.65),
                    r * 0.26,
                ] as const,
        );
        return [x, y, r, i % 2 === 1, i % 11 === 0, dots];
    });

    const eveningRand = prng(409);
    const eveningStars = Array.from(
        { length: 84 },
        () =>
            [
                eveningRand() * 1440,
                260 + eveningRand() * 145,
                eveningRand() * 1.1,
            ] as const,
    );
    const eveningClouds: Triangle[] = Array.from({ length: 55 }, () => {
        const x = eveningRand() * 1440;
        const y = 393 + eveningRand() * 125;
        return [
            [x, y],
            [x + eveningRand() * 175, y - 3],
            [x + eveningRand() * 50, y + eveningRand() * 5],
        ];
    });

    cachedGeometry = [
        stars,
        clouds,
        duskBack,
        duskMid,
        peak,
        slope,
        ridge,
        hill,
        field,
        grass,
        trees,
        eveningStars,
        eveningClouds,
    ];
    return cachedGeometry;
}

function poly(
    c: CanvasRenderingContext2D,
    color: Paint,
    points: readonly Point[],
    stroke = 0,
) {
    c.beginPath();
    for (const [x, y] of points) c.lineTo(x, y);
    if (stroke) {
        c.lineWidth = stroke;
        c.strokeStyle = color;
        c.stroke();
    } else {
        c.closePath();
        c.fillStyle = color;
        c.fill();
    }
}

function openPoly(
    c: CanvasRenderingContext2D,
    color: Paint,
    points: readonly Point[],
    stroke: number,
) {
    c.beginPath();
    for (const [x, y] of points) c.lineTo(x, y);
    c.lineWidth = stroke;
    c.strokeStyle = color;
    c.stroke();
}

function dot(
    c: CanvasRenderingContext2D,
    x: number,
    y: number,
    r: number,
    color: Paint,
    line = 0,
) {
    c.beginPath();
    c.arc(x, y, r, 0, Math.PI * 2);
    if (line) {
        c.lineWidth = line;
        c.strokeStyle = color;
        c.stroke();
    } else {
        c.fillStyle = color;
        c.fill();
    }
}

function linearGrad(
    c: CanvasRenderingContext2D,
    x: number,
    y: number,
    x2: number,
    y2: number,
    ...stops: string[]
) {
    const grad = c.createLinearGradient(x, y, x2, y2);
    stops.forEach((s, i) => grad.addColorStop(i / (stops.length - 1), s));
    return grad;
}

function drawHill(
    c: CanvasRenderingContext2D,
    hill: HillGeometry,
    color: string,
    shadow?: string,
) {
    poly(c, color, hill[0]);
    if (!shadow) return;
    for (const facet of hill[1]) poly(c, shadow, facet);
}

function fillBox(
    c: CanvasRenderingContext2D,
    color: Paint,
    x: number,
    y: number,
    w: number,
    h: number,
) {
    c.fillStyle = color;
    c.fillRect(x, y, w, h);
}

function drawReadingVeil(
    c: CanvasRenderingContext2D,
    p: SolarPalette,
    mobile: boolean,
    top: number,
) {
    const solid = solarRgba(p.veil);
    const clear = solarRgba(p.veil, 0);
    if (mobile) {
        fillBox(c, solid, 590, top, 850, Math.max(0, 275 - top));
        fillBox(
            c,
            linearGrad(
                c,
                0,
                273,
                0,
                325,
                solid,
                solarRgba(p.veil, 0.68),
                clear,
            ),
            590,
            273,
            850,
            52,
        );
        return;
    }

    fillBox(c, solid, 0, top, 765, 670 - top);
    fillBox(c, solid, 0, top, 1440, Math.max(0, 102 - top));
    fillBox(
        c,
        linearGrad(
            c,
            765,
            0,
            1130,
            0,
            solid,
            solarRgba(p.veil, 0.86),
            solarRgba(p.veil, 0.38),
            clear,
        ),
        765,
        top,
        370,
        670 - top,
    );
    fillBox(
        c,
        linearGrad(c, 0, 100, 0, 196, solid, solarRgba(p.veil, 0.62), clear),
        0,
        100,
        1440,
        96,
    );
}

function drawSkyStars(
    c: CanvasRenderingContext2D,
    stars: readonly Star[],
    starsAlpha: number,
    mobile: boolean,
) {
    if (starsAlpha <= 0.01) return;
    c.save();
    c.beginPath();
    if (mobile) c.rect(590, 325, 850, 200);
    else c.rect(1130, 196, 310, 320);
    c.clip();
    for (const [x, y, r, bright, cross] of stars) {
        dot(c, x, y, r, solarRgba(pal(0), starsAlpha * (bright ? 0.82 : 0.46)));
        if (cross && starsAlpha > 0.2) {
            const beam = solarRgba(pal(1), starsAlpha);
            openPoly(
                c,
                beam,
                [
                    [x - 4, y],
                    [x + 4, y],
                ],
                0.7,
            );
            openPoly(
                c,
                beam,
                [
                    [x, y - 5],
                    [x, y + 5],
                ],
                0.7,
            );
        }
    }
    c.restore();
}

function drawSunArc(
    c: CanvasRenderingContext2D,
    path: SolarDay,
    p: SolarPalette,
    mobile: boolean,
    width: number,
    sx: number,
    sy: number,
    sunX: number,
    xAt: (t: number) => number,
    yAt: (t: number, a: number) => number,
) {
    const [, , twilight, , , sunAlpha, skyMid] = p._;
    const pathColor = solarRgba(mixRgb(pal(3), pal(4), twilight), 0.65);
    const markColor = solarRgba(mixRgb(pal(5), pal(6), twilight));
    const hourColor = solarRgba(p.polarity === "dark" ? pal(8) : pal(7));
    const hourHalo = solarRgba(p.veil, 0.78);

    if (path.samples.length > 1) {
        c.setLineDash([4, 5]);
        openPoly(
            c,
            pathColor,
            path.samples.map(([t, a]) => [xAt(t), yAt(t, a)]),
            1.25,
        );
        c.setLineDash([]);
    }
    for (const [t, a] of path.samples) {
        if (t % 60 === 0) {
            const px = xAt(t);
            const py = yAt(t, a);
            dot(c, px, py, 3.1, markColor);
            dot(
                c,
                px,
                py,
                1.8,
                solarRgba(mixRgb(p.skyTop, skyMid, clamp01(py / 380))),
            );
        }
    }
    const fontPx = mobile ? Math.ceil(11500 / width) : 13;
    c.font = `550 ${fontPx}px DM, sans-serif`;
    c.textAlign = "center";
    c.textBaseline = "middle";
    for (const [t, a] of path.samples) {
        if (
            t % 180 ||
            a < path.high * 0.24 ||
            (sunAlpha > 0.2 && Math.abs(xAt(t) - sunX) < 85)
        )
            continue;
        const x = xAt(t);
        const y = yAt(t, a);
        const lx = x + (x > 1040 ? 1 : -1) * (mobile ? 23 : 15);
        const ly = y - (mobile ? 22 : 15) - fontPx * 0.32;
        c.save();
        c.translate(lx, ly);
        c.scale(1, sx / sy);
        if (twilight > 0.15) {
            dot(c, 0, 0, fontPx * 0.85, hourHalo);
        }
        c.fillStyle = hourColor;
        c.fillText(String(t / 60).padStart(2, "0"), 0, 0);
        c.restore();
    }
}

function drawSky(
    c: CanvasRenderingContext2D,
    geom: StaticGeometry,
    scene: Exclude<LandscapeScene, "dusk">,
    mobile: boolean,
    width: number,
    sx: number,
    sy: number,
    top: number,
) {
    const [path, position, time, , , , p] = scene;
    const [, , twilight, starsAlpha, , sunAlpha, skyMid, skyLow, horizon] = p._;
    const skyStart = mobile ? 275 : 0;
    fillBox(
        c,
        linearGrad(
            c,
            0,
            skyStart,
            0,
            525,
            solarRgba(p.skyTop),
            solarRgba(skyMid),
            solarRgba(skyLow),
            solarRgba(horizon),
        ),
        mobile ? 590 : 0,
        Math.min(top, skyStart),
        1440,
        675 - Math.min(top, skyStart),
    );

    const xStart = mobile ? 686 : 765;
    const span = Math.max(1, path.set - path.rise);
    const xAt = (t: number) =>
        xStart + ((1365 - xStart) * (t - path.rise)) / span;
    const yAt = (t: number, a: number) => {
        const u = a / Math.max(1, path.high);
        const lift = mobile ? 250 * u - 74 * Math.max(0, u) ** 3 : 282 * u;
        return (
            486 - 92 * Math.pow(Math.max(0, (xAt(t) - 1065) / 300), 2) - lift
        );
    };
    const sunX = xAt(time);
    const sunY = yAt(time, position.altitude);

    drawSkyStars(c, geom[0], starsAlpha, mobile);

    if (sunAlpha > 0.01) {
        c.save();
        c.globalAlpha = sunAlpha;
        const glow = c.createRadialGradient(sunX, sunY, 35, sunX, sunY, 300);
        glow.addColorStop(0, paint.halo);
        glow.addColorStop(1, paint.transparentHalo);
        fillBox(c, glow, 540, mobile ? 140 : 60, 900, 520);
        c.restore();
    }

    const cloudAlpha = 0.2 * (1 - twilight);
    if (cloudAlpha > 0.01) {
        const cloudColor = solarRgba(pal(2), cloudAlpha);
        for (const tri of geom[1]) poly(c, cloudColor, tri);
    }

    drawReadingVeil(c, p, mobile, top);
    drawSunArc(c, path, p, mobile, width, sx, sy, sunX, xAt, yAt);

    if (sunAlpha > 0.01 && path.samples.length > 0) {
        const radius = mobile ? 58 : 57;
        c.save();
        c.globalAlpha = sunAlpha;
        c.translate(sunX, sunY);
        c.scale(1, sx / sy);
        drawSun(c, radius);
        c.restore();
    }
}

export function drawSun(c: CanvasRenderingContext2D, radius: number) {
    for (let i = 0; i < 72; i++) {
        const a = (i * Math.PI) / 36;
        const u = Math.cos(a);
        const v = Math.sin(a);
        const n = radius + (i % 6 ? 17 : 22);
        openPoly(
            c,
            i % 6 ? paint.tick : paint.longTick,
            [
                [u * (radius + 12), v * (radius + 12)],
                [u * n, v * n],
            ],
            1,
        );
    }
    dot(c, 0, 0, radius + 10, paint.ring, 0.85);
    dot(
        c,
        0,
        0,
        radius,
        linearGrad(
            c,
            0,
            -radius,
            0,
            radius,
            paint.discTop,
            paint.discCentre,
            paint.discBase,
        ),
    );
}

function drawWindFarm(c: CanvasRenderingContext2D, sx: number, sy: number) {
    for (const [x, y, r] of [
        [29, 590, 40],
        [105, 567, 52],
        [218, 559, 79],
        [326, 552, 50],
        [384, 568, 35],
    ] as const) {
        const hub = y - r * 1.6;
        poly(c, paint.nightRidge, [
            [x - 4, y],
            [x - 1.8, hub],
            [x + 1.8, hub],
            [x + 5, y],
        ]);
        poly(c, paint.afterglow, [
            [x + 4, y],
            [x + 1, hub],
            [x + 2, hub],
            [x + 5, y],
        ]);
        c.save();
        c.translate(x, hub);
        c.scale(1, sx / sy);
        c.rotate(x);
        for (let n = 0; n < 3; n++) {
            c.rotate((Math.PI * 2) / 3);
            poly(c, paint.nightRidge, [
                [0, 0],
                [-r * 0.052, -r * 0.21],
                [-r * 0.016, -r * 0.68],
                [1, -r],
                [r * 0.02, -r * 0.19],
                [0, 0],
            ]);
        }
        c.restore();
        dot(c, x, hub, r * 0.062, paint.nightHill);
        dot(c, x + 1, hub - 1, 1.7, paint.lamp);
    }
}

function drawTerrain(
    c: CanvasRenderingContext2D,
    geom: StaticGeometry,
    p: SolarPalette,
    dusk: boolean,
    sx: number,
    sy: number,
) {
    const [, warm, twilight] = p._;
    c.save();
    if (dusk) {
        drawHill(c, geom[2], paint.horizon, paint.snow);
        drawHill(c, geom[3], paint.nightSlope);
        drawWindFarm(c, sx, sy);
    } else {
        c.beginPath();
        c.moveTo(0, 631);
        c.bezierCurveTo(420, 641, 490, 624, 640, 553);
        c.lineTo(750, 370);
        c.lineTo(1440, 200);
        c.lineTo(1440, 750);
        c.lineTo(0, 750);
        c.clip();
    }

    const triMix = (i: number) =>
        solarRgba(
            mixRgb(mixRgb(pal(i), pal(i + 1), warm), pal(i + 2), twilight),
        );

    drawHill(c, geom[4], triMix(9), paint.snow);
    drawHill(c, geom[5], triMix(12), paint.rock);
    drawHill(c, geom[6], triMix(15));
    drawHill(c, geom[7], solarRgba(mixRgb(pal(18), pal(19), twilight)));
    c.restore();

    drawHill(c, geom[8], triMix(20));
    const grass = geom[9];
    for (let i = 0; i < grass.length; i++) {
        const [a, b, w] = grass[i]!;
        openPoly(c, i % 2 ? paint.straw : paint.grass, [a, b], w);
    }
}

function drawPylon(
    c: CanvasRenderingContext2D,
    metal: string,
    x: number,
    y: number,
    s: number,
) {
    c.save();
    c.translate(x, y);
    c.scale(s, s);
    openPoly(
        c,
        metal,
        [
            [-11, 0],
            [-4, -40],
            [-4, -96],
            [0, -115],
            [4, -96],
            [4, -40],
            [11, 0],
        ],
        1.6,
    );
    for (let i = 0; i < 9; i++) {
        const a = i * 11;
        const b = a + 11;
        const w = Math.max(4, 11 - a * 0.18);
        const v = Math.max(4, 11 - b * 0.18);
        for (const d of [-1, 1])
            openPoly(
                c,
                metal,
                [
                    [w * d, -a],
                    [-d * v, -b],
                ],
                1,
            );
    }
    for (const [a, w] of [
        [-60, 24],
        [-78, 19],
        [-94, 15],
    ] as const) {
        openPoly(
            c,
            metal,
            [
                [0, a - 6],
                [w, a],
                [-w, a],
                [0, a - 6],
            ],
            1.6,
        );
        for (const d of [-1, 1])
            openPoly(
                c,
                metal,
                [
                    [w * d, a],
                    [w * d, a + 6],
                ],
                1.8,
            );
    }
    c.restore();
}

function drawSkyline(
    c: CanvasRenderingContext2D,
    geom: StaticGeometry,
    p: SolarPalette,
    metal: string,
) {
    const [, , twilight, , lampAlpha] = p._;
    const towers: readonly [number, number, number][] = [
        [390, 619, 0.25],
        [580, 593, 0.37],
        [792, 570, 0.72],
        [951, 555, 0.43],
        [1070, 542, 0.28],
        [1160, 532, 0.2],
    ];
    for (let i = 0; i < towers.length; i++) {
        const [x, y, s] = towers[i]!;
        drawPylon(c, metal, x, y, s);
        if (!i) continue;
        const [u, v, r] = towers[i - 1]!;
        for (const [a, w] of [
            [-54, 24],
            [-88, -15],
            [-54, -24],
            [-72, 19],
        ] as const) {
            c.beginPath();
            c.moveTo(u + w * r, v + a * r);
            c.quadraticCurveTo(
                (u + x) / 2,
                (v + y + a * (s + r)) / 2 + 35 * s,
                x + w * s,
                y + a * s,
            );
            c.strokeStyle = metal;
            c.lineWidth = 0.8 * s + 0.15;
            c.stroke();
        }
    }

    const treeColor = solarRgba(mixRgb(pal(27), pal(28), twilight));
    const lampGlow = solarRgba(pal(29), 0.2 * lampAlpha);
    const lampCore = solarRgba(pal(30), lampAlpha);

    for (const [tx, ty, tr, alt, lamp, dots] of geom[10]) {
        c.fillStyle = alt ? metal : treeColor;
        c.beginPath();
        c.ellipse(tx, ty - tr, tr * 0.43, tr * 1.4, 0, 0, 6.29);
        c.fill();
        for (const [dx, dy, dr] of dots) dot(c, dx, dy, dr, c.fillStyle);
        if (lamp && lampAlpha > 0.01) {
            dot(c, tx, ty, 6, lampGlow);
            dot(c, tx, ty, 1.75, lampCore);
        }
    }
}

function drawPosts(
    c: CanvasRenderingContext2D,
    posts: readonly (readonly [Point, Point, Point])[],
    z: number,
    metal: string,
    rimColor: string,
    tube: readonly [Point, Point] | null,
) {
    const postWidth = Math.max(1.1, Math.min(5.2, 62 / z));
    for (const [base, top, rear] of posts) {
        openPoly(c, metal, [base, top], postWidth);
        if (z < 34) {
            openPoly(
                c,
                rimColor,
                [
                    [base[0] - postWidth * 0.28, base[1]],
                    [top[0] - postWidth * 0.28, top[1]],
                ],
                Math.max(0.5, postWidth * 0.28),
            );
        }
        if (!tube) {
            openPoly(
                c,
                metal,
                [
                    [
                        base[0] * 0.38 + top[0] * 0.62,
                        base[1] * 0.38 + top[1] * 0.62,
                    ],
                    rear,
                ],
                Math.max(0.85, postWidth * 0.66),
            );
        }
    }
    if (tube) {
        openPoly(c, metal, tube, Math.max(0.9, postWidth * 0.78));
        if (z < 36) {
            const top = posts[0]![1];
            dot(
                c,
                top[0],
                top[1],
                Math.max(1.2, postWidth * 0.65),
                paint.frame,
            );
        }
    }
}

function drawSolarField3D(
    c: CanvasRenderingContext2D,
    p: SolarPalette,
    metal: string,
    altitude: number,
    azimuth: number,
    rotation: number,
    blend: number,
    south: boolean,
    dusk: boolean,
) {
    const [, warm, twilight, , , sunAlpha] = p._;
    const rowCount = (dusk ? DUSK_ROWS : HERO_ROWS).length;
    const shadowAlpha = 0.3 + 0.08 * (1 - twilight);
    const shadowRgb = mixRgb(pal(31), pal(32), twilight);
    const skyReflectRgb = mixRgb(
        mixRgb(pal(33), pal(34), warm * 0.75),
        pal(35),
        twilight,
    );
    const glassBaseRgb = mixRgb(pal(39), pal(40), twilight);
    const glintRgb = mixRgb(mixRgb(pal(36), pal(37), warm), pal(38), twilight);
    const backShade = solarRgba(
        mixRgb(
            mixRgb(pal(25), pal(26), twilight),
            pal(24),
            0.28 + 0.3 * twilight,
        ),
    );
    const rimRgb = mixRgb(pal(41), pal(42), twilight);
    const rimColor = solarRgba(rimRgb);
    const pileRim = solarRgba(rimRgb, 0.35);

    const passes: [boolean, number, number][] = [];
    if (blend < 0.99) passes.push([true, 0, 1 - blend]);
    if (blend > 0.01) passes.push([false, 1, blend]);

    for (let r = rowCount - 1; r >= 0; r--) {
        for (const [wide, mBlend, alpha] of passes) {
            const bays = projectRowInternal(
                r,
                rotation,
                mBlend,
                altitude,
                azimuth,
                south,
                dusk,
                wide,
            );
            const shColor = solarRgba(shadowRgb, shadowAlpha * alpha);
            for (const bay of bays) poly(c, shColor, bay.shadow);
            c.save();
            c.globalAlpha = alpha;
            for (const bay of bays) {
                const { corners } = bay;
                const [gU, gV, posts, tube, z, face, cos, spec] = bay._;
                const frontVisible = face >= 0;
                if (frontVisible) drawPosts(c, posts, z, metal, pileRim, tube);

                const thickness = Math.max(0.8, Math.min(3.4, 34 / z));
                poly(
                    c,
                    paint.frame,
                    corners.map(([x, y]) => [x, y + thickness]),
                );

                if (frontVisible) {
                    const faceRgb = mixRgb(
                        glassBaseRgb,
                        skyReflectRgb,
                        Math.min(1, 0.18 + cos * 0.62 + sunAlpha * 0.14),
                    );
                    const specMix = Math.min(
                        0.92,
                        spec * (0.45 + 0.55 * sunAlpha),
                    );
                    const litFace = mixRgb(faceRgb, glintRgb, specMix);
                    const [c0, c1, c2, c3] = corners;
                    poly(
                        c,
                        linearGrad(
                            c,
                            (c0[0] + c1[0]) * 0.5,
                            (c0[1] + c1[1]) * 0.5,
                            (c2[0] + c3[0]) * 0.5,
                            (c2[1] + c3[1]) * 0.5,
                            solarRgba(mixRgb(litFace, glintRgb, 0.18)),
                            solarRgba(litFace),
                            paint.module,
                        ),
                        corners,
                    );
                    if (specMix > 0.08 && z < 42) {
                        c.save();
                        c.globalAlpha = alpha * specMix * 0.65;
                        poly(c, paint.reflection, corners);
                        c.restore();
                    }
                    for (const [a, b, major] of gU) {
                        openPoly(
                            c,
                            major ? paint.rail : paint.rowWire,
                            [a, b],
                            major ? 1.15 : 0.55,
                        );
                    }
                    for (const [a, b] of gV)
                        openPoly(c, paint.cellWire, [a, b], 0.62);
                    openPoly(c, paint.seam, [...corners, corners[0]], 0.75);
                    openPoly(c, rimColor, [corners[0], corners[3]], 1.25);
                } else {
                    poly(c, backShade, corners);
                    for (const [a, b] of gV) openPoly(c, metal, [a, b], 0.9);
                    openPoly(c, metal, [...corners, corners[0]], 0.85);
                    drawPosts(c, posts, z, metal, pileRim, tube);
                }
            }
            c.restore();
        }
    }
}

function drawEvening(
    c: CanvasRenderingContext2D,
    geom: StaticGeometry,
    sx: number,
    sy: number,
) {
    fillBox(
        c,
        linearGrad(
            c,
            0,
            260,
            0,
            630,
            paint.midnight,
            paint.twilight,
            paint.sunset,
            paint.afterglow,
            paint.discCentre,
        ),
        0,
        260,
        1440,
        480,
    );
    for (const [x, y, r] of geom[11]) dot(c, x, y, r, paint.starlight);
    for (const tri of geom[12]) poly(c, paint.straw, tri);
    const light = c.createRadialGradient(693, 507, 20, 693, 507, 308);
    light.addColorStop(0, paint.halo);
    light.addColorStop(1, paint.transparentHalo);
    fillBox(c, light, 0, 260, 1440, 480);
    c.save();
    c.translate(693, 497);
    c.scale(1, sx / sy);
    dot(c, 0, 0, 36, paint.moon);
    c.restore();
}

function drawStation(
    c: CanvasRenderingContext2D,
    x: number,
    y: number,
    w: number,
    room: boolean,
) {
    const height = room ? 71 : 48;
    c.save();
    c.translate(x, y);
    poly(c, paint.nightSteel, [
        [0, 0],
        [0, -height],
        [w, -height - 8],
        [w, -7],
    ]);
    poly(c, paint.nightSlope, [
        [0, 0],
        [-29, -10],
        [-29, -height - 8],
        [0, -height],
    ]);
    poly(c, paint.rock, [
        [-29, -height - 8],
        [w - 25, -height - 16],
        [w + 5, -height - 8],
        [0, -height],
    ]);
    for (let i = 8; i < w - 10; i += 18) {
        const top = -height - (8 * i) / w + 9;
        if (room) {
            fillBox(
                c,
                i % 4 === 0 ? paint.afterglow : paint.lamp,
                i,
                top,
                15,
                24,
            );
            fillBox(c, paint.nightHill, i, top + 7, 15, 2);
            const glow = c.createRadialGradient(
                i + 7,
                top + 10,
                6,
                i + 7,
                top + 10,
                45,
            );
            glow.addColorStop(0, paint.lampGlow);
            glow.addColorStop(1, paint.transparentHalo);
            dot(c, i + 7, top + 10, 45, glow);
            fillBox(c, paint.nightRidge, i, top + 33, 15, 3);
        } else {
            fillBox(c, paint.nightRidge, i, top, 16, 34);
            for (let j = 0; j < 6; j++)
                fillBox(c, paint.nightSteel, i + 3, top + 5 + j * 3, 10, 1);
            dot(c, i + 9, top + 26, 1.4, paint.lamp);
        }
    }
    openPoly(
        c,
        paint.starlight,
        [
            [0, -height],
            [w, -height - 8],
        ],
        1.5,
    );
    c.restore();
}

export function landscape(
    canvas: HTMLCanvasElement,
    scene: LandscapeScene,
    size: LandscapeSize,
    view: "full" | "field" = "full",
): boolean {
    const { width, height } = size;
    if (width <= 0 || height <= 0) return false;

    const dusk = scene === "dusk";
    const mobile = !dusk && width <= 740;
    const dpr = typeof devicePixelRatio === "number" ? devicePixelRatio : 1;
    const scale = Math.min(
        dpr,
        2,
        2400 / width,
        Math.sqrt(3_000_000 / (width * height)),
    );
    const pixelW = Math.max(1, Math.round(width * scale));
    const pixelH = Math.max(1, Math.round(height * scale));

    let staging = stagingCanvases.get(canvas);
    if (!staging) {
        staging = document.createElement("canvas");
        stagingCanvases.set(canvas, staging);
    }
    if (staging.width !== pixelW) staging.width = pixelW;
    if (staging.height !== pixelH) staging.height = pixelH;

    const c = staging.getContext("2d", { alpha: false });
    const visible = canvas.getContext("2d", { alpha: false });
    if (!c || !visible) return false;

    const geom = staticGeometry();
    const palette = dusk ? duskPalette : scene[6];
    const { altitude, azimuth } = dusk
        ? { altitude: -12, azimuth: 0 }
        : scene[1];
    const rotation = dusk ? 0 : scene[3];
    const mountBlend = dusk ? 0 : scene[4];
    const south = dusk ? false : scene[5];

    const sx = pixelW / (mobile ? 850 : 1440);
    const sy =
        view === "field"
            ? pixelH / 250
            : mobile
              ? sx * 0.9
              : pixelH / (dusk ? 480 : 740);
    const left = mobile ? 590 : 0;
    const top = 740 - pixelH / sy;
    c.setTransform(sx, 0, 0, sy, -left * sx, -top * sy);

    fillBox(
        c,
        solarRgba(dusk ? palette.skyTop : palette.veil),
        left,
        top,
        1440,
        741 - top,
    );

    if (dusk) drawEvening(c, geom, sx, sy);
    else if (view === "full")
        drawSky(c, geom, scene, mobile, width, sx, sy, top);

    drawTerrain(c, geom, palette, dusk, sx, sy);
    const metal = solarRgba(mixRgb(pal(23), pal(24), palette._[2]));
    drawSkyline(c, geom, palette, metal);

    if (dusk) {
        drawStation(c, 470, 628, 151, false);
        drawStation(c, 1136, 555, 164, true);
    }

    drawSolarField3D(
        c,
        palette,
        metal,
        altitude,
        azimuth,
        rotation,
        mountBlend,
        south,
        dusk,
    );

    if (canvas.width !== pixelW) canvas.width = pixelW;
    if (canvas.height !== pixelH) canvas.height = pixelH;
    visible.setTransform(1, 0, 0, 1, 0, 0);
    visible.drawImage(staging, 0, 0);
    return true;
}
