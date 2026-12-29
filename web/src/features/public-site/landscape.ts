import { landscapePaint as paint } from "@/styles/tokens";
import {
    landscapeRgb as rgb,
    mixRgb,
    skyState,
    solarRgba,
    type SolarPalette,
} from "./solar-palette";
import type { SolarDay, Sun } from "./solar";

type Point = readonly [number, number];
type Paint = string | CanvasGradient;
type Triangle = readonly [Point, Point, Point];
type Stroke = readonly [Point, Point, number];
type Star = Readonly<{
    x: number;
    y: number;
    r: number;
    bright: boolean;
    cross: boolean;
}>;
type HillGeometry = Readonly<{
    polygon: readonly Point[];
    facets: readonly Triangle[];
}>;
type Tree = Readonly<{
    x: number;
    y: number;
    r: number;
    alt: boolean;
    lamp: boolean;
    dots: readonly (readonly [number, number, number])[];
}>;
type StaticGeometry = Readonly<{
    stars: readonly Star[];
    clouds: readonly Triangle[];
    duskBack: HillGeometry;
    duskMid: HillGeometry;
    peak: HillGeometry;
    slope: HillGeometry;
    ridge: HillGeometry;
    hill: HillGeometry;
    field: HillGeometry;
    grass: readonly Stroke[];
    trees: readonly Tree[];
    eveningStars: readonly (readonly [number, number, number])[];
    eveningClouds: readonly Triangle[];
}>;

export type LandscapeSize = Readonly<{ width: number; height: number }>;
export type LandscapeScene =
    | "dusk"
    | Readonly<{
          path: SolarDay;
          position: Sun;
          time: number;
          rotation: number;
          palette: SolarPalette;
      }>;

const stagingCanvases = new WeakMap<HTMLCanvasElement, HTMLCanvasElement>();
const duskPalette = skyState(-12);

function prng(initial: number) {
    let seed = initial;
    return () =>
        (seed = (Math.imul(1664525, seed) + 1013904223) >>> 0) / 4294967296;
}

function buildRidge(
    nodes: readonly Point[],
    amount: number,
    grain: number,
    rand: () => number,
): Point[] {
    const out: Point[] = [];
    function section([x, y]: Point, [u, v]: Point, a: number) {
        if (u - x < grain) {
            out.push([x, y]);
            return;
        }
        const mid: Point = [(x + u) / 2, (y + v) / 2 + (rand() - 0.5) * a];
        section([x, y], mid, a * 0.63);
        section(mid, [u, v], a * 0.63);
    }
    for (let i = 1; i < nodes.length; i++)
        section(nodes[i - 1]!, nodes[i]!, amount);
    out.push(nodes.at(-1)!);
    return out;
}

function buildHill(
    nodes: readonly Point[],
    amount: number,
    rand: () => number,
    withFacets: boolean,
): HillGeometry {
    const pts = buildRidge(nodes, amount, 2.8, rand);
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
    return {
        polygon: [...pts, [1440, 740], [0, 740]],
        facets,
    };
}

let cachedGeometry: StaticGeometry | null = null;

