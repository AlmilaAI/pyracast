import { expect, test } from "@playwright/test";
import {
    exampleDay,
    momentAt,
    openingMinute,
    skyAt,
    withOutage,
} from "../src/features/public-site/home/example-day";
import {
    farmOf,
    glassOf,
    poseOf,
    shadowOf,
    stage,
    type Quad,
} from "../src/features/public-site/home/field/farm";
import { glareAt } from "../src/features/public-site/home/field/paint";
import { sunPath } from "../src/features/public-site/home/field/sun-path";

// pvlib 0.16.2 at 37.87 N, 32.48 E: apparent altitude and the rotation of a single-axis tracker with
// backtracking, 60 degrees at most and half of the ground covered; east is positive. The hours are
// its isotropic irradiance on that tracker under the same clear sky, 12 MW at 1,000 W/m², cut at 10 MW.
const reference = [
    {
        day: "2027-01-03",
        sun: [
            [540, 8.208, 10.64],
            [600, 16.833, 31.55],
            [630, 20.511, 57.16],
            [780, 29.32, -2.63],
            [930, 19.217, -51.88],
            [1020, 6.483, -8.1],
        ],
        first: 8,
        kwh: [586, 3293, 5719, 5732, 5459, 5495, 5789, 5482, 2717, 319],
    },
    {
        day: "2027-03-21",
        sun: [
            [540, 23.874, 33.19],
            [600, 34.523, 50.96],
            [630, 39.343, 43.4],
            [780, 52.36, -0.84],
            [930, 38.585, -44.73],
            [1020, 22.971, -30.7],
        ],
        first: 6,
        kwh: [
            5, 1369, 5437, 9184, 9821, 9760, 9622, 9633, 9781, 9822, 9011, 5075,
            1132,
        ],
    },
    {
        day: "2027-06-21",
        sun: [
            [540, 38.96, 51.03],
            [600, 50.753, 38.9],
            [630, 56.539, 32.53],
            [780, 75.465, -1.93],
            [930, 53.403, -36.03],
            [1020, 35.741, -54.21],
        ],
        first: 5,
        kwh: [
            147, 2458, 6721, 9907, 10000, 10000, 10000, 10000, 10000, 10000,
            10000, 10000, 9474, 5482, 1531, 23,
        ],
    },
    {
        day: "2027-09-23",
        sun: [
            [540, 26.482, 43.54],
            [600, 36.803, 47.39],
            [630, 41.371, 39.59],
            [780, 51.865, -5.52],
            [930, 35.943, -48.66],
            [1020, 19.919, -24.29],
        ],
        first: 6,
        kwh: [
            65, 2204, 6512, 9530, 9804, 9686, 9565, 9617, 9767, 9721, 8208,
            3881, 507,
        ],
    },
] as const;

for (const { day, sun, first, kwh } of reference)
    test(`sun, tracker and hours of ${day} agree with pvlib`, () => {
        const example = exampleDay(day);
        for (const [minute, altitude, angle] of sun) {
            const at = example.solar.sunAt(minute);
            expect(Math.abs(at.alt - altitude)).toBeLessThan(0.02);
            expect(
                Math.abs((at.tilt * 180) / Math.PI - angle),
                `${minute}`,
            ).toBeLessThan(0.1);
        }
        expect(example.kwh).toHaveLength(24);
        for (const [hour, energy] of example.kwh.entries()) {
            const expected = kwh[hour - first] ?? 0;
            expect(Math.abs(energy - expected), `${hour}:00`).toBeLessThan(25);
            expect(Number.isInteger(energy)).toBe(true);
            if (expected > 100) expect(example.daylight[hour]).toBe(true);
            if (!example.daylight[hour]) expect(energy).toBe(0);
        }
    });

const total = (kwh: readonly number[]) =>
    kwh.reduce((sum, value) => sum + value, 0);

test("3 January 2027 brings 40.590 MWh and 29.306 with the outage", () => {
    const { kwh } = exampleDay("2027-01-03");
    expect(kwh).toEqual([
        0, 0, 0, 0, 0, 0, 0, 0, 584, 3292, 5720, 5732, 5459, 5495, 5789, 5483,
        2718, 318, 0, 0, 0, 0, 0, 0,
    ]);
    expect(total(kwh)).toBe(40_590);
    expect(total(withOutage(kwh))).toBe(29_306);
});

test("an outage empties its two hours and nothing else", () => {
    const { kwh } = exampleDay("2027-03-21");
    const stopped = withOutage(kwh);
    expect(stopped.slice(13, 15)).toEqual([0, 0]);
    expect(stopped.toSpliced(13, 2)).toEqual(kwh.toSpliced(13, 2));
    expect(kwh[13]).toBeGreaterThan(0);
});

