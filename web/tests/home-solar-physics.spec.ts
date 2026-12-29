import { test, expect } from "./support/test";
import {
    annualTrackerGain,
    exampleMW,
    localTime,
    solarDay,
    sunAt,
    tilt,
    type Place,
} from "../src/features/public-site/solar";
import {
    DUSK_INK_SWITCH_ALTITUDE,
    skyState,
    type RGB,
} from "../src/features/public-site/solar-palette";
import { konya, province } from "../src/features/public-site/places";
import {
    resolveVisitorPlace,
    serverProvince,
} from "../src/features/public-site/home-page";
import { projectSolarRow } from "../src/features/public-site/landscape";
import { pricedDay } from "../src/features/public-site/hour-cost";
import { readBundle } from "../src/lib/content/store";

const berlin: Place = {
    name: "Berlin",
    latitude: 52.52,
    longitude: 13.41,
    zone: "Europe/Berlin",
};

const longyearbyen: Place = {
    name: "Longyearbyen",
    latitude: 78.22,
    longitude: 15.63,
    zone: "Arctic/Longyearbyen",
};

function srgbToOklabL([r, g, b]: RGB): number {
    const lin = (v: number) => {
        const s = v / 255;
        return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
    };
    const rl = lin(r);
    const gl = lin(g);
    const bl = lin(b);
    const l = Math.cbrt(
        0.4122214708 * rl + 0.5363325363 * gl + 0.0514459929 * bl,
    );
    const m = Math.cbrt(
        0.2119034982 * rl + 0.6806995451 * gl + 0.1073969566 * bl,
    );
    const s = Math.cbrt(
        0.0883024619 * rl + 0.2817188376 * gl + 0.6299787005 * bl,
    );
    return 0.2104542553 * l + 0.793617785 * m - 0.0040720468 * s;
}

function wcagContrast(a: RGB, b: RGB): number {
    const lin = (v: number) => {
        const s = v / 255;
        return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
    };
    const lum = ([r, g, bl]: RGB) =>
        0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(bl);
    const [hi, lo] = [lum(a), lum(b)].sort((x, y) => y - x);
    return (hi! + 0.05) / (lo! + 0.05);
}

// Independent 2D E-W cross-section ray-vs-neighbor-segment shadow test (pitch = 3, chord = 1):
// +x is East, +y is Up. A table tilted by thetaDeg (+East) spans (-0.5*cos, +0.5*sin) to (+0.5*cos, -0.5*sin).
function isShadowFree2D(
    thetaDeg: number,
    sx: number,
    sy: number,
    pitch = 3,
): boolean {
    const rLen = Math.hypot(sx, sy);
    if (rLen < 1e-12 || sy <= 0) return true;
    const rad = Math.PI / 180;
    const th = thetaDeg * rad;
    const dx = 0.5 * Math.cos(th);
    const dy = -0.5 * Math.sin(th);
    // Project panel endpoints onto axis perpendicular to sun ray (-sy, sx) / rLen:
    const px = -sy / rLen;
    const py = sx / rLen;
    const halfSpan = Math.abs(dx * px + dy * py);
    // Up-sun neighbor sits at (+pitch, 0) when sx > 0, (-pitch, 0) when sx < 0.
    if (Math.abs(sx) < 1e-12) return true;
    const neighborCenterPerp = Math.abs((sx > 0 ? pitch : -pitch) * px);
    return neighborCenterPerp >= 2 * halfSpan - 1e-9;
}

function sweepOptimalBacktrackedDot(sx: number, sy: number): number {
    const rad = Math.PI / 180;
    const dotAt = (deg: number) =>
        Math.sin(deg * rad) * sx + Math.cos(deg * rad) * sy;

    let bestDeg = 0;
    let bestDot = isShadowFree2D(0, sx, sy) ? dotAt(0) : -Infinity;
    for (let step = -1200; step <= 1200; step++) {
        const deg = step * 0.05;
        if (!isShadowFree2D(deg, sx, sy)) continue;
        const d = dotAt(deg);
        if (d > bestDot) {
            bestDot = d;
            bestDeg = deg;
        }
    }
    // Refine toward the ideal sun-facing side via 45-step bisection on the shadow-free boundary.
    const dir = Math.sign(sx);
    if (dir !== 0) {
        let valid = bestDeg;
        let probe = Math.max(-60, Math.min(60, bestDeg + dir * 0.08));
        if (isShadowFree2D(probe, sx, sy)) {
            bestDot = Math.max(bestDot, dotAt(probe));
        } else {
            for (let iter = 0; iter < 45; iter++) {
                const mid = (valid + probe) * 0.5;
                if (isShadowFree2D(mid, sx, sy)) {
                    valid = mid;
                    bestDot = Math.max(bestDot, dotAt(mid));
                } else {
                    probe = mid;
                }
            }
        }
    }
    return bestDot;
}

