import { getTimes } from "suncalc";
import type { Page, Request } from "@playwright/test";
import { test, expect } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import { openPlant, serveProduction, signIn } from "./support/plant-screens";
import { licensed100MwUnits } from "./support/workspace";
import {
    evaluateDaylightSample,
    type DaylightSample,
} from "../src/features/production/sunrise-test-model";

const ANKARA = { lat: 39.9, lon: 32.8, tz: "Europe/Istanbul" };
const BERLIN = { lat: 52.52, lon: 13.405, tz: "Europe/Berlin" };

function buildSample({
    day = "2026-06-21",
    offset = "+03:00",
    sunrise = "05:19:00",
    sunset = "20:22:00",
    intervalMinutes = 60,
    shiftMinutes = 0,
    startMin = 360,
    endMin = 1200,
    peakMw = 10,
    nightNoise = 0,
    extraPoints = {},
    explicit = false,
    baseEdge = "start",
}: {
    day?: string;
    offset?: string;
    sunrise?: string;
    sunset?: string;
    intervalMinutes?: number;
    shiftMinutes?: number;
    startMin?: number;
    endMin?: number;
    peakMw?: number;
    nightNoise?: number;
    extraPoints?: Record<number, number>;
    explicit?: boolean;
    baseEdge?: "start" | "end" | "";
} = {}): DaylightSample {
    const d0 = Date.parse(`${day}T00:00:00${offset}`);
    const d1 = d0 + 86_400_000;
    const mid = (startMin + endMin) / 2;
    const half = (endMin - startMin) / 2;
    const points: DaylightSample["points"] = [];
    for (let m = 0; m < 1440; m += intervalMinutes) {
        const solarMin = m - shiftMinutes + intervalMinutes / 2;
        const x = (solarMin - mid) / half;
        const power =
            extraPoints[m] ??
            (Math.abs(x) < 1
                ? peakMw * Math.cos((x * Math.PI) / 2)
                : nightNoise);
        points.push({
            start: new Date(d0 + m * 60_000).toISOString(),
            end: new Date(d0 + (m + intervalMinutes) * 60_000).toISOString(),
            power_mw: Number(power.toFixed(4)),
        });
    }
    return {
        day,
        day_start: new Date(d0).toISOString(),
        day_end: new Date(d1).toISOString(),
        sunrise: new Date(
            Date.parse(`${day}T${sunrise}${offset}`),
        ).toISOString(),
        sunset: new Date(Date.parse(`${day}T${sunset}${offset}`)).toISOString(),
        interval_minutes: intervalMinutes,
        explicit,
        base_edge: explicit ? "" : baseEdge,
        points,
    };
}

function berlinDstSample(
    day: "2026-03-29" | "2026-10-25",
    hours: 23 | 25,
    startOffset: "+01:00" | "+02:00",
): DaylightSample {
    const d0 = Date.parse(`${day}T00:00:00${startOffset}`);
    const d1 = d0 + hours * 3_600_000;
    const noon = new Date((d0 + d1) / 2);
    const sun = getTimes(noon, BERLIN.lat, BERLIN.lon);
    const points: DaylightSample["points"] = [];
    for (let i = 0; i < hours; i++) {
        const s = d0 + i * 3_600_000;
        const e = s + 3_600_000;
        const m = (s + e) / 2;
        const rise = sun.sunrise!.getTime();
        const set = sun.sunset!.getTime();
        const power =
            m > rise + 1_800_000 && m < set - 1_800_000
                ? 8 * Math.sin(((m - rise) / (set - rise)) * Math.PI)
                : 0;
        points.push({
            start: new Date(s).toISOString(),
            end: new Date(e).toISOString(),
            power_mw: Number(power.toFixed(4)),
        });
    }
    return {
        day,
        day_start: new Date(d0).toISOString(),
        day_end: new Date(d1).toISOString(),
        sunrise: sun.sunrise!.toISOString(),
        sunset: sun.sunset!.toISOString(),
        interval_minutes: 60,
        explicit: false,
        base_edge: "start",
        points,
    };
}