function staticGeometry(): StaticGeometry {
    if (cachedGeometry) return cachedGeometry;

    const starRand = prng(257);
    const stars: Star[] = Array.from({ length: 162 }, () => {
        const x = 700 + starRand() * 780;
        const y = 110 + starRand() * 360;
        const r = starRand();
        return {
            x,
            y,
            r: 0.25 + r * 1.25,
            bright: r > 0.8,
            cross: r > 0.975,
        };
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
            [0, 535],
            [150, 498],
            [260, 531],
            [310, 513],
            [410, 556],
            [721, 505],
            [956, 453],
            [1440, 388],
        ],
        26,
        duskRand,
        true,
    );
    const duskMid = buildHill(
        [
            [0, 589],
            [91, 555],
            [218, 545],
            [309, 543],
            [399, 561],
            [590, 535],
            [710, 521],
            [820, 495],
            [1300, 480],
            [1440, 438],
        ],
        14,
        duskRand,
        false,
    );

    const terrainRand = prng(317);
    const peak = buildHill(
        [
            [0, 660],
            [560, 604],
            [709, 518],
            [822, 477],
            [886, 492],
            [1040, 420],
            [1083, 424],
            [1160, 388],
            [1220, 424],
            [1292, 407],
            [1390, 351],
            [1440, 370],
        ],
        22,
        terrainRand,
        true,
    );
    const slope = buildHill(
        [
            [0, 643],
            [345, 633],
            [546, 608],
            [682, 546],
            [825, 512],
            [920, 490],
            [1012, 457],
            [1048, 473],
            [1174, 435],
            [1220, 469],
            [1360, 412],
            [1440, 454],
        ],
        18,
        terrainRand,
        true,
    );
    const ridge = buildHill(
        [
            [0, 650],
            [350, 638],
            [467, 609],
            [704, 559],
            [889, 520],
            [945, 509],
            [1097, 519],
            [1202, 480],
            [1345, 455],
            [1440, 425],
        ],
        12,
        terrainRand,
        false,
    );
    const hill = buildHill(
        [
            [0, 637],
            [157, 643],
            [438, 621],
            [537, 594],
            [650, 559],
            [803, 540],
            [995, 529],
            [1140, 514],
            [1270, 507],
            [1440, 479],
        ],
        8,
        terrainRand,
        false,
    );

    const fieldRand = prng(733);
    const field = buildHill(
        [
            [0, 653],
            [318, 626],
            [645, 582],
            [958, 549],
            [1440, 496],
        ],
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
        return { x, y, r, alt: i % 2 === 1, lamp: i % 11 === 0, dots };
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

    cachedGeometry = {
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
    };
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
        c.fillStyle = color;
        c.fill();
    }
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
    poly(c, color, hill.polygon);
    if (!shadow) return;
    for (const facet of hill.facets) poly(c, shadow, facet);
}