test("1,680-point tracker backtracking matches independent ray-shadow angle sweep and preserves hour-cost", () => {
    const rad = Math.PI / 180;
    const altitudes = [0.5, 1, 2, 5, 10, 15, 20, 30, 40, 50, 60, 70, 80, 89.5];
    let tested = 0;
    let maxDotGap = 0;

    for (const altitude of altitudes) {
        for (let azimuth = 0; azimuth < 360; azimuth += 3) {
            tested++;
            const actualDeg = tilt({ altitude, azimuth });
            expect(Number.isFinite(actualDeg)).toBe(true);
            expect(Math.abs(actualDeg)).toBeLessThanOrEqual(60 + 1e-12);

            const sx = Math.cos(altitude * rad) * Math.sin(azimuth * rad);
            const sy = Math.sin(altitude * rad);

            // Production angle must never self-shade the neighbor row.
            expect(
                isShadowFree2D(actualDeg, sx, sy),
                `shadow-free at alt=${altitude}, az=${azimuth}, tilt=${actualDeg}`,
            ).toBe(true);

            const actualDot =
                Math.sin(actualDeg * rad) * sx + Math.cos(actualDeg * rad) * sy;
            const sweptDot = sweepOptimalBacktrackedDot(sx, sy);
            maxDotGap = Math.max(maxDotGap, Math.abs(actualDot - sweptDot));
        }
    }

    expect(tested).toBe(1680);
    expect(maxDotGap).toBeLessThanOrEqual(1e-6);

    // Guardrail: hour-cost.ts 10° fixed winter profile stays 100% untouched.
    const { rules } = readBundle().ruleData;
    const priced = pricedDay(rules)!;
    expect(priced.columns.map((row) => row.soldMwh)).toEqual([
        2.49, 4.05, 5.09, 5.54, 5.36, 4.57, 3.21, 1.41,
    ]);
});

test("tilt returns 0 without NaN whenever solar altitude is at or below the horizon", () => {
    for (const altitude of [-90, -45, -18, -6, -1, -0.0001, 0]) {
        for (const azimuth of [0, 45, 90, 135, 180, 225, 270, 315, 360]) {
            const angle = tilt({ altitude, azimuth });
            expect(Number.isNaN(angle)).toBe(false);
            expect(angle === 0).toBe(true);
            expect(exampleMW({ altitude, azimuth }, true, false)).toBe(0);
        }
    }
});

test("solarDay aligns civil minutes across Berlin DST transitions (including repeated 02:30) and Istanbul full days", () => {
    const unambiguousCases = [
        // Spring forward 2026-03-29 (02:00 CET -> 03:00 CEST at 01:00Z)
        ["2026-03-29", "2026-03-29T00:30:00Z"],
        ["2026-03-29", "2026-03-29T08:30:00Z"],
        ["2026-03-29", "2026-03-29T15:45:00Z"],
        // Autumn fall-back 2026-10-25 (first 02:30 CEST at 00:30Z, plus pre/post hours)
        ["2026-10-25", "2026-10-24T23:30:00Z"],
        ["2026-10-25", "2026-10-25T00:30:00Z"],
        ["2026-10-25", "2026-10-25T07:15:00Z"],
        ["2026-10-25", "2026-10-25T14:20:00Z"],
    ] as const;

    for (const [date, iso] of unambiguousCases) {
        const utcMs = Date.parse(iso);
        const loc = localTime(berlin, utcMs);
        expect(loc.date).toBe(date);
        const day = solarDay(berlin, date);
        const fromDial = day.at(loc.minute);
        const direct = sunAt(berlin, utcMs);
        expect(fromDial.altitude, `${iso} altitude`).toBeCloseTo(
            direct.altitude,
            6,
        );
        expect(fromDial.azimuth, `${iso} azimuth`).toBeCloseTo(
            direct.azimuth,
            6,
        );
    }

    // Repeated autumn hour: 00:30Z is first 02:30 (CEST), 01:30Z is second 02:30 (CET).
    // Direct UTC sunAt distinguishes both instants, while the 24h manual dial deterministically maps 150 -> first 02:30.
    const first0230 = Date.parse("2026-10-25T00:30:00Z");
    const second0230 = Date.parse("2026-10-25T01:30:00Z");
    expect(localTime(berlin, first0230)).toEqual({
        date: "2026-10-25",
        minute: 150,
    });
    expect(localTime(berlin, second0230)).toEqual({
        date: "2026-10-25",
        minute: 150,
    });
    expect(sunAt(berlin, first0230).altitude).toBeCloseTo(-44.378, 2);
    expect(sunAt(berlin, second0230).altitude).toBeCloseTo(-38.007, 2);
    expect(solarDay(berlin, "2026-10-25").at(150).altitude).toBeCloseTo(
        sunAt(berlin, first0230).altitude,
        6,
    );

    // Full 1,440-minute check for Europe/Istanbul (UTC+3 permanent) on both European DST dates.
    for (const date of ["2026-03-29", "2026-10-25"] as const) {
        const day = solarDay(konya, date);
        const startUtc = Date.parse(`${date}T00:00:00+03:00`);
        for (let m = 0; m < 1440; m += 15) {
            const direct = sunAt(konya, startUtc + m * 60_000);
            const mapped = day.at(m);
            expect(mapped.altitude).toBeCloseTo(direct.altitude, 8);
            expect(mapped.azimuth).toBeCloseTo(direct.azimuth, 8);
        }
    }
});