test.describe("Sunrise Test evaluation model", () => {
    test("aligned clear day, sub-threshold noise, and persistent night baseline avoid false alarms", () => {
        const noisy = buildSample({
            nightNoise: 0.05, // 0.5% of 10 MW peak -> below 1.5% noise floor
            peakMw: 10,
        });
        const noisyRes = evaluateDaylightSample(noisy, "start", [], ANKARA.tz);
        expect(noisyRes).not.toBeNull();
        expect(noisyRes!.status).toBe("aligned");
        expect(noisyRes!.darkCount).toBe(0);
        expect(noisyRes!.points.some((p) => p[3])).toBe(false);

        // Constant 19 kW standby baseline across 24h on a 200 kW day -> aligned (no false alarm)
        const standby = buildSample({
            startMin: 540,
            endMin: 1020,
            peakMw: 0.2,
            nightNoise: 0.019,
        });
        const standbyRes = evaluateDaylightSample(
            standby,
            "start",
            [],
            ANKARA.tz,
        );
        expect(standbyRes).not.toBeNull();
        expect(standbyRes!.status).toBe("aligned");
        expect(standbyRes!.darkCount).toBe(0);
    });

    test("+1h interval-end and -1h interval-start curves flag wrong_edge and clear on flip", () => {
        const plusOne = buildSample({
            sunrise: "05:30:00",
            sunset: "19:50:00",
            shiftMinutes: 60,
            startMin: 330,
            endMin: 1190,
            baseEdge: "start",
        });
        const asStart = evaluateDaylightSample(plusOne, "start", [], ANKARA.tz);
        expect(asStart!.status).toBe("wrong_edge");
        expect(asStart!.darkCount).toBeGreaterThan(0);

        const flippedToEnd = evaluateDaylightSample(
            plusOne,
            "end",
            [],
            ANKARA.tz,
        );
        expect(flippedToEnd!.status).toBe("aligned");
        expect(flippedToEnd!.darkCount).toBe(0);

        // Already saved as base_edge="end" on an interval-start file -> pre-dawn leakage
        const minusOne = buildSample({
            sunrise: "05:40:00",
            sunset: "19:50:00",
            shiftMinutes: -60,
            startMin: 300,
            endMin: 1180,
            baseEdge: "end",
        });
        const asEnd = evaluateDaylightSample(minusOne, "end", [], ANKARA.tz);
        expect(asEnd!.status).toBe("wrong_edge");
        expect(asEnd!.darkCount).toBeGreaterThan(0);

        const flippedToStart = evaluateDaylightSample(
            minusOne,
            "start",
            [],
            ANKARA.tz,
        );
        expect(flippedToStart!.status).toBe("aligned");
        expect(flippedToStart!.darkCount).toBe(0);
    });

    test("15-min file distinguishes aligned, 15-min convention flip, and full +1h clock shift", () => {
        const aligned = evaluateDaylightSample(
            buildSample({
                intervalMinutes: 15,
                startMin: 330,
                endMin: 1215,
                shiftMinutes: 0,
            }),
            "start",
            [],
            ANKARA.tz,
        );
        expect(aligned!.status).toBe("aligned");

        // Real 15-min interval-end curve: bar at 20:15-20:30 leaks past 20:00 sunset under "start",
        // shifts cleanly inside 20:00-20:15 twilight window under "end".
        const flip15 = buildSample({
            intervalMinutes: 15,
            sunset: "20:00:00",
            startMin: 345,
            endMin: 1200,
            extraPoints: { 1215: 2.0 },
        });
        expect(
            evaluateDaylightSample(flip15, "start", [], ANKARA.tz)!.status,
        ).toBe("wrong_edge");
        expect(
            evaluateDaylightSample(flip15, "end", [], ANKARA.tz)!.status,
        ).toBe("aligned");

        // Full +60m shift on 15-min data cannot be fixed by a 15-min edge toggle
        const shift60 = buildSample({
            intervalMinutes: 15,
            sunrise: "05:30:00",
            sunset: "19:30:00",
            startMin: 330,
            endMin: 1170,
            shiftMinutes: 60,
            extraPoints: { 1185: 2.2, 1200: 1.8, 1215: 1.2 },
        });
        expect(
            evaluateDaylightSample(shift60, "start", [], ANKARA.tz)!.status,
        ).toBe("shifted");
        expect(
            evaluateDaylightSample(shift60, "end", [], ANKARA.tz)!.status,
        ).toBe("shifted");
    });

    test("midnight generation stays shifted across edge flips and server warnings override local aligned", () => {
        const midnightLeak = buildSample({
            startMin: 420,
            endMin: 1080,
            extraPoints: { 0: 3 }, // 3 MW at 00:00 stays dark even if shifted to 23:00 prev day
        });
        expect(
            evaluateDaylightSample(midnightLeak, "start", [], ANKARA.tz)!
                .status,
        ).toBe("shifted");
        expect(
            evaluateDaylightSample(midnightLeak, "end", [], ANKARA.tz)!.status,
        ).toBe("shifted");

        const aligned = buildSample({ startMin: 540, endMin: 1020 });
        expect(
            evaluateDaylightSample(
                aligned,
                "start",
                ["sun_offset_warning"],
                ANKARA.tz,
            )!.status,
        ).toBe("shifted");
        expect(
            evaluateDaylightSample(
                aligned,
                "start",
                ["timestamp_edge_sun_mismatch"],
                ANKARA.tz,
            )!.status,
        ).toBe("wrong_edge");
    });

    test("Berlin 23h spring-forward and 25h fall-back days place local hour ticks on exact DST fractions", () => {
        const spring = evaluateDaylightSample(
            berlinDstSample("2026-03-29", 23, "+01:00"),
            "start",
            [],
            BERLIN.tz,
        );
        expect(spring!.status).toBe("aligned");
        expect(spring!.points).toHaveLength(23);
        expect(spring!.ticks[1]![1]).toBeCloseTo(5 / 23, 4);
        expect(spring!.ticks[2]![1]).toBeCloseTo(11 / 23, 4);
        expect(spring!.ticks[3]![1]).toBeCloseTo(17 / 23, 4);

        const fall = evaluateDaylightSample(
            berlinDstSample("2026-10-25", 25, "+02:00"),
            "start",
            [],
            BERLIN.tz,
        );
        expect(fall!.status).toBe("aligned");
        expect(fall!.points).toHaveLength(25);
        expect(fall!.ticks[1]![1]).toBeCloseTo(7 / 25, 4);
        expect(fall!.ticks[2]![1]).toBeCloseTo(13 / 25, 4);
        expect(fall!.ticks[3]![1]).toBeCloseTo(19 / 25, 4);
    });
});