test("the example is tomorrow in Türkiye at the present Turkish time", () => {
    for (const [now, day, minute] of [
        ["2027-01-02T20:59:59Z", "2027-01-03", 1439],
        ["2027-01-02T21:00:00Z", "2027-01-04", 0],
        ["2026-12-31T20:30:00Z", "2027-01-01", 1410],
        ["2028-02-28T09:15:00Z", "2028-02-29", 735],
        // Clocks change in Europe on this night, not in Türkiye.
        ["2027-03-28T01:30:00Z", "2027-03-29", 270],
    ] as const)
        expect(momentAt(new Date(now)), now).toEqual({ day, minute });
});

test("the clock opens in daylight and the sky follows the sun", () => {
    const { solar } = exampleDay("2027-01-03");
    expect(openingMinute(solar, 900)).toBe(900);
    for (const dark of [0, 300, 1100, 1439])
        expect(openingMinute(solar, dark)).toBe(630);
    expect(
        [300, 500, 720, 1040, 1200].map((minute) => skyAt(solar, minute)),
    ).toEqual(["night", "am", "day", "pm", "night"]);
});

/** Where the diagonals of a table meet: its middle, also in perspective. */
function middle([a, b, c, d]: Quad) {
    const [dx, dy, u, v] = [c[0] - a[0], c[1] - a[1], d[0] - b[0], d[1] - b[1]];
    const along = ((b[0] - a[0]) * v - (b[1] - a[1]) * u) / (dx * v - dy * u);
    return [a[0] + along * dx, a[1] + along * dy] as const;
}

for (const day of ["2027-01-03", "2027-03-21", "2027-06-21"])
    test(`on ${day} every row faces the drawn sun and its shadow falls away from it`, () => {
        const { solar } = exampleDay(day);
        const path = sunPath(solar);
        const farm = farmOf(49, 48);
        // In the morning the sun stands left of the middle and the right edge of the glass is up.
        const left: number[] = [];
        const wrong: string[] = [];
        for (let minute = solar.rise + 15; minute < solar.set - 15; minute++) {
            const pose = poseOf(farm, solar.sunAt(minute));
            const [x, y] = path.pointAt(minute);
            const aside = stage.width / 2 - x;
            if (aside > 0) left.push(minute);
            if (Math.abs(path.minuteAt(x / stage.width) - minute) > 0.01)
                wrong.push(`${minute}: the place leads to another minute`);
            for (const table of farm.tables) {
                const face = glassOf(table, pose);
                const lean = face[3][1] - face[2][1];
                if (Math.abs(aside) > 20 && lean * aside <= 0)
                    wrong.push(`${minute}: the row turns away`);
                const [tableX, tableY] = middle(face);
                const [shadowX, shadowY] = middle(shadowOf(table, pose));
                const towards =
                    (shadowX - tableX) * (x - tableX) +
                    (shadowY - tableY) * (y - tableY);
                if (towards >= 0)
                    wrong.push(`${minute}: the shadow falls to the sun`);
            }
        }
        expect(wrong).toEqual([]);
        // The sun crosses the middle once, near 13:00 in Konya.
        expect(left.at(-1)! - left[0]!).toBe(left.length - 1);
        expect(Math.abs(left.at(-1)! - 770)).toBeLessThan(20);
        const [, , right, low] = glassOf(
            farm.tables[0]!,
            poseOf(farm, solar.sunAt(path.minuteAt(0.5))),
        );
        expect(Math.abs(low[1] - right[1])).toBeLessThan(1);
    });

test("the light lies under the sun on flat rows and on the far side of rows that face it", () => {
    const { solar } = exampleDay("2027-01-03");
    const at = (minute: number) =>
        Math.sign(stage.width / 2 - glareAt(solar.sunAt(minute)).x);
    expect([520, 630, 930, 1035].map(at)).toEqual([1, -1, 1, -1]);
});

test("the field holds one table for each plant, whatever their number", () => {
    for (let plants = 1; plants <= 130; plants++)
        for (const closer of new Set([0, plants >> 1, plants - 1, plants])) {
            const { rows, tables, pinned } = farmOf(plants, closer);
            const label = `${closer} of ${plants}`;
            expect(tables, label).toHaveLength(plants);
            expect(
                rows.reduce((sum, row) => sum + row.tables, 0),
                label,
            ).toBe(plants);
            expect(
                new Set(tables.map(({ west, south }) => `${west} ${south}`))
                    .size,
                label,
            ).toBe(plants);
            expect(
                tables.filter(({ silver }) => silver),
                label,
            ).toHaveLength(plants - closer);
            if (closer === plants) expect(pinned, label).toBeNull();
            else expect(pinned?.silver, label).toBe(true);
        }
});