test("clear skies preserve the winter fixed advantage and annual tracking gain", () => {
    for (const place of [
        serverProvince("Yozgat"),
        konya,
        province("Antalya"),
    ]) {
        let fixed = 0;
        let tracker = 0;
        for (let d = 1; d <= 365; d++) {
            const date = new Date(Date.UTC(2026, 0, d))
                .toISOString()
                .slice(0, 10);
            const { hours } = solarDay(place, date);
            const f = hours.reduce((sum, h) => sum + h.fixed, 0);
            const t = hours.reduce((sum, h) => sum + h.tracker, 0);
            fixed += f;
            tracker += t;
            if (date === "2026-12-30") {
                expect(f, place.name).toBeGreaterThan(t);
                expect(hours[12]!.fixed).toBeGreaterThan(hours[12]!.tracker);
                expect
                    .soft(hours[15]!.tracker, place.name)
                    .toBeLessThan(1.1 * hours[12]!.tracker);
            }
            if (date === "2026-03-21" || date === "2026-06-21") {
                expect(t, place.name).toBeGreaterThan(f * 1.1);
                expect(hours[12]!.tracker).toBeGreaterThan(6);
            }
        }
        expect(tracker / fixed, place.name).toBeGreaterThanOrEqual(1.15);
        expect(
            Math.abs(
                annualTrackerGain(place, 2026) - 100 * (tracker / fixed - 1),
            ),
        ).toBeLessThan(1);
    }
});

test("Longyearbyen midnight sun gives a back-facing panel diffuse light before polar night", () => {
    const summer = solarDay(longyearbyen, "2026-06-21");
    expect(summer.daylight).toHaveLength(24);
    expect(summer.daylight.every(Boolean)).toBe(true);
    expect(summer.at(30).altitude).toBeGreaterThan(10);
    expect(summer.hours[0]!.fixed).toBeGreaterThan(0);
    expect(summer.hours[0]!.fixed).toBeLessThan(summer.hours[0]!.tracker);
    expect(summer.hours[0]!.tracker).toBeGreaterThan(0.5);

    const winter = solarDay(longyearbyen, "2026-12-21");
    expect(winter.daylight.every((v) => !v)).toBe(true);
    expect(winter.samples).toHaveLength(0);
    expect(winter.hours[12]).toEqual({ fixed: 0, tracker: 0 });
});

