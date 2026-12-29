import { landscapePaint as paint, skyTone } from "@/styles/tokens";
import type { SolarDay, Sun } from "./solar";
type Point = [number, number];
type Paint = string | CanvasGradient;
export function landscape(
    canvas: HTMLCanvasElement,
    scene:
        | "dusk"
        | { path: SolarDay; position: Sun; time: number; rotation: number },
): boolean {
    const width = canvas.clientWidth,
        height = canvas.clientHeight;
    if (width <= 0 || height <= 0) return false;
    const dusk = scene === "dusk";
    const mobile = !dusk && width <= 740;
    const scale = Math.min(devicePixelRatio, 2, 2400 / width);
    if (canvas.width !== Math.round(width * scale))
        canvas.width = Math.round(width * scale);
    if (canvas.height !== Math.round(height * scale))
        canvas.height = Math.round(height * scale);
    const c = canvas.getContext("2d", { alpha: false })!;
    const sx = canvas.width / (mobile ? 850 : 1440);
    const sy = mobile ? sx * 0.9 : canvas.height / (dusk ? 480 : 740);
    const left = mobile ? 590 : 0,
        top = 740 - canvas.height / sy;
    c.setTransform(sx, 0, 0, sy, -left * sx, -top * sy);
    let seed = 257;
    const rand = () =>
        (seed = (Math.imul(1664525, seed) + 1013904223) >>> 0) / 4294967296;
    const { altitude: h, azimuth } = dusk
        ? { altitude: -6, azimuth: 0 }
        : scene.position;
    const rotation = dusk ? 0 : scene.rotation;
    const night = h < -5,
        warm = Math.min(1, Math.max(0, 1 - h / 28));
    if (!dusk) canvas.dataset.night = String(night);
    const mix = (a: number[], b: number[], k: number) =>
        skyTone(a.map((v, i) => Math.round(v * (1 - k) + b[i]! * k)));
    const paper = night ? paint.midnight : paint.paper;
    function poly(color: Paint, points: Point[], stroke = 0) {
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
    function dot(x: number, y: number, r: number, color: Paint, line = 0) {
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
    function gradient(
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
    c.fillStyle = paper;
    c.fillRect(left, top, 1440, 741 - top);
    function sky({ path, time }: { path: SolarDay; time: number }) {
        const sky = gradient(
            0,
            mobile ? 100 : 0,
            0,
            520,
            paper,
            night ? paint.dusk : mix([219, 238, 236], [252, 233, 205], warm),
            night
                ? paint.twilight
                : mix([207, 229, 229], [255, 205, 152], warm),
            night ? paint.horizon : mix([255, 238, 197], [253, 167, 98], warm),
        );
        c.fillStyle = sky;
        c.fillRect(0, 0, 1440, 670);
        if (!mobile) {
            c.fillStyle = gradient(
                505,
                0,
                1030,
                0,
                paper,
                paper + "aa",
                paper + "00",
            );
            c.fillRect(0, 0, 1440, 670);
        }
        const xStart = mobile ? 686 : 765,
            xEnd = 1365;
        const xAt = (t: number) =>
            xStart +
            ((xEnd - xStart) * (t - path.rise)) / (path.set - path.rise);
        const yAt = (t: number, a: number) =>
            486 -
            92 * Math.pow(Math.max(0, (xAt(t) - 1065) / 300), 2) -
            ((mobile ? 250 : 282) * a) / Math.max(1, path.high);
        const sunX = xAt(time),
            sunY = yAt(time, h);
        if (night) {
            for (let i = 0; i < 162; i++) {
                const x = 700 + rand() * 780,
                    y = 110 + rand() * 360,
                    r = rand();
                dot(
                    x,
                    y,
                    0.25 + r * 1.25,
                    paint.star + (r > 0.8 ? "cc" : "70"),
                );
                if (r > 0.975) {
                    poly(
                        paint.starlight,
                        [
                            [x - 4, y],
                            [x + 4, y],
                        ],
                        0.7,
                    );
                    poly(
                        paint.starlight,
                        [
                            [x, y - 5],
                            [x, y + 5],
                        ],
                        0.7,
                    );
                }
            }
        } else {
            const glow = c.createRadialGradient(
                sunX,
                sunY,
                35,
                sunX,
                sunY,
                300,
            );
            glow.addColorStop(0, paint.halo);
            glow.addColorStop(1, paint.transparentHalo);
            c.fillStyle = glow;
            c.fillRect(540, 0, 900, 550);
            for (let i = 0; i < 12; i++) {
                const x = 700 + rand() * 740,
                    y = 260 + rand() * 185;
                for (let j = 0; j < 20; j++) {
                    const a = rand() * 120,
                        b = rand() * 7;
                    poly(paint.cloud, [
                        [x - a, y + b],
                        [x + rand() * 145, y + b - 4],
                        [x + 14, y + b + rand() * 2],
                    ]);
                }
            }
        }
        // Daylight expands to the width of the dial. Elevation is relative to solar noon.
        const line = night ? paint.nightPath : paint.path;
        c.setLineDash([4, 5]);
        poly(
            line,
            path.samples.map(([t, a]) => [xAt(t), yAt(t, a)]),
            1.25,
        );
        c.setLineDash([]);
        for (const [t, a] of path.samples)
            if (t % 60 === 0) {
                dot(
                    xAt(t),
                    yAt(t, a),
                    3.1,
                    night ? paint.nightMark : paint.mark,
                );
                dot(xAt(t), yAt(t, a), 1.8, paper);
            }
        c.font =
            "550 " +
            (mobile ? Math.ceil(11500 / width) : 13) +
            "px DM, sans-serif";
        c.fillStyle = night ? paint.nightHour : paint.hour;
        c.textAlign = "center";
        for (const [t, a] of path.samples) {
            if (
                t % 180 ||
                a < path.high * 0.24 ||
                (h >= -1 && Math.abs(xAt(t) - sunX) < 85)
            )
                continue;
            const x = xAt(t),
                y = yAt(t, a);
            c.fillText(
                String(t / 60).padStart(2, "0"),
                x + (x > 1040 ? 1 : -1) * (mobile ? 23 : 15),
                y - (mobile ? 22 : 15),
            );
        }
        if (h >= -1) {
            const radius = mobile ? 58 : 57;
            c.save();
            c.translate(sunX, sunY);
            c.scale(1, sx / sy);
            for (let i = 0; i < 72; i++) {
                const a = (i * Math.PI) / 36,
                    u = Math.cos(a),
                    v = Math.sin(a);
                const n = radius + (i % 6 ? 17 : 22);
                poly(
                    i % 6 ? paint.tick : paint.longTick,
                    [
                        [u * (radius + 12), v * (radius + 12)],
                        [u * n, v * n],
                    ],
                    1,
                );
            }
            dot(0, 0, radius + 10, paint.ring, 0.85);

            const disc = gradient(
                0,
                -radius,
                0,
                radius,
                paint.discTop,
                paint.discCentre,
                paint.discBase,
            );
            dot(0, 0, radius, disc);
            c.restore();
        }
    }
    function terrain() {
        seed = 115;

        function ridge(nodes: Point[], amount: number, grain: number) {
            const out: Point[] = [];
            function section([x, y]: Point, [u, v]: Point, a: number) {
                if (u - x < grain) {
                    out.push([x, y]);
                    return;
                }
                const p: Point = [
                    (x + u) / 2,
                    (y + v) / 2 + (rand() - 0.5) * a,
                ];
                section([x, y], p, a * 0.63);
                section(p, [u, v], a * 0.63);
            }
            for (let i = 1; i < nodes.length; i++)
                section(nodes[i - 1]!, nodes[i]!, amount);
            out.push(nodes.at(-1)!);
            return out;
        }
        function hill(
            nodes: Point[],
            amount: number,
            col: string,
            shadow?: string,
        ) {
            const pts = ridge(nodes, amount, 2.8);
            poly(col, [...pts, [1440, 740], [0, 740]]);
            if (shadow) {
                for (let i = 1; i < pts.length; i++) {
                    const [x, y] = pts[i]!,
                        [u, v] = pts[i - 1]!;
                    if (y < v)
                        poly(shadow, [
                            [u, v],
                            [x, y],
                            [x + rand() * 18 + 7, y + rand() * 28 + 9],
                        ]);
                }
            }
        }
        c.save();
        if (dusk) {
            hill(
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
                paint.horizon,
                paint.snow,
            );
            hill(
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
                paint.nightSlope,
            );
            windFarm();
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
        hill(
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
            night
                ? paint.nightPeak
                : mix([193, 202, 185], [229, 172, 129], warm),
            paint.snow,
        );
        hill(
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
            night
                ? paint.nightSlope
                : mix([154, 181, 169], [194, 147, 116], warm),
            paint.rock,
        );
        hill(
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
            night
                ? paint.nightRidge
                : mix([103, 148, 142], [137, 129, 108], warm),
        );
        hill(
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
            night ? paint.nightHill : paint.hill,
        );
        c.restore();
        const field = night
            ? paint.nightField
            : mix([194, 175, 115], [202, 150, 81], warm);
        hill(
            [
                [0, 653],
                [318, 626],
                [645, 582],
                [958, 549],
                [1440, 496],
            ],
            6,
            field,
        );
        for (let i = 0; i < 1700; i++) {
            const x = rand() * 1440,
                y = 660 - x * 0.11 + rand() * 130;
            poly(
                i % 2 ? paint.straw : paint.grass,
                [
                    [x, y],
                    [x + rand() * 33, y - 2],
                ],
                rand() * 1.6,
            );
        }
    }
    const metal = night ? paint.nightSteel : paint.steel;
    function skyline() {
        function pylon(x: number, y: number, s: number) {
            c.save();
            c.translate(x, y);
            c.scale(s, s);
            const legs: Point[] = [
                [-11, 0],
                [-4, -40],
                [-4, -96],
                [0, -115],
                [4, -96],
                [4, -40],
                [11, 0],
            ];
            poly(metal, legs, 1.6);
            for (let i = 0; i < 9; i++) {
                const a = i * 11,
                    b = a + 11,
                    w = Math.max(4, 11 - a * 0.18),
                    v = Math.max(4, 11 - b * 0.18);
                for (const d of [-1, 1])
                    poly(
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
        const towers: [number, number, number][] = [
            [390, 619, 0.25],
            [580, 593, 0.37],
            [792, 570, 0.72],
            [951, 555, 0.43],
            [1070, 542, 0.28],
            [1160, 532, 0.2],
        ];
        for (let i = 0; i < towers.length; i++) {
            const [x, y, s] = towers[i]!;
            pylon(x, y, s);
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
        for (let i = 0; i < 420; i++) {
            const x = rand() * 1450,
                y = 655 - x * 0.107 + rand() * 9 - 4,
                r = rand() ** 4 * 9 + 2;
            c.fillStyle = i % 2 ? metal : night ? paint.nightTree : paint.tree;
            c.beginPath();
            c.ellipse(x, y - r, r * 0.43, r * 1.4, 0, 0, 6.29);
            c.fill();
            for (let j = 0; j < 8; j++)
                dot(
                    x + (rand() - 0.5) * r * 0.85,
                    y - r * (0.25 + rand() * 1.65),
                    r * 0.26,
                    c.fillStyle,
                );
            if (night && i % 11 === 0) {
                dot(x, y, 6, paint.lampGlow);
                dot(x, y, 1.75, paint.lamp);
            }
        }
    }
    const vanish = 2640;
    function array(x: number, y: number, size: number, end: number) {
        const frontY = (u: number) => y - ((u - x) * (y - 383)) / (vanish - x);
        const edge = (u: number, k: number): Point => [
            u +
                (size * k * (0.64 + rotation * 0.46) * (vanish - u)) /
                    (vanish - x),
            frontY(u) +
                (size *
                    (k + (0.5 - k) * Math.abs(rotation) * 0.54) *
                    (vanish - u)) /
                    (vanish - x),
        ];
        const shadow =
            -Math.sin((azimuth * Math.PI) / 180) *
            Math.min(2.1, 0.42 / Math.max(0.1, Math.tan((h * Math.PI) / 180)));
        poly(night ? paint.shadowNight : paint.shadow, [
            [x + size * shadow, y + size * 0.8],
            [end, frontY(end) + size * 0.42],
            [end, frontY(end) + size * 1.04],
            [x + size * (shadow + 0.5), y + size * 1.59],
        ]);
        for (let i = x; i < end; i += size * 1.65) {
            const [u, v] = edge(i, 0.5);
            poly(
                metal,
                [
                    [u, v],
                    [u, v + size * 1.25],
                ],
                size * 0.05,
            );
            poly(metal, [[u, v + size * 0.8], edge(i, 1)], size * 0.036);
        }
        const corners = (a: number, b: number, t = 0, k = 1) => [
            edge(a, t),
            edge(b, t),
            edge(b, k),
            edge(a, k),
        ];
        poly(paint.frame, corners(x, end, 0.07, 1.1));
        const light = night
            ? paint.reflectedSkyNight
            : h < 0
              ? paint.reflectedDusk
              : paint.reflectedSky;
        const glint = night
            ? paint.glintNight
            : mix([182, 224, 225], [255, 202, 114], warm);
        const sheen = gradient(
            520,
            0,
            1710,
            0,
            metal,
            light,
            night ? paint.glassNight : paint.glass,
            paint.module,
        );
        const peak = Math.min(0.91, Math.max(0.08, (azimuth - 85) / 190));
        if (h > 0) {
            sheen.addColorStop(peak - 0.055, light);
            sheen.addColorStop(peak, glint);
            sheen.addColorStop(peak + 0.055, light);
        }
        poly(sheen, corners(x, end));
        if (h > 0) {
            const reflection = 520 + 1190 * peak;
            const streak = c.createRadialGradient(
                reflection,
                frontY(reflection),
                0,
                reflection,
                frontY(reflection),
                100 + warm * 80,
            );
            streak.addColorStop(0, paint.reflection);
            streak.addColorStop(1, paint.reflectionEdge);
            poly(streak, corners(x, end));
        }
        poly(
            gradient(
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
                    poly(paint.cellWire, [edge(q, 0), edge(q, 1)], 0.68);
                }
            poly(paint.joint, [edge(u, 0), edge(u, 1)], size * 0.033);
            poly(paint.seam, [edge(u, 0), edge(u, 1)], size * 0.014);
            u += span;
        }
        poly(
            night ? paint.rimNight : paint.rim,
            [edge(x, 0), edge(end, 0)],
            1.6,
        );
    }
    function evening() {
        c.fillStyle = gradient(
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
        for (let i = 0; i < 84; i++)
            dot(
                rand() * 1440,
                260 + rand() * 145,
                rand() * 1.1,
                paint.starlight,
            );
        for (let i = 0; i < 55; i++) {
            const x = rand() * 1440,
                y = 393 + rand() * 125;
            poly(paint.straw, [
                [x, y],
                [x + rand() * 175, y - 3],
                [x + rand() * 50, y + rand() * 5],
            ]);
        }
        const light = c.createRadialGradient(693, 507, 20, 693, 507, 308);
        light.addColorStop(0, paint.halo);
        light.addColorStop(1, paint.transparentHalo);
        c.fillStyle = light;
        c.fillRect(0, 260, 1440, 480);
        c.save();
        c.translate(693, 497);
        c.scale(1, sx / sy);
        dot(0, 0, 36, paint.moon);
        c.restore();
    }
    function windFarm() {
        for (const [x, y, r] of [
            [29, 590, 40],
            [105, 567, 52],
            [218, 559, 79],
            [326, 552, 50],
            [384, 568, 35],
        ] as const) {
            const hub = y - r * 1.6;
            poly(paint.nightRidge, [
                [x - 4, y],
                [x - 1.8, hub],
                [x + 1.8, hub],
                [x + 5, y],
            ]);
            poly(paint.afterglow, [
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
                poly(paint.nightRidge, [
                    [0, 0],
                    [-r * 0.052, -r * 0.21],
                    [-r * 0.016, -r * 0.68],
                    [1, -r],
                    [r * 0.02, -r * 0.19],
                    [0, 0],
                ]);
            }
            c.restore();
            dot(x, hub, r * 0.062, paint.nightHill);
            dot(x + 1, hub - 1, 1.7, paint.lamp);
        }
    }
    function station(x: number, y: number, w: number, room: boolean) {
        const height = room ? 71 : 48;
        c.save();
        c.translate(x, y);
        poly(paint.nightSteel, [
            [0, 0],
            [0, -height],
            [w, -height - 8],
            [w, -7],
        ]);
        poly(paint.nightSlope, [
            [0, 0],
            [-29, -10],
            [-29, -height - 8],
            [0, -height],
        ]);
        poly(paint.rock, [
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
                dot(i + 7, top + 10, 45, glow);
                c.fillStyle = paint.nightRidge;
                c.fillRect(i, top + 33, 15, 3);
            } else {
                c.fillStyle = paint.nightRidge;
                c.fillRect(i, top, 16, 34);
                c.fillStyle = paint.nightSteel;
                for (let j = 0; j < 6; j++)
                    c.fillRect(i + 3, top + 5 + j * 3, 10, 1);
                dot(i + 9, top + 26, 1.4, paint.lamp);
            }
        }
        poly(
            paint.starlight,
            [
                [0, -height],
                [w, -height - 8],
            ],
            1.5,
        );
        c.restore();
    }

    if (dusk) evening();
    else sky(scene);
    terrain();
    skyline();
    if (dusk) {
        station(470, 628, 151, false);
        station(1136, 555, 164, true);
        array(-50, 743, 60, 408);
        array(295, 816, 100, 1480);
        array(920, 671, 60, 1510);
        return true;
    }
    for (let i = 0; i < 4; i++)
        array(260 + 84 * i, 626 + i * 20, 12 + i * 5, 1470);
    array(-120, 690, 57, 405);
    array(-50, 773, 67, 462);
    array(470, 667, 78, 1470);
    array(550, 778, 125, 1480);
    array(754, 956, 166, 1470);
    return true;
}