function reviewJob(
    id: number,
    fileName: string,
    overrides: Record<string, unknown> = {},
) {
    const baseReview = {
        interval_minutes: 60,
        period: { first_day: "2026-06-21", last_day: "2026-06-21", days: 1 },
        timezone: "Europe/Istanbul",
        measurement_basis: "net_export",
        questions: ["timestamp_edge"],
        warnings: [],
        column: "Generation MW",
        file_unit: "MW",
        timestamp_edge: "",
        column_options: [
            {
                column: "Generation MW",
                non_empty: 24,
                samples: ["6.5", "9.2", "10.0"],
                example_producing_row: {
                    raw: "2026-06-21 13:00",
                    start: "2026-06-21T10:00:00Z",
                    end: "2026-06-21T11:00:00Z",
                    value: "9.8 MW",
                },
                inferred_unit: "MW",
                unit_choices: ["MW"],
                fits_capacity: true,
            },
        ],
        findings: {},
        standing_still: 0,
        sensors: [],
        samples: [],
        duplicates: 0,
        gap_intervals: 0,
        incomplete_hours: 0,
        refused: 0,
        refused_by_reason: {},
        writable: 24,
        unchanged: 0,
        displaced_typed: 0,
        displaced_imported: 0,
        displaced_earlier_entered: 0,
        displaced_meter: 0,
        daylight_sample: buildSample({
            sunrise: "05:30:00",
            sunset: "19:50:00",
            shiftMinutes: 60,
            startMin: 330,
            endMin: 1190,
            baseEdge: "start",
        }),
    };
    const reviewPatch = (overrides.review ?? {}) as Record<string, unknown>;
    return {
        id,
        file_name: fileName,
        status: "review",
        stop_reason: "",
        file_unit: "MW",
        interval_minutes: 60,
        measurement_basis: "net_export",
        timezone: "Europe/Istanbul",
        review_version: 1,
        has_refused_rows: false,
        finished_at: null,
        display_units: licensed100MwUnits,
        progress: {},
        ...overrides,
        review: { ...baseReview, ...reviewPatch },
    };
}