test("skyState interpolates continuously in OKLab across -18..+75 deg with -3 deg dusk switch and AA veil contrast", () => {
    let prevL = -Infinity;
    let prevSky: RGB | null = null;
    let polaritySwitches = 0;
    let prevPolarity: string | null = null;

    for (let tenth = -180; tenth <= 750; tenth++) {
        const alt = tenth / 10;
        const p = skyState(alt);
        const l = srgbToOklabL(p.skyTop);

        expect(l, `monotonic OKLab L at ${alt}°`).toBeGreaterThanOrEqual(
            prevL - 0.0025,
        );
        if (prevL > -Infinity) {
            expect(
                Math.abs(l - prevL),
                `no lightness cliff at ${alt}°`,
            ).toBeLessThanOrEqual(0.015);
        }
        if (prevSky) {
            for (let c = 0; c < 3; c++) {
                expect(
                    Math.abs(p.skyTop[c]! - prevSky[c]!),
                    `smooth sRGB channel ${c} at ${alt}°`,
                ).toBeLessThanOrEqual(4);
            }
        }
        if (prevPolarity && p.polarity !== prevPolarity) {
            polaritySwitches++;
            expect(alt).toBeCloseTo(DUSK_INK_SWITCH_ALTITUDE, 1);
        }
        prevPolarity = p.polarity;
        prevL = Math.max(prevL, l);
        prevSky = p.skyTop;

        // Sky-following reading veil guarantees >= 8.5:1 primary, >= 5.5:1 muted, >= 5.9:1 accent at EVERY 0.1° step.
        expect(
            wcagContrast(p.veil, p.ink),
            `veil ink at ${alt}°`,
        ).toBeGreaterThanOrEqual(8.5);
        expect(
            wcagContrast(p.veil, p.muted),
            `veil muted at ${alt}°`,
        ).toBeGreaterThanOrEqual(5.5);
        expect(
            wcagContrast(p.veil, p.accent),
            `veil accent at ${alt}°`,
        ).toBeGreaterThanOrEqual(5.9);

        // Deep navy DayAxis strip (#0F2E40) guarantees >= 12.5:1 primary & >= 8:1 curve contrast at EVERY altitude.
        expect(
            wcagContrast(p.stripBg, p.stripInk),
            `strip ink at ${alt}°`,
        ).toBeGreaterThanOrEqual(12.5);
        expect(
            wcagContrast(p.stripBg, p.stripMuted),
            `strip muted at ${alt}°`,
        ).toBeGreaterThanOrEqual(10.5);
        expect(
            wcagContrast(p.stripBg, p.stripCurve),
            `strip curve at ${alt}°`,
        ).toBeGreaterThanOrEqual(8);
    }
    expect(polaritySwitches).toBe(1);
});

test("visitor city resolution validates Cloudflare headers and country IANA timezones, snaps TR to provinces.json, and coarsens foreign coords", () => {
    expect(province("Atlantis")).toEqual(konya);
    expect(serverProvince("Atlantis")).toEqual(konya);
    expect(province("sanliurfa").name).toBe("Şanlıurfa");
    expect(serverProvince("kahramanmaras").name).toBe("Kahramanmaraş");

    expect(
        resolveVisitorPlace({
            country: "TR",
            city: "Sanliurfa",
            latitude: "37.1674",
            longitude: "38.7955",
            timezone: "Europe/Istanbul",
        }),
    ).toEqual(province("Şanlıurfa"));

    expect(
        resolveVisitorPlace({
            country: "TR",
            city: "Kadikoy",
            region: "Istanbul",
            latitude: "40.9901",
            longitude: "29.0292",
            timezone: "Europe/Istanbul",
        }),
    ).toEqual(serverProvince("İstanbul"));

    expect(
        resolveVisitorPlace({
            country: "TR",
            city: "Cankaya",
            latitude: "39.90123",
            longitude: "32.86234",
            timezone: "Europe/Istanbul",
        }),
    ).toEqual(serverProvince("Ankara"));

    // Valid single-zone country city coarsens high-precision coordinates to 0.1°
    expect(
        resolveVisitorPlace({
            country: "DE",
            city: "Munich",
            latitude: "48.13743",
            longitude: "11.57549",
            timezone: "Europe/Berlin",
        }),
    ).toEqual({
        name: "Munich",
        latitude: 48.1,
        longitude: 11.6,
        zone: "Europe/Berlin",
    });

    // Same-continent wrong-country timezone (DE + Munich + Europe/London) is rejected -> Berlin fallback!
    expect(
        resolveVisitorPlace({
            country: "DE",
            city: "Munich",
            latitude: "48.13743",
            longitude: "11.57549",
            timezone: "Europe/London",
        }),
    ).toEqual(berlin);

    // Multi-zone countries accept allowed IANA zones and reject foreign zones on the same continent.
    expect(
        resolveVisitorPlace({
            country: "ES",
            city: "Santa Cruz",
            latitude: "28.4636",
            longitude: "-16.2518",
            timezone: "Atlantic/Canary",
        }),
    ).toEqual({
        name: "Santa Cruz",
        latitude: 28.5,
        longitude: -16.3,
        zone: "Atlantic/Canary",
    });

    expect(
        resolveVisitorPlace({
            country: "US",
            city: "Phoenix",
            latitude: "33.4484",
            longitude: "-112.0740",
            timezone: "America/Phoenix",
        }),
    ).toEqual({
        name: "Phoenix",
        latitude: 33.4,
        longitude: -112.1,
        zone: "America/Phoenix",
    });

    expect(
        resolveVisitorPlace({
            country: "US",
            city: "Phoenix",
            latitude: "33.4484",
            longitude: "-112.0740",
            timezone: "America/Sao_Paulo",
        }).zone,
    ).toBe("America/New_York");

    expect(
        resolveVisitorPlace({
            country: "DE",
            city: "<script>alert(1)</script>",
            latitude: "52.5",
            longitude: "13.4",
            timezone: "Europe/Berlin",
        }).name,
    ).toBe("Berlin");

    expect(
        resolveVisitorPlace({
            country: "ZZ",
            city: "Nowhere",
            latitude: "12.3456",
            longitude: "45.6789",
            timezone: "Invalid/Zone",
        }),
    ).toEqual(konya);
});