function drawSky(
    c: CanvasRenderingContext2D,
    geom: StaticGeometry,
    scene: Exclude<LandscapeScene, "dusk">,
    mobile: boolean,
    width: number,
    sx: number,
    sy: number,
) {
    const { path, position, time, palette: p } = scene;
    const h = position.altitude;
    const skyTopCss = solarRgba(p.skyTop);
    c.fillStyle = linearGrad(
        c,
        0,
        mobile ? 100 : 0,
        0,
        520,
        skyTopCss,
        solarRgba(p.skyMid),
        solarRgba(p.skyLow),
        solarRgba(p.horizon),
    );
    c.fillRect(0, 0, 1440, 670);
    if (mobile) {
        const copyVeil = c.createLinearGradient(0, 0, 0, 520);
        copyVeil.addColorStop(0, solarRgba(p.skyTop, 1));
        copyVeil.addColorStop(0.76, solarRgba(p.skyTop, 0.96));
        copyVeil.addColorStop(1, solarRgba(p.skyTop, 0));
        c.fillStyle = copyVeil;
        c.fillRect(590, 0, 850, 520);
    } else {
        c.fillStyle = linearGrad(
            c,
            505,
            0,
            1030,
            0,
            solarRgba(p.skyTop, 1),
            solarRgba(p.skyTop, 0.67),
            solarRgba(p.skyTop, 0),
        );
        c.fillRect(0, 0, 1440, 670);
        const headerVeil = c.createLinearGradient(0, 0, 0, 150);
        headerVeil.addColorStop(0, solarRgba(p.skyTop, 1));
        headerVeil.addColorStop(0.62, solarRgba(p.skyTop, 0.94));
        headerVeil.addColorStop(1, solarRgba(p.skyTop, 0));
        c.fillStyle = headerVeil;
        c.fillRect(0, 0, 1440, 150);
    }

    const xStart = mobile ? 686 : 765;
    const xEnd = 1365;
    const span = Math.max(1, path.set - path.rise);
    const xAt = (t: number) =>
        xStart + ((xEnd - xStart) * (t - path.rise)) / span;
    const yAt = (t: number, a: number) => {
        const u = a / Math.max(1, path.high);
        const lift = mobile ? 250 * u - 74 * Math.max(0, u) ** 3 : 282 * u;
        return (
            486 - 92 * Math.pow(Math.max(0, (xAt(t) - 1065) / 300), 2) - lift
        );
    };
    const sunX = xAt(time);
    const sunY = yAt(time, h);

    if (p.starsAlpha > 0.01) {
        const starBright = solarRgba(rgb.star, p.starsAlpha * 0.8);
        const starDim = solarRgba(rgb.star, p.starsAlpha * 0.44);
        const starCross = solarRgba(rgb.starlight, p.starsAlpha);
        for (const star of geom.stars) {
            dot(c, star.x, star.y, star.r, star.bright ? starBright : starDim);
            if (star.cross) {
                poly(
                    c,
                    starCross,
                    [
                        [star.x - 4, star.y],
                        [star.x + 4, star.y],
                    ],
                    0.7,
                );
                poly(
                    c,
                    starCross,
                    [
                        [star.x, star.y - 5],
                        [star.x, star.y + 5],
                    ],
                    0.7,
                );
            }
        }
    }

    if (p.sunAlpha > 0.01) {
        c.save();
        c.globalAlpha = p.sunAlpha;
        const glow = c.createRadialGradient(sunX, sunY, 35, sunX, sunY, 300);
        glow.addColorStop(0, paint.halo);
        glow.addColorStop(1, paint.transparentHalo);
        c.fillStyle = glow;
        c.fillRect(540, 0, 900, 550);
        c.restore();
    }

    const cloudAlpha = 0.2 * (1 - p.twilight);
    if (cloudAlpha > 0.01) {
        const cloudColor = solarRgba(rgb.cloud, cloudAlpha);
        for (const tri of geom.clouds) poly(c, cloudColor, tri);
    }

    const pathColor = solarRgba(
        mixRgb(rgb.pathDay, rgb.pathNight, p.twilight),
        0.65,
    );
    const markColor = solarRgba(mixRgb(rgb.markDay, rgb.markNight, p.twilight));
    const hourColor = solarRgba(mixRgb(rgb.hourDay, rgb.hourNight, p.twilight));

    c.setLineDash([4, 5]);
    poly(
        c,
        pathColor,
        path.samples.map(([t, a]) => [xAt(t), yAt(t, a)]),
        1.25,
    );
    c.setLineDash([]);
    for (const [t, a] of path.samples) {
        if (t % 60 === 0) {
            dot(c, xAt(t), yAt(t, a), 3.1, markColor);
            dot(c, xAt(t), yAt(t, a), 1.8, skyTopCss);
        }
    }
    c.font =
        "550 " + (mobile ? Math.ceil(11500 / width) : 13) + "px DM, sans-serif";
    c.fillStyle = hourColor;
    c.textAlign = "center";
    for (const [t, a] of path.samples) {
        if (
            t % 180 ||
            a < path.high * 0.24 ||
            (p.sunAlpha > 0.2 && Math.abs(xAt(t) - sunX) < 85)
        )
            continue;
        const x = xAt(t);
        const y = yAt(t, a);
        c.fillText(
            String(t / 60).padStart(2, "0"),
            x + (x > 1040 ? 1 : -1) * (mobile ? 23 : 15),
            y - (mobile ? 22 : 15),
        );
    }

    if (p.sunAlpha > 0.01) {
        const radius = mobile ? 58 : 57;
        c.save();
        c.globalAlpha = p.sunAlpha;
        c.translate(sunX, sunY);
        c.scale(1, sx / sy);
        for (let i = 0; i < 72; i++) {
            const a = (i * Math.PI) / 36;
            const u = Math.cos(a);
            const v = Math.sin(a);
            const n = radius + (i % 6 ? 17 : 22);
            poly(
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
        const disc = linearGrad(
            c,
            0,
            -radius,
            0,
            radius,
            paint.discTop,
            paint.discCentre,
            paint.discBase,
        );
        dot(c, 0, 0, radius, disc);
        c.restore();
    }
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
    c.save();
    if (dusk) {
        drawHill(c, geom.duskBack, paint.horizon, paint.snow);
        drawHill(c, geom.duskMid, paint.nightSlope);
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

    const peakColor = solarRgba(
        mixRgb(
            mixRgb(rgb.peakCool, rgb.peakWarm, p.warm),
            rgb.peakNight,
            p.twilight,
        ),
    );
    const slopeColor = solarRgba(
        mixRgb(
            mixRgb(rgb.slopeCool, rgb.slopeWarm, p.warm),
            rgb.slopeNight,
            p.twilight,
        ),
    );
    const ridgeColor = solarRgba(
        mixRgb(
            mixRgb(rgb.ridgeCool, rgb.ridgeWarm, p.warm),
            rgb.ridgeNight,
            p.twilight,
        ),
    );
    const hillColor = solarRgba(mixRgb(rgb.hillDay, rgb.hillNight, p.twilight));
    const fieldColor = solarRgba(
        mixRgb(
            mixRgb(rgb.fieldCool, rgb.fieldWarm, p.warm),
            rgb.fieldNight,
            p.twilight,
        ),
    );

    drawHill(c, geom.peak, peakColor, paint.snow);
    drawHill(c, geom.slope, slopeColor, paint.rock);
    drawHill(c, geom.ridge, ridgeColor);
    drawHill(c, geom.hill, hillColor);
    c.restore();

    drawHill(c, geom.field, fieldColor);
    for (let i = 0; i < geom.grass.length; i++) {
        const [a, b, w] = geom.grass[i]!;
        poly(c, i % 2 ? paint.straw : paint.grass, [a, b], w);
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
    poly(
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
            poly(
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
        poly(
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
            poly(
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

    const treeColor = solarRgba(mixRgb(rgb.treeDay, rgb.treeNight, p.twilight));
    const lampGlow = solarRgba(rgb.lampGlow, 0.2 * p.lampAlpha);
    const lampCore = solarRgba(rgb.lamp, p.lampAlpha);

    for (const tree of geom.trees) {
        c.fillStyle = tree.alt ? metal : treeColor;
        c.beginPath();
        c.ellipse(
            tree.x,
            tree.y - tree.r,
            tree.r * 0.43,
            tree.r * 1.4,
            0,
            0,
            6.29,
        );
        c.fill();
        for (const [dx, dy, dr] of tree.dots) dot(c, dx, dy, dr, c.fillStyle);
        if (tree.lamp && p.lampAlpha > 0.01) {
            dot(c, tree.x, tree.y, 6, lampGlow);
            dot(c, tree.x, tree.y, 1.75, lampCore);
        }
    }
}

function drawArray(
    c: CanvasRenderingContext2D,
    p: SolarPalette,
    metal: string,
    altitude: number,
    azimuth: number,
    rotation: number,
    x: number,
    y: number,
    size: number,
    end: number,
) {
    const vanish = 2640;
    const frontY = (u: number) => y - ((u - x) * (y - 383)) / (vanish - x);
    const edge = (u: number, k: number): Point => [
        u + (size * k * (0.64 + rotation * 0.46) * (vanish - u)) / (vanish - x),
        frontY(u) +
            (size *
                (k + (0.5 - k) * Math.abs(rotation) * 0.54) *
                (vanish - u)) /
                (vanish - x),
    ];
    const shadow =
        -Math.sin((azimuth * Math.PI) / 180) *
        Math.min(
            2.1,
            0.42 / Math.max(0.1, Math.tan((altitude * Math.PI) / 180)),
        );
    const shadowColor = solarRgba(
        mixRgb(rgb.shadowDay, rgb.shadowNight, p.twilight),
        0.34 + 0.04 * p.twilight,
    );
    poly(c, shadowColor, [
        [x + size * shadow, y + size * 0.8],
        [end, frontY(end) + size * 0.42],
        [end, frontY(end) + size * 1.04],
        [x + size * (shadow + 0.5), y + size * 1.59],
    ]);
    for (let i = x; i < end; i += size * 1.65) {
        const [u, v] = edge(i, 0.5);
        poly(
            c,
            metal,
            [
                [u, v],
                [u, v + size * 1.25],
            ],
            size * 0.05,
        );
        poly(c, metal, [[u, v + size * 0.8], edge(i, 1)], size * 0.036);
    }
    const corners = (a: number, b: number, t = 0, k = 1) => [
        edge(a, t),
        edge(b, t),
        edge(b, k),
        edge(a, k),
    ];
    poly(c, paint.frame, corners(x, end, 0.07, 1.1));

    const reflectedDay = mixRgb(
        rgb.reflectedSkyDay,
        rgb.reflectedSkyDusk,
        p.warm * 0.75,
    );
    const light = solarRgba(
        mixRgb(reflectedDay, rgb.reflectedSkyNight, p.twilight),
    );
    const glint = solarRgba(
        mixRgb(
            mixRgb(rgb.glintCool, rgb.glintWarm, p.warm),
            rgb.glintNight,
            p.twilight,
        ),
    );
    const glass = solarRgba(mixRgb(rgb.glassDay, rgb.glassNight, p.twilight));
    const sheen = linearGrad(
        c,
        520,
        0,
        1710,
        0,
        metal,
        light,
        glass,
        paint.module,
    );
    const peak = Math.min(0.91, Math.max(0.08, (azimuth - 85) / 190));
    if (p.sunAlpha > 0.05) {
        sheen.addColorStop(peak - 0.055, light);
        sheen.addColorStop(peak, glint);
        sheen.addColorStop(peak + 0.055, light);
    }
    poly(c, sheen, corners(x, end));
    if (p.sunAlpha > 0.05) {
        const reflection = 520 + 1190 * peak;
        const streak = c.createRadialGradient(
            reflection,
            frontY(reflection),
            0,
            reflection,
            frontY(reflection),
            100 + p.warm * 80,
        );
        streak.addColorStop(0, paint.reflection);
        streak.addColorStop(1, paint.reflectionEdge);
        c.save();
        c.globalAlpha = p.sunAlpha;
        poly(c, streak, corners(x, end));
        c.restore();
    }
    poly(
        c,
        linearGrad(
            c,
            0,
            y - size,
            0,
            y + size,
            paint.tintTop,
            paint.tintMiddle,
            paint.tintBase,
        ),
        corners(x, end),
    );
    for (let k = 0; k <= 12; k++) {
        if (size < 35 && k % 6) continue;
        poly(
            c,
            k % 6 ? paint.rowWire : paint.rail,
            [edge(x, k / 12), edge(end, k / 12)],
            k % 6 ? 0.6 : 1.6,
        );
    }
    for (let u = x; u < end;) {
        const span = (size * 0.78 * (vanish - u)) / (vanish - x);
        if (size > 37)
            for (let j = 1; j < 6; j++) {
                const q = u + (span * j) / 6;
                poly(c, paint.cellWire, [edge(q, 0), edge(q, 1)], 0.68);
            }
        poly(c, paint.joint, [edge(u, 0), edge(u, 1)], size * 0.033);
        poly(c, paint.seam, [edge(u, 0), edge(u, 1)], size * 0.014);
        u += span;
    }
    const rim = solarRgba(mixRgb(rgb.rimDay, rgb.rimNight, p.twilight));
    poly(c, rim, [edge(x, 0), edge(end, 0)], 1.6);
}

function drawEvening(
    c: CanvasRenderingContext2D,
    geom: StaticGeometry,
    sx: number,
    sy: number,
) {
    c.fillStyle = linearGrad(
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
    );
    c.fillRect(0, 260, 1440, 480);
    for (const [x, y, r] of geom.eveningStars) dot(c, x, y, r, paint.starlight);
    for (const tri of geom.eveningClouds) poly(c, paint.straw, tri);
    const light = c.createRadialGradient(693, 507, 20, 693, 507, 308);
    light.addColorStop(0, paint.halo);
    light.addColorStop(1, paint.transparentHalo);
    c.fillStyle = light;
    c.fillRect(0, 260, 1440, 480);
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
            c.fillStyle = i % 4 === 0 ? paint.afterglow : paint.lamp;
            c.fillRect(i, top, 15, 24);
            c.fillStyle = paint.nightHill;
            c.fillRect(i, top + 7, 15, 2);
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
            c.fillStyle = paint.nightRidge;
            c.fillRect(i, top + 33, 15, 3);
        } else {
            c.fillStyle = paint.nightRidge;
            c.fillRect(i, top, 16, 34);
            c.fillStyle = paint.nightSteel;
            for (let j = 0; j < 6; j++)
                c.fillRect(i + 3, top + 5 + j * 3, 10, 1);
            dot(c, i + 9, top + 26, 1.4, paint.lamp);
        }
    }
    poly(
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

function stagingFor(canvas: HTMLCanvasElement, pixelW: number, pixelH: number) {
    let staging = stagingCanvases.get(canvas);
    if (!staging) {
        staging = document.createElement("canvas");
        stagingCanvases.set(canvas, staging);
    }
    if (staging.width !== pixelW) staging.width = pixelW;
    if (staging.height !== pixelH) staging.height = pixelH;
    return staging;
}

export function landscape(
    canvas: HTMLCanvasElement,
    scene: LandscapeScene,
    size: LandscapeSize,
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

    const staging = stagingFor(canvas, pixelW, pixelH);
    const c = staging.getContext("2d", { alpha: false });
    const visible = canvas.getContext("2d", { alpha: false });
    if (!c || !visible) return false;

    const geom = staticGeometry();
    const palette = dusk ? duskPalette : scene.palette;
    const { altitude, azimuth } = dusk
        ? { altitude: -12, azimuth: 0 }
        : scene.position;
    const rotation = dusk ? 0 : scene.rotation;

    const sx = pixelW / (mobile ? 850 : 1440);
    const sy = mobile ? sx * 0.9 : pixelH / (dusk ? 480 : 740);
    const left = mobile ? 590 : 0;
    const top = 740 - pixelH / sy;
    c.setTransform(sx, 0, 0, sy, -left * sx, -top * sy);

    c.fillStyle = solarRgba(palette.skyTop);
    c.fillRect(left, top, 1440, 741 - top);

    if (dusk) drawEvening(c, geom, sx, sy);
    else drawSky(c, geom, scene, mobile, width, sx, sy);

    drawTerrain(c, geom, palette, dusk, sx, sy);
    const metal = solarRgba(
        mixRgb(rgb.steelDay, rgb.steelNight, palette.twilight),
    );
    drawSkyline(c, geom, palette, metal);

    if (dusk) {
        drawStation(c, 470, 628, 151, false);
        drawStation(c, 1136, 555, 164, true);
        drawArray(
            c,
            palette,
            metal,
            altitude,
            azimuth,
            rotation,
            -50,
            743,
            60,
            408,
        );
        drawArray(
            c,
            palette,
            metal,
            altitude,
            azimuth,
            rotation,
            295,
            816,
            100,
            1480,
        );
        drawArray(
            c,
            palette,
            metal,
            altitude,
            azimuth,
            rotation,
            920,
            671,
            60,
            1510,
        );
    } else {
        for (let i = 0; i < 4; i++)
            drawArray(
                c,
                palette,
                metal,
                altitude,
                azimuth,
                rotation,
                260 + 84 * i,
                626 + i * 20,
                12 + i * 5,
                1470,
            );
        drawArray(
            c,
            palette,
            metal,
            altitude,
            azimuth,
            rotation,
            -120,
            690,
            57,
            405,
        );
        drawArray(
            c,
            palette,
            metal,
            altitude,
            azimuth,
            rotation,
            -50,
            773,
            67,
            462,
        );
        drawArray(
            c,
            palette,
            metal,
            altitude,
            azimuth,
            rotation,
            470,
            667,
            78,
            1470,
        );
        drawArray(
            c,
            palette,
            metal,
            altitude,
            azimuth,
            rotation,
            550,
            778,
            125,
            1480,
        );
        drawArray(
            c,
            palette,
            metal,
            altitude,
            azimuth,
            rotation,
            754,
            956,
            166,
            1470,
        );
    }

    if (canvas.width !== pixelW) canvas.width = pixelW;
    if (canvas.height !== pixelH) canvas.height = pixelH;
    visible.setTransform(1, 0, 0, 1, 0, 0);
    visible.drawImage(staging, 0, 0);
    return true;
}
