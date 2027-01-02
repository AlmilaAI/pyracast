import { expect, test } from "@playwright/test";
import {
    exampleDay,
    momentAt,
    openingMinute,
    skyAt,
    withOutage,
} from "../src/features/public-site/home/example-day";
import { layoutOf } from "../src/features/public-site/home/field/layout";

// pvlib 0.16.1 at 37.87 N, 32.48 E: apparent altitude and the rotation of a single-axis tracker with
// backtracking, 60 degrees at most and a third of the ground covered; east is positive. The hours are
// its isotropic irradiance on that tracker under the same clear sky, 12 MW at 1,000 W/m², cut at 10 MW.
const reference = [
    {
        day: "2027-01-03",
        sun: [
            [540, 8.195, 22.08],
            [600, 16.827, 60],
            [780, 29.317, -2.63],
            [930, 19.212, -60],
            [1020, 6.468, -16.51],
        ],
        first: 8,
        kwh: [752, 4368, 5854, 5734, 5459, 5493, 5786, 5807, 3764, 423],
    },
    {
        day: "2027-03-21",
        sun: [
            [540, 23.87, 60],
            [600, 34.521, 50.96],
            [780, 52.359, -0.84],
            [930, 38.583, -44.73],
            [1020, 22.967, -60],
        ],
        first: 6,
        kwh: [
            4, 1830, 7212, 9393, 9820, 9761, 9622, 9632, 9779, 9822, 9343, 6924,
            1567, 1,
        ],
    },
    {
        day: "2027-06-21",
        sun: [
            [540, 38.958, 51.04],
            [600, 50.752, 38.91],
            [780, 75.465, -1.93],
            [930, 53.402, -36.03],
            [1020, 35.738, -54.21],
        ],
        first: 5,
        kwh: [
            174, 3374, 8410, 9978, 10000, 10000, 10000, 10000, 10000, 10000,
            10000, 10000, 9837, 7386, 2128, 27,
        ],
    },
    {
        day: "2027-09-23",
        sun: [
            [540, 26.478, 60],
            [600, 36.801, 47.39],
            [780, 51.863, -5.52],
            [930, 35.941, -48.67],
            [1020, 19.913, -60],
        ],
        first: 6,
        kwh: [
            73, 3010, 8122, 9550, 9804, 9687, 9565, 9615, 9766, 9723, 9007,
            5498, 688,
        ],
    },
] as const;

for (const { day, sun, first, kwh } of reference)
    test(`sun, tracker and hours of ${day} agree with pvlib`, () => {
        const example = exampleDay(day);
        for (const [minute, altitude, angle] of sun) {
            const at = example.solar.sunAt(minute);
            expect(Math.abs(at.alt - altitude)).toBeLessThan(0.1);
            expect(
                Math.abs((at.tilt * 180) / Math.PI - angle),
                `${minute}`,
            ).toBeLessThan(0.4);
        }
        expect(example.kwh).toHaveLength(24);
        for (const [hour, energy] of example.kwh.entries()) {
            const expected = kwh[hour - first] ?? 0;
            expect(Math.abs(energy - expected), `${hour}:00`).toBeLessThan(60);
            expect(Number.isInteger(energy)).toBe(true);
            if (expected > 100) expect(example.daylight[hour]).toBe(true);
            if (!example.daylight[hour]) expect(energy).toBe(0);
        }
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

test("the field holds one panel for each plant, whatever their number", () => {
    for (let plants = 1; plants <= 130; plants++)
        for (const closer of new Set([0, plants >> 1, plants - 1, plants])) {
            const { panels, pinned } = layoutOf(plants, closer);
            const label = `${closer} of ${plants}`;
            expect(panels, label).toHaveLength(plants);
            expect(
                new Set(panels.map(({ x, y }) => `${x} ${y}`)).size,
                label,
            ).toBe(plants);
            expect(
                panels.filter(({ face }) => face === 3),
                label,
            ).toHaveLength(plants - closer);
            if (closer === plants) expect(pinned, label).toBeNull();
            else expect(pinned?.face, label).toBe(3);
        }
});