test("rigid-body 3D solar projection keeps driven piles immobile, preserves chord and bay length across all mountBlend values, and separates fixed 30°S from tracker", () => {
    const baseline = projectSolarRow(0, {
        rotation: 0,
        mountBlend: 1,
        altitude: 30,
        azimuth: 180,
    });
    expect(baseline.bays.length).toBeGreaterThan(2);

    for (const mountBlend of [0, 0.5, 1]) {
        for (const rotation of [-1, -0.5, 0, 0.5, 1]) {
            const projected = projectSolarRow(0, {
                rotation,
                mountBlend,
                altitude: 30,
                azimuth: 180,
            });
            for (let i = 0; i < baseline.bays.length; i++) {
                const ref = baseline.bays[i]!;
                const cur = projected.bays[i]!;
                expect(
                    Math.abs(cur.pileBase[0] - ref.pileBase[0]),
                    `pileBase X at rot=${rotation}, blend=${mountBlend}`,
                ).toBeLessThanOrEqual(1e-12);
                expect(
                    Math.abs(cur.pileBase[1] - ref.pileBase[1]),
                    `pileBase Y at rot=${rotation}, blend=${mountBlend}`,
                ).toBeLessThanOrEqual(1e-12);
                expect(
                    Math.abs(cur.pileTop[0] - ref.pileTop[0]),
                    `pileTop X at rot=${rotation}, blend=${mountBlend}`,
                ).toBeLessThanOrEqual(1e-12);
                expect(
                    Math.abs(cur.pileTop[1] - ref.pileTop[1]),
                    `pileTop Y at rot=${rotation}, blend=${mountBlend}`,
                ).toBeLessThanOrEqual(1e-12);

                // Strictly rigid across BOTH mountBlend and rotation against the single common baseline.
                expect(cur.worldChordMeters).toBeCloseTo(
                    ref.worldChordMeters,
                    12,
                );
                expect(cur.worldLengthMeters).toBeCloseTo(
                    ref.worldLengthMeters,
                    12,
                );
            }
        }
    }

    const fixedNoon = projectSolarRow(0, {
        rotation: 0,
        mountBlend: 0,
        altitude: 29,
        azimuth: 180,
    }).bays[0]!;
    const trackerNoon = projectSolarRow(0, {
        rotation: 0,
        mountBlend: 1,
        altitude: 29,
        azimuth: 180,
    }).bays[0]!;
    const cornerShift = Math.hypot(
        fixedNoon.corners[0][0] - trackerNoon.corners[0][0],
        fixedNoon.corners[0][1] - trackerNoon.corners[0][1],
    );
    expect(cornerShift).toBeGreaterThan(4);

    const morningBay = projectSolarRow(0, {
        rotation: 0.8,
        mountBlend: 1,
        altitude: 22,
        azimuth: 105,
    }).bays[0]!;
    const afternoonBay = projectSolarRow(0, {
        rotation: -0.8,
        mountBlend: 1,
        altitude: 22,
        azimuth: 255,
    }).bays[0]!;
    const morningShadowCenterX =
        morningBay.shadow.reduce((s, pt) => s + pt[0], 0) / 4;
    const afternoonShadowCenterX =
        afternoonBay.shadow.reduce((s, pt) => s + pt[0], 0) / 4;
    expect(morningShadowCenterX).toBeGreaterThan(morningBay.pileBase[0]);
    expect(afternoonShadowCenterX).toBeLessThan(afternoonBay.pileBase[0]);

    const eastEdgeDeltaY = morningBay.corners[0][1] - morningBay.pileTop[1];
    const eastEdgeWestTiltDeltaY =
        afternoonBay.corners[0][1] - afternoonBay.pileTop[1];
    expect(Math.sign(eastEdgeDeltaY)).toBe(-Math.sign(eastEdgeWestTiltDeltaY));
});