async function routeImports(
    page: Page,
    handlers: {
        onList: (request: Request) => unknown;
        onUpload?: (request: Request) => { status: number; body: unknown };
        onAction?: (request: Request) => unknown;
    },
) {
    await page.route("**/production/imports/**", async (route) => {
        const request = route.request();
        const url = new URL(request.url());
        if (url.pathname.endsWith("/production/imports/")) {
            if (request.method() === "POST" && handlers.onUpload) {
                const res = handlers.onUpload(request);
                await route.fulfill({ status: res.status, json: res.body });
                return;
            }
            await route.fulfill({ json: handlers.onList(request) });
            return;
        }
        if (handlers.onAction) {
            await route.fulfill({ json: handlers.onAction(request) });
            return;
        }
        await route.fulfill({ status: 404, json: {} });
    });
}

test.describe("Sunrise Test in ProductionImport UI", () => {
    test("uploaded -> analysing -> review lifecycle detects leakage, syncs radio, and submits timestamp_edge", async ({
        page,
    }) => {
        await signIn(page, { language: "en" });
        await serveProduction(page, [{ can_edit: true }]);
        const state: {
            active: Record<string, unknown> | null;
            latest: Record<string, unknown> | null;
            pollsAfterUpload: number;
            pollsAfterAnswer: number;
            submittedAnswers: Record<string, unknown>[];
        } = {
            active: null,
            latest: null,
            pollsAfterUpload: 0,
            pollsAfterAnswer: 0,
            submittedAnswers: [],
        };

        await routeImports(page, {
            onList: () => {
                if (
                    state.active &&
                    state.active.status === "uploaded" &&
                    state.pollsAfterUpload === 0
                ) {
                    state.pollsAfterUpload++;
                    state.active = { ...state.active, status: "analysing" };
                } else if (
                    state.active &&
                    state.active.status === "analysing" &&
                    state.submittedAnswers.length === 0
                ) {
                    state.active = reviewJob(91, "shifted-end.csv");
                } else if (
                    state.active &&
                    state.active.status === "analysing" &&
                    state.submittedAnswers.length > 0
                ) {
                    state.pollsAfterAnswer++;
                    const chosen =
                        state.submittedAnswers.at(-1)?.timestamp_edge ===
                        "start"
                            ? "start"
                            : "end";
                    state.active = reviewJob(91, "shifted-end.csv", {
                        review_version: 2,
                        review: {
                            questions: [],
                            timestamp_edge: chosen,
                            daylight_sample: buildSample({
                                shiftMinutes: 0,
                                baseEdge: chosen,
                            }),
                        },
                    });
                }
                return { active: state.active, latest: state.latest };
            },
            onUpload: () => {
                state.active = reviewJob(91, "shifted-end.csv", {
                    status: "uploaded",
                    review: { daylight_sample: undefined },
                });
                return { status: 201, body: state.active };
            },
            onAction: (request) => {
                const payload = request.postDataJSON() as Record<
                    string,
                    unknown
                >;
                state.submittedAnswers.push(payload);
                state.active = reviewJob(91, "shifted-end.csv", {
                    status: "analysing",
                    review_version: 1,
                });
                return state.active;
            },
        });

        await openPlant(page, "Production");
        await page.locator('input[type="file"]').setInputFiles({
            name: "shifted-end.csv",
            mimeType: "text/csv",
            buffer: Buffer.from("Timestamp,Generation MW\n", "utf8"),
        });

        const card = page.getByTestId("sunrise-test");
        await expect(card).toBeVisible({ timeout: 10_000 });
        await expect(card).toHaveAttribute("data-sunrise-status", "wrong_edge");
        await expect(card.locator('[data-leaking="true"]')).toHaveCount(1);

        // Existing contract: 0 radios checked until user clicks
        await expect(page.getByRole("radio", { checked: true })).toHaveCount(0);

        await card
            .getByRole("button", { name: "The end of the interval" })
            .click();
        await expect(card).toHaveAttribute("data-sunrise-status", "aligned");
        await expect(card.locator('[data-leaking="true"]')).toHaveCount(0);
        await expect(
            page.getByRole("radio", { name: /The end of the interval/ }),
        ).toBeChecked();

        await page.getByRole("button", { name: "Update review" }).click();
        await expect
            .poll(() => state.submittedAnswers)
            .toEqual([{ review_version: 1, timestamp_edge: "end" }]);
        await expect(card).toHaveAttribute("data-sunrise-status", "aligned", {
            timeout: 10_000,
        });
        await expect(
            page
                .getByTestId("timestamp-edge-readings")
                .getByRole("button", { name: /The end of the interval/ }),
        ).toHaveAttribute("aria-pressed", "true");
    });

    test("post-answers server switch respects server warnings and waits for re-analysis", async ({
        page,
    }) => {
        await signIn(page, { language: "en" });
        await serveProduction(page, [{ can_edit: true }]);
        const posted: Record<string, unknown>[] = [];
        let active: Record<string, unknown> = reviewJob(92, "saved.csv", {
            review_version: 1,
            review: {
                questions: [],
                timestamp_edge: "start",
                warnings: ["timestamp_edge_sun_mismatch"],
                daylight_sample: buildSample({
                    shiftMinutes: 0,
                    baseEdge: "start",
                }),
            },
        });

        await routeImports(page, {
            onList: () => {
                if (active.status === "analysing") {
                    active = reviewJob(92, "saved.csv", {
                        review_version: 2,
                        review: {
                            questions: [],
                            timestamp_edge: "end",
                            warnings: [],
                            daylight_sample: buildSample({
                                shiftMinutes: 0,
                                baseEdge: "end",
                            }),
                        },
                    });
                }
                return { active, latest: null };
            },
            onAction: (request) => {
                posted.push(request.postDataJSON() as Record<string, unknown>);
                active = { ...active, status: "analysing" };
                return active;
            },
        });

        await openPlant(page, "Production");
        const card = page.getByTestId("sunrise-test");
        const readings = page.getByTestId("timestamp-edge-readings");
        await expect(card).toHaveAttribute("data-sunrise-status", "wrong_edge");
        // Single set of edge controls lives in the two-readings panel, not duplicated inside the chart.
        await expect(card.getByRole("button")).toHaveCount(0);
        await expect(readings.getByRole("button")).toHaveCount(2);

        await readings
            .getByRole("button", { name: /The end of the interval/ })
            .click();
        await expect
            .poll(() => posted)
            .toEqual([{ review_version: 1, timestamp_edge: "end" }]);
        await expect(card).toHaveAttribute("data-sunrise-status", "aligned", {
            timeout: 10_000,
        });
        await expect(
            readings.getByRole("button", { name: /The end of the interval/ }),
        ).toHaveAttribute("aria-pressed", "true");
    });

    test("hides toggles for explicit Start+End files and read-only viewers, and hides card when sample absent", async ({
        page,
    }) => {
        await signIn(page, { language: "en" });
        await serveProduction(page, [{ can_edit: true }]);
        let active = reviewJob(93, "explicit.csv", {
            review: {
                questions: [],
                timestamp_edge: "",
                daylight_sample: buildSample({ explicit: true }),
            },
        });
        await routeImports(page, {
            onList: () => ({ active, latest: null }),
        });

        await openPlant(page, "Production");
        const card = page.getByTestId("sunrise-test");
        await expect(card).toBeVisible();
        await expect(card).toHaveAttribute("data-sunrise-status", "aligned");
        await expect(card.getByRole("button")).toHaveCount(0);
        await expect(page.getByTestId("timestamp-edge-readings")).toHaveCount(
            0,
        );

        // Absent daylight_sample (e.g. battery plant / polar day / unanswered column)
        active = reviewJob(94, "storage.csv", {
            review: {
                questions: [],
                timestamp_edge: "start",
                daylight_sample: undefined,
            },
        });
        await page.reload();
        await expect(
            page.getByRole("heading", { name: "Review file" }),
        ).toBeVisible();
        await expect(card).toHaveCount(0);
        await expect(page.getByTestId("timestamp-edge-readings")).toBeVisible();
    });

    test("open non-edge questions suppress direct edge submit so unsaved answers stay intact", async ({
        page,
    }) => {
        await signIn(page, { language: "en" });
        await serveProduction(page, [{ can_edit: true }]);
        await routeImports(page, {
            onList: () => ({
                active: reviewJob(95, "open-unit.csv", {
                    review: {
                        questions: ["unit"],
                        timestamp_edge: "start",
                        file_unit: "",
                        column_options: [
                            {
                                column: "Generation MW",
                                non_empty: 24,
                                samples: ["6.5", "9.2", "10.0"],
                                example_producing_row: {
                                    raw: "2026-06-21 13:00",
                                    start: "2026-06-21T10:00:00Z",
                                    end: "2026-06-21T11:00:00Z",
                                    value: "9.8",
                                },
                                inferred_unit: "",
                                unit_choices: ["kW", "kWh"],
                                fits_capacity: true,
                            },
                        ],
                    },
                }),
                latest: null,
            }),
        });
        await openPlant(page, "Production");
        const card = page.getByTestId("sunrise-test");
        await expect(card).toBeVisible();
        await expect(card).toHaveAttribute("data-sunrise-status", "wrong_edge");
        await expect(card.getByRole("button")).toHaveCount(0);
    });

    for (const [label, viewport, language] of [
        ["mobile 390px TR", { width: 390, height: 844 }, "tr"],
        ["desktop 1440px EN", { width: 1440, height: 900 }, "en"],
    ] as const) {
        test(`zero overflow, >=44px touch targets, readable axis, valid figure, axe, CSP, and reduced-motion at ${label}`, async ({
            page,
        }) => {
            await page.setViewportSize(viewport);
            await page.emulateMedia({ reducedMotion: "reduce" });
            const errors: string[] = [];
            page.on("pageerror", (e) => errors.push(e.message));
            page.on("console", (m) => {
                if (m.type() === "error") errors.push(m.text());
            });

            await signIn(page, { language });
            await serveProduction(page, [{ can_edit: true }]);
            await routeImports(page, {
                onList: () => ({
                    active: reviewJob(96, "layout.csv"),
                    latest: null,
                }),
            });

            await openPlant(page, language === "tr" ? "Üretim" : "Production");
            const card = page.getByTestId("sunrise-test");
            await expect(card).toBeVisible();

            const layout = await page.evaluate(() => {
                const fig = document.querySelector(
                    '[data-testid="sunrise-test"] figure',
                );
                const cap = fig?.lastElementChild;
                const ticks = Array.from(
                    document.querySelectorAll(
                        '[data-testid="sunrise-axis"] span',
                    ),
                ).map((el) => parseFloat(getComputedStyle(el).fontSize));
                const buttons = Array.from(
                    document.querySelectorAll(
                        '[data-testid="sunrise-test"] button',
                    ),
                ).map((el) => {
                    const st = getComputedStyle(el);
                    return {
                        h: el.getBoundingClientRect().height,
                        transition: st.transitionDuration,
                        animation: st.animationDuration,
                    };
                });
                return {
                    overflow:
                        document.documentElement.scrollWidth >
                        document.documentElement.clientWidth,
                    captionIsLast: cap?.tagName === "FIGCAPTION",
                    captionLive: cap?.getAttribute("aria-live"),
                    minTickFontPx: Math.min(...ticks),
                    buttons,
                };
            });

            expect(layout.overflow).toBe(false);
            expect(layout.captionIsLast).toBe(true);
            expect(layout.captionLive).toBe("polite");
            expect(layout.minTickFontPx).toBeGreaterThanOrEqual(12);
            expect(layout.buttons).toHaveLength(2);
            for (const b of layout.buttons) {
                expect(b.h).toBeGreaterThanOrEqual(44);
                expect(b.transition).toMatch(/^0(\.0+)?s$/);
                expect(b.animation).toMatch(/^0(\.0+)?s$/);
            }

            expect(await accessibilityViolations(page)).toEqual([]);
            expect(errors).toEqual([]);
        });
    }
});
